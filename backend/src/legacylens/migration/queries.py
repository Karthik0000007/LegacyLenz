"""Rewrite MySQL expressions whose meaning changes in PostgreSQL.

SQLGlot translates syntax. The rules here cover what it leaves out: functions PostgreSQL does not
have, numbers used as conditions, conditions used as numbers, and comparisons that behave
differently. What has no safe equivalent becomes a blocker.
"""

import re
from collections.abc import Callable, Iterable

from sqlglot import exp

from legacylens.migration.catalog import Catalog, Column, Table
from legacylens.migration.dates import INTERVAL_UNITS, MONTHS, SECONDS, to_char_format
from legacylens.migration.rules import Finding
from legacylens.migration.target import MAX_NAME_BYTES, needs_quotes

T = exp.DataType.Type
_ZERO_DATE = re.compile(r"\d{4}-00-\d\d|\d{4}-\d\d-00|0000-\d\d-\d\d")
_OFFSET = re.compile(r"[+-]\d\d?:\d\d")
_DATE = re.compile(r"\d{4}-\d\d-\d\d")
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Like, exp.In, exp.Between)
_BLOCKED: dict[type[exp.Expr], str] = {
    exp.Parameter: "VARIABLE_UNSUPPORTED",
    exp.SessionParameter: "VARIABLE_UNSUPPORTED",
    exp.Placeholder: "PLACEHOLDER",
    exp.MatchAgainst: "FULLTEXT_UNSUPPORTED",
    exp.Partition: "OPTION_UNSUPPORTED",
}


def call(name: str, *arguments: exp.Expr) -> exp.Expr:
    return exp.Anonymous(this=name, expressions=list(arguments))


def cast(node: exp.Expr, target: str) -> exp.Expr:
    return exp.cast(node, target, dialect="postgres")


def extract(part: str, node: exp.Expr) -> exp.Expr:
    return exp.Extract(this=exp.var(part), expression=node)


def number(value: int) -> exp.Expr:
    return exp.Literal.number(value)


def is_condition(node: exp.Expr | None) -> bool:
    return isinstance(node, exp.Predicate | exp.Connector | exp.Not | exp.MatchAgainst) and (
        not isinstance(node, exp.Any | exp.All)
    )


def expects_condition(node: exp.Expr) -> bool:
    """Whether PostgreSQL wants a boolean at this place."""
    parent = node.parent
    if isinstance(parent, exp.Paren):
        return expects_condition(parent)
    if isinstance(parent, exp.If):
        # In "CASE a WHEN 1" the 1 is compared with a value. In "CASE WHEN a > 1" it is a condition.
        case = parent.parent
        return node.arg_key == "this" and not (isinstance(case, exp.Case) and case.this is not None)
    if isinstance(parent, exp.Join):
        return node.arg_key == "on"
    return isinstance(
        parent, exp.Where | exp.Having | exp.Connector | exp.Not | exp.CheckColumnConstraint
    )


class QueryRewriter:
    """Rewrites one statement in place and collects findings."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self.findings: list[Finding] = []
        self._tables: dict[str, Table | None] = {}
        self._handlers: dict[type[exp.Expr], Callable[[exp.Expr], exp.Expr | None]] = {
            exp.Anonymous: self._function,
            exp.Cast: self._cast,
            exp.Div: self._div,
            exp.IntDiv: self._int_div,
            exp.Mod: self._mod,
            exp.Length: self._length,
            exp.TimeToStr: self._time_to_str,
            exp.StrToTime: self._parse_date,
            exp.StrToDate: self._parse_date,
            exp.TimestampDiff: self._timestamp_diff,
            exp.Time: lambda node: cast(node.this, "TIME"),
            exp.DateAdd: self._date_arithmetic,
            exp.DateSub: self._date_arithmetic,
            exp.TimestampAdd: self._date_arithmetic,
            exp.Add: self._date_arithmetic,
            exp.Sub: self._date_arithmetic,
            exp.UtcTimestamp: lambda _: cast(
                exp.AtTimeZone(this=call("NOW"), zone=exp.Literal.string("UTC")), "TIMESTAMP(0)"
            ),
            exp.UnixToTime: self._time_zone,
            exp.ConvertTimezone: self._convert_timezone,
            exp.SubstringIndex: self._substring_index,
            exp.FindInSet: self._find_in_set,
            exp.GroupConcat: self._group_concat,
            exp.JSONExtract: self._json_extract,
            exp.JSONExtractScalar: self._json_extract,
            exp.JSONObject: self._json_object,
            exp.Rand: self._rand,
            exp.Greatest: self._greatest,
            exp.Least: self._greatest,
            exp.RegexpLike: self._regular_expression,
            exp.RegexpReplace: self._regular_expression,
            exp.Introducer: lambda node: node.expression,
            exp.HexString: self._hex,
            exp.Literal: self._literal,
            exp.Left: self._left_right,
            exp.Right: self._left_right,
            **dict.fromkeys(
                (exp.Pad, exp.Substring, exp.Lower, exp.Upper, exp.Replace, exp.Trim),
                self._text_argument,
            ),
        }
        for kind, part in {
            exp.Hour: "HOUR",
            exp.Minute: "MINUTE",
            exp.Quarter: "QUARTER",
            exp.DayOfMonth: "DAY",
            exp.DayOfYear: "DOY",
            exp.WeekOfYear: "WEEK",
        }.items():
            self._handlers[kind] = self._extractor(part)
        self._handlers[exp.Second] = lambda node: call("FLOOR", extract("SECOND", node.this))
        self._handlers[exp.Dayname] = lambda node: call(
            "TO_CHAR", _date(node.this), exp.Literal.string("FMDay")
        )

    def note(self, rule: str, detail: str = "") -> None:
        finding = Finding(rule, detail)
        if finding not in self.findings:
            self.findings.append(finding)

    # Entry points

    def rewrite(self, tree: exp.Expr) -> exp.Expr:
        self._tables = {
            (table.alias or table.name).lower(): self.catalog.table(table)
            for table in tree.find_all(exp.Table)
        }
        self._check_grouping(tree)
        self._check_comparisons(tree)
        self._check_order(tree)
        return self.names(self.expression(tree))

    def expression(self, tree: exp.Expr) -> exp.Expr:
        """Rewrite conditions and functions, starting with the innermost ones."""
        # A temporary parent lets the root itself be replaced.
        holder = exp.Tuple(expressions=[tree]) if tree.parent is None else None
        nodes = list(tree.walk())
        for node in reversed(nodes):
            self._conditions(node)
        nodes = list((holder.expressions[0] if holder else tree).walk())
        for node in reversed(nodes):
            self._node(node)
        if holder is None:
            return tree
        result: exp.Expr = holder.expressions[0]
        return result.pop()

    def names(self, tree: exp.Expr) -> exp.Expr:
        """Write every name in lower case and quote it only when PostgreSQL needs that."""
        for alias in tree.find_all(exp.Alias):
            select = alias.parent
            if isinstance(select, exp.Select) and select.parent is None and _has_upper(alias.alias):
                self.note("RESULT_NAME_CASE", alias.alias)
        for table in tree.find_all(exp.Table):
            if table.args.get("db") is not None:
                self.note("SCHEMA_QUALIFIER", table.db.lower())
            for hint in table.args.get("hints") or []:
                self.note("INDEX_HINT", ", ".join(item.name for item in hint.expressions))
            table.set("hints", None)
        for identifier in tree.find_all(exp.Identifier):
            identifier.set("this", self.name(identifier.name))
            identifier.set("quoted", needs_quotes(identifier.name))
        return tree

    def name(self, name: str) -> str:
        if _has_upper(name):
            self.note("IDENTIFIER_CASE", name)
        if len(name.encode()) > MAX_NAME_BYTES:
            self.note("IDENTIFIER_TOO_LONG", name)
        return name.lower()

    # Lookups

    def column(self, node: exp.Expr | None) -> Column | None:
        """The definition of a column, when exactly one table in the statement has it."""
        if isinstance(node, exp.Paren):
            return self.column(node.this)
        if not isinstance(node, exp.Column):
            return None
        name = node.name.lower()
        if node.table:
            table = self._tables.get(node.table.lower())
            return table.columns.get(name) if table else None
        found = [t.columns[name] for t in self._tables.values() if t and name in t.columns]
        return found[0] if len(found) == 1 else None

    def _is_date(self, node: exp.Expr) -> bool:
        """A date without a time of day."""
        if isinstance(node, exp.Literal):
            return node.is_string and _DATE.fullmatch(node.name) is not None
        if isinstance(node, exp.Cast):
            return bool(node.to.this == T.DATE)
        column = self.column(node)
        return isinstance(node, exp.CurrentDate | exp.TsOrDsToDate | exp.LastDay) or (
            column is not None and column.type == "date"
        )

    # Conditions and numbers

    def _conditions(self, node: exp.Expr) -> None:
        parent = node.parent
        if isinstance(node, exp.Boolean):
            # TRUE is the number 1 in MySQL, except where a condition is expected.
            if not expects_condition(node) and not isinstance(parent, exp.Is):
                node.replace(number(1 if node.this else 0))
        elif is_condition(node):
            assignment = isinstance(node, exp.EQ) and isinstance(
                parent, exp.Update | exp.OnConflict | exp.SetItem
            )
            in_value = isinstance(parent, exp.Expression) and not isinstance(
                parent, exp.Is | exp.Paren
            )
            if isinstance(node.parent, exp.Paren):
                in_value = not expects_condition(node) and not _is_operand_of_is(node)
            if in_value and not assignment and not expects_condition(node) and _in_query(node):
                node.replace(cast(node.copy(), "INT"))
        elif isinstance(node, exp.Expression) and not isinstance(node, exp.Paren):
            wanted = expects_condition(node) or (
                isinstance(parent, exp.Is)
                and node.arg_key == "this"
                and isinstance(parent.expression, exp.Boolean)
            )
            if not wanted:
                return
            if isinstance(node, exp.Literal) and not node.is_string:
                node.replace(exp.Boolean(this=float(node.name) != 0))
            elif not isinstance(node, exp.Placeholder):
                node.replace(exp.NEQ(this=node.copy(), expression=number(0)))

    # Functions and operators

    def _node(self, node: exp.Expr) -> None:
        for kind, rule in _BLOCKED.items():
            if isinstance(node, kind):
                self.note(rule, node.name if rule == "VARIABLE_UNSUPPORTED" else "")
        handler = self._handlers.get(type(node))
        if handler is None:
            if isinstance(node, exp.Week):
                self.note("FUNCTION_UNSUPPORTED", "WEEK")
            return
        result = handler(node)
        if result is not None and result is not node:
            node.replace(result)

    @staticmethod
    def _extractor(part: str) -> Callable[[exp.Expr], exp.Expr]:
        return lambda node: extract(part, node.this)

    def _function(self, node: exp.Expr) -> exp.Expr | None:
        name, arguments = node.name.upper(), node.expressions
        count = len(arguments)
        if name == "SYSDATE":
            return call("CLOCK_TIMESTAMP")
        if name == "NOW" and count:
            return call("NOW")
        if name == "UNIX_TIMESTAMP" and count <= 1:
            moment = cast(arguments[0], "TIMESTAMPTZ") if count else call("NOW")
            if count:
                self.note("TIME_ZONE", name)
            return cast(call("FLOOR", extract("EPOCH", moment)), "BIGINT")
        if name == "LAST_INSERT_ID" and not count:
            self.note("LAST_INSERT_ID")
            return call("LASTVAL")
        if name == "FIELD" and count > 1:
            branches = [
                exp.If(this=value, true=number(position))
                for position, value in enumerate(arguments[1:], start=1)
            ]
            self._compare_text(name, arguments[0], arguments[1:])
            return exp.Case(this=arguments[0], ifs=branches, default=number(0))
        if name == "WEEKDAY" and count == 1:
            return exp.Paren(
                this=exp.Sub(
                    this=extract("ISODOW", cast(arguments[0], "DATE")), expression=number(1)
                )
            )
        if name in {"ADDDATE", "SUBDATE"} and count == 2:
            interval = arguments[1]
            if not isinstance(interval, exp.Interval):
                interval = exp.Interval(this=interval, unit=exp.var("DAY"))
            kind = exp.Add if name == "ADDDATE" else exp.Sub
            return self._date_arithmetic(kind(this=arguments[0], expression=interval))
        if name == "SPACE" and count == 1:
            return call("REPEAT", exp.Literal.string(" "), arguments[0])
        if name == "JSON_ARRAY":
            return call("JSONB_BUILD_ARRAY", *arguments)
        if name == "JSON_UNQUOTE" and count == 1:
            inner = arguments[0]
            if isinstance(inner, exp.Anonymous) and inner.name == "JSONB_EXTRACT_PATH":
                return call("JSONB_EXTRACT_PATH_TEXT", *inner.expressions)
        if name.startswith("SQL_"):
            self.note("OPTION_UNSUPPORTED", name)
        return None

    def _find_in_set(self, node: exp.Expr) -> exp.Expr:
        value, items = node.this, node.expression
        self._compare_text("FIND_IN_SET", items, [value])
        parts = call("STRING_TO_ARRAY", items, exp.Literal.string(","))
        position = exp.Coalesce(
            this=call("ARRAY_POSITION", parts, cast(value, "TEXT")), expressions=[number(0)]
        )
        # NULL stays NULL. Only a missing value gives 0.
        missing = exp.Is(this=items.copy(), expression=exp.Null())
        return exp.Case(ifs=[exp.If(this=missing, true=exp.Null())], default=position)

    def _cast(self, node: exp.Expr) -> exp.Expr | None:
        target = node.args["to"]
        kind = target.this
        if kind == T.CHARACTER_SET:
            return _child(node)
        if kind == T.BINARY and isinstance(node.parent, (*_COMPARISONS, exp.Ordered)):
            # BINARY asks for a case-sensitive comparison, which PostgreSQL does anyway.
            return _child(node)
        if kind in {T.BINARY, T.VARBINARY}:
            self.note("TYPE_UNSUPPORTED", "BINARY")
        elif kind == T.CHAR:
            # CHAR without a length would keep one character in PostgreSQL.
            length = target.expressions
            return cast(node.this, f"VARCHAR({length[0].name})" if length else "TEXT")
        elif kind == T.UBIGINT:
            self.note("UNSIGNED_CAST")
            return cast(node.this, "BIGINT")
        elif kind in {T.DECIMAL, T.UDECIMAL} and not target.expressions:
            return cast(node.this, "DECIMAL(10, 0)")
        elif kind == T.JSON:
            return cast(node.this, "JSONB")
        return None

    def _div(self, node: exp.Expr) -> exp.Expr | None:
        if not node.args.get("safe"):
            return None
        self.note("DIVISION_SCALE")
        return exp.Div(
            this=cast(node.this, "DECIMAL"),
            expression=_not_zero(node.expression),
            typed=True,
            safe=False,
        )

    def _int_div(self, node: exp.Expr) -> exp.Expr:
        return call("DIV", cast(node.this, "DECIMAL"), _not_zero(node.expression))

    def _mod(self, node: exp.Expr) -> exp.Expr | None:
        if node.args.get("safe") and _is_not_zero(node.expression):
            node.set("safe", False)
        return None

    def _length(self, node: exp.Expr) -> exp.Expr | None:
        # LENGTH counts bytes in MySQL and characters in PostgreSQL.
        return call("OCTET_LENGTH", node.this) if node.args.get("binary") else None

    def _text_argument(self, node: exp.Expr) -> exp.Expr | None:
        """MySQL turns numbers and dates into text by itself. PostgreSQL wants a cast."""
        column = self.column(node.this)
        if column is not None and not column.is_text and not column.is_enum:
            node.set("this", cast(node.this, "TEXT"))
        return None

    def _left_right(self, node: exp.Expr) -> exp.Expr | None:
        self._text_argument(node)
        if isinstance(node.expression, exp.Literal):
            node.set("negative_length_returns_empty", None)
        return None

    def _time_to_str(self, node: exp.Expr) -> exp.Expr | None:
        pattern = self._date_format(node)
        return pattern and call("TO_CHAR", cast(_unwrap_date(node.this), "TIMESTAMP"), pattern)

    def _parse_date(self, node: exp.Expr) -> exp.Expr | None:
        pattern = self._date_format(node)
        if pattern is None:
            return None
        self.note("DATE_PARSING")
        if any(part in pattern.name for part in ("HH", "MI", "SS", "US")):
            return cast(call("TO_TIMESTAMP", node.this, pattern), "TIMESTAMP")
        return call("TO_DATE", node.this, pattern)

    def _date_format(self, node: exp.Expr) -> exp.Expr | None:
        source = node.args.get("format")
        pattern = to_char_format(source.name) if isinstance(source, exp.Literal) else None
        if pattern is None:
            self.note("FUNCTION_UNSUPPORTED", "DATE_FORMAT")
            return None
        return exp.Literal.string(pattern)

    def _timestamp_diff(self, node: exp.Expr) -> exp.Expr | None:
        unit = node.args["unit"].name.upper()
        end, start = cast(node.this, "TIMESTAMP"), cast(node.expression, "TIMESTAMP")
        if unit in MONTHS:
            age = call("AGE", end, start)
            months = exp.Add(
                this=exp.Mul(this=extract("YEAR", age), expression=number(12)),
                expression=extract("MONTH", age.copy()),
            )
            if unit == "MONTH":
                return cast(months, "BIGINT")
            return cast(call("DIV", months, number(MONTHS[unit])), "BIGINT")
        if unit not in SECONDS:
            self.note("FUNCTION_UNSUPPORTED", "TIMESTAMPDIFF")
            return None
        seconds = extract("EPOCH", exp.Paren(this=exp.Sub(this=end, expression=start)))
        if unit == "SECOND":
            return cast(call("TRUNC", seconds), "BIGINT")
        return cast(call("DIV", seconds, number(SECONDS[unit])), "BIGINT")

    def _date_arithmetic(self, node: exp.Expr) -> exp.Expr | None:
        """Adding an interval to a date gives a timestamp in PostgreSQL, but a date in MySQL."""
        if isinstance(node, exp.Add | exp.Sub):
            if not isinstance(node.expression, exp.Interval):
                return None
            unit, amount = node.expression.args.get("unit"), node.expression.this
            kind: type[exp.Expr] = type(node)
        else:
            unit, amount = node.args.get("unit"), node.expression
            kind = exp.Sub if isinstance(node, exp.DateSub) else exp.Add
            if isinstance(amount, exp.Interval):
                unit, amount = amount.args.get("unit"), amount.this
        name = unit.name.upper() if unit is not None else "DAY"
        if name == "QUARTER":
            name, amount = "MONTH", exp.Mul(this=exp.Paren(this=amount), expression=number(3))
        if name not in INTERVAL_UNITS or amount is None:
            self.note("FUNCTION_UNSUPPORTED", f"INTERVAL {name}")
            return None
        source = node.this
        whole_date = self._is_date(source)
        moment = cast(source, "DATE" if whole_date else "TIMESTAMP")
        if isinstance(amount, exp.Literal) and re.fullmatch(r"\d+", amount.name):
            interval: exp.Expr = exp.Interval(
                this=exp.Literal.string(amount.name), unit=exp.var(name)
            )
        else:
            one = exp.Interval(this=exp.Literal.string("1"), unit=exp.var(name))
            interval = exp.Paren(this=exp.Mul(this=exp.Paren(this=amount), expression=one))
        result = kind(this=moment, expression=interval)
        if whole_date and name in {"DAY", "WEEK", "MONTH", "YEAR"}:
            return cast(result, "DATE")
        return exp.Paren(this=result)

    def _time_zone(self, node: exp.Expr) -> exp.Expr | None:
        self.note("TIME_ZONE", "FROM_UNIXTIME")
        return None

    def _convert_timezone(self, node: exp.Expr) -> exp.Expr | None:
        """PostgreSQL reads '+09:00' as nine hours west. As an interval it means east."""
        result = cast(node.args["timestamp"], "TIMESTAMP")
        for key in ("source_tz", "target_tz"):
            zone = node.args.get(key)
            if not isinstance(zone, exp.Literal):
                self.note("FUNCTION_UNSUPPORTED", "CONVERT_TZ")
                return None
            if _OFFSET.fullmatch(zone.name):
                zone = cast(zone, "INTERVAL")
            elif "/" not in zone.name and zone.name.upper() != "UTC":
                self.note("TIME_ZONE", zone.name)
            result = exp.AtTimeZone(this=result, zone=zone)
        return result

    def _substring_index(self, node: exp.Expr) -> exp.Expr | None:
        count = node.args["count"].sql()
        if count not in {"1", "-1"}:
            self.note("FUNCTION_UNSUPPORTED", "SUBSTRING_INDEX")
            return None
        return call("SPLIT_PART", node.this, node.args["delimiter"], node.args["count"])

    def _group_concat(self, node: exp.Expr) -> exp.Expr | None:
        """STRING_AGG only accepts text."""
        order = node.this if isinstance(node.this, exp.Order) else None
        inner = order.this if order is not None else node.this
        distinct = inner if isinstance(inner, exp.Distinct) else None
        value = distinct.expressions[0] if distinct is not None else inner
        column = self.column(value)
        is_text = column is not None and (column.is_text or column.is_enum)
        if distinct is not None and order is not None:
            keys = [item.this.sql() for item in order.expressions]
            if keys != [value.sql()]:
                self.note("DISTINCT_ORDER", "GROUP_CONCAT")
                return None
            if not is_text:
                self.note("GROUP_CONCAT_ORDER")
                order.expressions[0].this.replace(cast(value.copy(), "TEXT"))
        if not is_text:
            value.replace(cast(value.copy(), "TEXT"))
        return None

    def _json_extract(self, node: exp.Expr) -> exp.Expr | None:
        parts: list[exp.Expr] = []
        for part in node.expression.expressions:
            if isinstance(part, exp.JSONPathRoot):
                continue
            if (
                not isinstance(part, exp.JSONPathKey | exp.JSONPathSubscript)
                or not isinstance(part.this, str | int)
                or str(part.this) == "last"
            ):
                self.note("FUNCTION_UNSUPPORTED", "JSON_EXTRACT")
                return None
            parts.append(exp.Literal.string(str(part.this)))
        text = isinstance(node, exp.JSONExtractScalar)
        name = "JSONB_EXTRACT_PATH_TEXT" if text else "JSONB_EXTRACT_PATH"
        return call(name, node.this, *parts)

    def _json_object(self, node: exp.Expr) -> exp.Expr:
        arguments = [part for pair in node.expressions for part in (pair.this, pair.expression)]
        return call("JSONB_BUILD_OBJECT", *arguments)

    def _rand(self, node: exp.Expr) -> exp.Expr | None:
        if node.this is not None:
            self.note("FUNCTION_UNSUPPORTED", "RAND(seed)")
        return None

    def _greatest(self, node: exp.Expr) -> exp.Expr | None:
        self.note("NULL_IN_GREATEST", type(node).__name__.upper())
        return None

    def _regular_expression(self, node: exp.Expr) -> exp.Expr | None:
        self.note("REGULAR_EXPRESSION")
        return None

    def _hex(self, node: exp.Expr) -> exp.Expr | None:
        self.note("HEX_LITERAL")
        return None

    def _literal(self, node: exp.Expr) -> exp.Expr | None:
        if node.args.get("is_string") and _ZERO_DATE.match(node.name):
            self.note("ZERO_DATE")
        return None

    # Differences that the syntax does not show

    def _check_comparisons(self, tree: exp.Expr) -> None:
        for node in tree.find_all(*_COMPARISONS):
            if isinstance(node, exp.EQ) and isinstance(node.parent, exp.Update | exp.OnConflict):
                continue
            if isinstance(node, exp.Between):
                values = [node.args["low"], node.args["high"]]
            elif isinstance(node, exp.In):
                values = node.expressions
            else:
                values = [node.expression]
            self._compare_text("", node.this, values)

    def _compare_text(self, name: str, left: exp.Expr, values: Iterable[exp.Expr]) -> None:
        for value in values:
            sides = [left, value]
            if any(isinstance(s, exp.Cast) and s.to.this == T.BINARY for s in sides):
                continue
            columns = [column for column in map(self.column, sides) if column is not None]
            literals = [s for s in sides if isinstance(s, exp.Literal) and s.is_string]
            detail = name or next((s.name for s in sides if isinstance(s, exp.Column)), "")
            if literals:
                text = literals[0].name
                # A stored ENUM value always has the spelling of its definition.
                exact = any(column.is_enum and text in column.values for column in columns)
                other_type = any(not (column.is_text or column.is_enum) for column in columns)
                if text.lower() != text.upper() and not exact and not other_type:
                    self.note("CASE_SENSITIVITY", detail)
            elif len(columns) == 2 and all(column.is_text for column in columns):
                self.note("CASE_SENSITIVITY", detail)

    def _check_order(self, tree: exp.Expr) -> None:
        for node in tree.find_all(exp.Ordered):
            column = self.column(node.this)
            if column is None:
                continue
            if column.is_enum:
                self.note("ENUM_ORDER", column.name)
            elif column.is_text:
                self.note("TEXT_ORDER", column.name)
            if not column.nullable:
                # Without NULL values the default order of PostgreSQL gives the same result.
                node.set("nulls_first", bool(node.args.get("desc")))

    def _check_grouping(self, tree: exp.Expr) -> None:
        for select in tree.find_all(exp.Select):
            group = select.args.get("group")
            has_aggregate = any(_own(select, select.find_all(exp.AggFunc)))
            aliases = {p.alias.lower(): p.this for p in select.expressions if p.alias}
            having = select.args.get("having")
            if having is not None:
                for column in _own(select, having.find_all(exp.Column)):
                    if not column.args.get("table") and column.name.lower() in aliases:
                        column.replace(aliases[column.name.lower()].copy())
            if group is None and not has_aggregate:
                continue
            keys = self._group_keys(select, group, aliases)
            for projection in select.expressions:
                self._check_projection(projection.unalias(), keys)
            if group is not None and group.args.get("rollup"):
                rollup = exp.Rollup(expressions=group.expressions)
                group.set("expressions", [])
                group.set("rollup", [rollup])

    @staticmethod
    def _group_keys(
        select: exp.Select, group: exp.Expr | None, aliases: dict[str, exp.Expr]
    ) -> list[exp.Expr]:
        keys = []
        for item in group.expressions if group is not None else []:
            if isinstance(item, exp.Literal) and item.name.isdigit():
                position = int(item.name) - 1
                if position < len(select.expressions):
                    keys.append(select.expressions[position].unalias())
            else:
                keys.append(item)
                alias = aliases.get(item.name.lower()) if isinstance(item, exp.Column) else None
                if alias is not None and not item.args.get("table"):
                    keys.append(alias)
        return keys

    def _check_projection(self, node: exp.Expr, keys: list[exp.Expr]) -> None:
        if isinstance(node, exp.AggFunc | exp.Window | exp.Query) or any(
            _same(node, key) for key in keys
        ):
            return
        if not isinstance(node, exp.Column | exp.Star):
            for child in node.iter_expressions():
                self._check_projection(child, keys)
            return
        table = self._table_of(node)
        if table is None:
            self.note("GROUP_BY_UNCHECKED", node.name)
            return
        grouped = {key.name.lower() for key in keys if self._table_of(key) is table}
        if not table.primary_key or not set(table.primary_key) <= grouped:
            self.note("LOOSE_GROUP_BY", node.name)

    def _table_of(self, node: exp.Expr) -> Table | None:
        if not isinstance(node, exp.Column):
            return None
        if node.args.get("table") is not None:
            return self._tables.get(node.args["table"].name.lower())
        name = node.name.lower()
        found = [table for table in self._tables.values() if table and name in table.columns]
        return found[0] if len(found) == 1 else None


def _own(select: exp.Expr, nodes: Iterable[exp.Expr]) -> list[exp.Expr]:
    """Nodes that belong to this SELECT and not to one inside it."""
    return [node for node in nodes if node.parent_select is select and not _in_window(node)]


def _in_window(node: exp.Expr) -> bool:
    return isinstance(node.parent, exp.Window)


def _same(left: exp.Expr, right: exp.Expr) -> bool:
    if isinstance(left, exp.Column) and isinstance(right, exp.Column):
        same_table = not left.table or not right.table or left.table.lower() == right.table.lower()
        return same_table and left.name.lower() == right.name.lower()
    return left.sql("mysql").lower() == right.sql("mysql").lower()


def _has_upper(name: str) -> bool:
    return name != name.lower()


def _in_query(node: exp.Expr) -> bool:
    """False for the condition of a CHECK constraint or a filter, which stays a condition."""
    return not isinstance(node.parent, exp.CheckColumnConstraint | exp.Filter)


def _is_operand_of_is(node: exp.Expr) -> bool:
    parent = node.parent
    while isinstance(parent, exp.Paren):
        parent = parent.parent
    return isinstance(parent, exp.Is)


def _is_not_zero(node: exp.Expr) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and float(node.name) != 0


def _not_zero(node: exp.Expr) -> exp.Expr:
    """MySQL returns NULL when it divides by zero. PostgreSQL stops with an error."""
    return node if _is_not_zero(node) else exp.Nullif(this=node, expression=number(0))


def _unwrap_date(node: exp.Expr) -> exp.Expr:
    return node.this if isinstance(node, exp.TsOrDsToTimestamp | exp.TsOrDsToDate) else node


def _child(node: exp.Expr) -> exp.Expr:
    child: exp.Expr = node.this
    return child


def _date(node: exp.Expr) -> exp.Expr:
    return cast(_unwrap_date(node), "DATE")
