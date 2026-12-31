"""INSERT, UPDATE and DELETE, whose MySQL extensions SQLGlot passes through unchanged."""

from sqlglot import exp

from legacylens.migration.catalog import Catalog, Table, table_name
from legacylens.migration.queries import QueryRewriter


def rewrite_write(tree: exp.Expr, rewriter: QueryRewriter) -> exp.Expr | None:
    """Rewrite in place. Returns None when a finding explains why that is not possible."""
    if isinstance(tree, exp.Insert):
        return _insert(tree, rewriter)
    if tree.args.get("order") is not None or tree.args.get("limit") is not None:
        rewriter.note("LIMITED_WRITE")
        return None
    if isinstance(tree, exp.Update):
        return _update(tree, rewriter)
    return _delete(tree, rewriter) if isinstance(tree, exp.Delete) else None


def _insert(tree: exp.Insert, rewriter: QueryRewriter) -> exp.Expr | None:
    table = rewriter.catalog.table(tree.this)
    names = _inserted_columns(tree, table)
    _fill_identity(tree, table, names, rewriter)
    conflict = tree.args.get("conflict")
    if tree.args.get("ignore"):
        rewriter.note("INSERT_IGNORE")
        tree.set("ignore", False)
        if conflict is None:
            tree.set("conflict", exp.OnConflict(action=exp.var("DO NOTHING")))
    if conflict is None:
        return tree
    key = _conflict_key(rewriter.catalog, tree, names, rewriter)
    if key is None:
        return None

    target = table_name(tree.this)
    values = tree.args.get("expression")
    row_alias = values.args.get("alias") if isinstance(values, exp.Values) else None
    new_row = row_alias.name.lower() if row_alias is not None else None
    if row_alias is not None and isinstance(values, exp.Values):
        if row_alias.args.get("columns"):
            rewriter.note("OPTION_UNSUPPORTED", "VALUES ... AS row(columns)")
            return None
        values.set("alias", None)
    _check_assignments(conflict.expressions, rewriter)
    for assignment in conflict.expressions:
        assignment.this.set("table", None)
        for call in list(assignment.expression.find_all(exp.Anonymous)):
            if call.name.upper() == "VALUES" and len(call.expressions) == 1:
                call.replace(exp.column(call.expressions[0].name, table="excluded"))
        for column in list(assignment.expression.find_all(exp.Column)):
            if column.table.lower() == new_row:
                column.set("table", exp.to_identifier("excluded"))
            elif not column.table:
                # Without a table PostgreSQL cannot tell the old row from the new one.
                column.set("table", exp.to_identifier(target))
    tree.set(
        "conflict",
        exp.OnConflict(
            conflict_keys=[exp.to_identifier(name) for name in key],
            action=exp.var("DO UPDATE"),
            expressions=conflict.expressions,
        ),
    )
    return tree


def _inserted_columns(tree: exp.Insert, table: Table | None) -> list[str]:
    if isinstance(tree.this, exp.Schema) and tree.this.expressions:
        return [column.name.lower() for column in tree.this.expressions]
    return list(table.columns) if table is not None else []


def _fill_identity(
    tree: exp.Insert, table: Table | None, names: list[str], rewriter: QueryRewriter
) -> None:
    """NULL asks MySQL for the next id. PostgreSQL needs DEFAULT for that."""
    identity = (
        next((c.name for c in table.columns.values() if c.auto_increment), None)
        if (table is not None)
        else None
    )
    if identity is None or identity not in names:
        return
    position = names.index(identity)
    values = tree.args.get("expression")
    rows = values.expressions if isinstance(values, exp.Values) else []
    explicit = not rows
    for row in rows:
        if position >= len(row.expressions):
            continue
        value = row.expressions[position]
        if isinstance(value, exp.Null) or value.sql() == "0":
            value.replace(exp.var("DEFAULT"))
        elif value.name.upper() != "DEFAULT":
            explicit = True
    if explicit:
        rewriter.note("IDENTITY_VALUE", identity)


def _conflict_key(
    catalog: Catalog, tree: exp.Insert, names: list[str], rewriter: QueryRewriter
) -> list[str] | None:
    table = catalog.table(tree.this)
    if table is None:
        rewriter.note("UPSERT_KEY_UNKNOWN", table_name(tree.this))
        return None
    # A key can only collide when the statement gives a value for each of its columns, or when
    # a column falls back to a constant default. Only the first case is decided here.
    candidates = [key for key in table.keys if set(key) <= set(names)]
    open_keys = [
        key
        for key in table.keys
        if key not in candidates and not any(table.columns[c].auto_increment for c in key)
    ]
    if len(candidates) != 1 or open_keys:
        rewriter.note("UPSERT_KEY_AMBIGUOUS", table.name)
        return None
    return candidates[0]


def _check_assignments(assignments: list[exp.Expr], rewriter: QueryRewriter) -> None:
    assigned: set[str] = set()
    for assignment in assignments:
        used = {
            column.name.lower()
            for column in assignment.expression.find_all(exp.Column)
            if column.table.lower() != "excluded"
        }
        for name in sorted(used & assigned):
            rewriter.note("ASSIGNMENT_ORDER", name)
        assigned.add(assignment.this.name.lower())


def _sources(
    tables: list[exp.Expr], rewriter: QueryRewriter
) -> tuple[list[exp.Expr], list[exp.Expr]] | None:
    """Flatten inner joins into tables and conditions."""
    sources: list[exp.Expr] = []
    conditions: list[exp.Expr] = []
    for table in tables:
        joins = table.args.get("joins") or []
        table.set("joins", None)
        sources.append(table)
        for join in joins:
            if join.args.get("side") or join.args.get("method") or join.args.get("using"):
                rewriter.note("OUTER_JOIN_WRITE")
                return None
            sources.append(join.this)
            if join.args.get("on") is not None:
                conditions.append(join.args["on"])
    if not all(isinstance(source, exp.Table | exp.Subquery) for source in sources):
        rewriter.note("WRITE_TARGET_UNCLEAR")
        return None
    return sources, conditions


def _join_where(tree: exp.Expr, conditions: list[exp.Expr]) -> None:
    where = tree.args.get("where")
    parts = [*conditions, *([where.this] if where is not None else [])]
    if parts:
        tree.set("where", exp.Where(this=exp.and_(*parts)))


def _pick(sources: list[exp.Expr], name: str) -> exp.Expr | None:
    found = [s for s in sources if name.lower() in {s.alias.lower(), s.name.lower()} - {""}]
    return found[0] if len(found) == 1 else None


def _update(tree: exp.Update, rewriter: QueryRewriter) -> exp.Expr | None:
    _check_assignments(tree.expressions, rewriter)
    if tree.this.args.get("joins"):
        flat = _sources([tree.this], rewriter)
        if flat is None:
            return None
        sources, conditions = flat
        owners = {_owner(item.this, sources, rewriter.catalog) for item in tree.expressions}
        owner = owners.pop() if len(owners) == 1 else None
        target = _pick(sources, owner) if owner is not None else None
        if not isinstance(target, exp.Table):
            rewriter.note("WRITE_TARGET_UNCLEAR")
            return None
        others = [source.copy() for source in sources if source is not target]
        _join_where(tree, conditions)
        tree.set("this", target.copy())
        first, *rest = others
        tree.set("from_", exp.From(this=first))
        first.set("joins", [exp.Join(this=item) for item in rest] or None)
    for assignment in tree.expressions:
        assignment.this.set("table", None)
    return tree


def _owner(column: exp.Expr, sources: list[exp.Expr], catalog: Catalog) -> str | None:
    """The source that an assigned column belongs to."""
    table = column.args.get("table")
    if table is not None:
        return str(table.name).lower()
    found = [
        source.alias_or_name.lower()
        for source in sources
        if (known := catalog.table(source)) is not None and column.name.lower() in known.columns
    ]
    return found[0] if len(found) == 1 else None


def _delete(tree: exp.Delete, rewriter: QueryRewriter) -> exp.Expr | None:
    targets = tree.args.get("tables") or []
    using = tree.args.get("using") or []
    if not targets and not using and not tree.this.args.get("joins"):
        return tree
    if len(targets) > 1:
        rewriter.note("WRITE_TARGET_UNCLEAR")
        return None
    flat = _sources(list(using) or [tree.this], rewriter)
    if flat is None:
        return None
    sources, conditions = flat
    target = _pick(sources, (targets[0] if targets else tree.this).name)
    if not isinstance(target, exp.Table):
        rewriter.note("WRITE_TARGET_UNCLEAR")
        return None
    _join_where(tree, conditions)
    others = [source.copy() for source in sources if source is not target]
    tree.set("tables", None)
    tree.set("this", target.copy())
    tree.set("using", others or None)
    return tree
