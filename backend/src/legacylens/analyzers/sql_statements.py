"""Split a SQL script into statements without parsing them.

One statement that cannot be parsed must not hide the others, so splitting is a separate step that
only understands quotes, comments and the DELIMITER command of the MySQL client.
"""

import re
from dataclasses import dataclass
from typing import Literal

SqlDialect = Literal["mysql", "postgres"]

_DELIMITER = re.compile(r"[ \t]*DELIMITER[ \t]+(\S+)[ \t]*(?:\r?\n|$)", re.IGNORECASE)
_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_]\w*)?\$")


@dataclass(frozen=True)
class Statement:
    """The text starts at the first character that is neither blank nor part of a comment."""

    text: str
    start_line: int
    end_line: int


def split_statements(script: str, dialect: SqlDialect = "mysql") -> list[Statement]:
    statements: list[Statement] = []
    delimiter = ";"
    position, start = 0, -1

    def finish(end: int) -> None:
        if start >= 0:
            text = script[start:end].rstrip()
            line = script.count("\n", 0, start) + 1
            statements.append(Statement(text, line, line + text.count("\n")))

    while position < len(script):
        at_line_start = position == 0 or script[position - 1] == "\n"
        command = _DELIMITER.match(script, position) if at_line_start and start < 0 else None
        if command and dialect == "mysql":
            delimiter = command.group(1)
            position = command.end()
        elif script.startswith(delimiter, position):
            finish(position)
            start = -1
            position += len(delimiter)
        elif (end := _comment_end(script, position, dialect)) is not None:
            # MySQL runs the content of /*! ... */, so it belongs to a statement.
            if start < 0 and script.startswith("/*!", position):
                start = position
            position = end
        else:
            if start < 0 and not script[position].isspace():
                start = position
            position = _token_end(script, position, dialect)
    finish(len(script))
    return statements


def _comment_end(script: str, position: int, dialect: SqlDialect) -> int | None:
    if script.startswith("/*", position):
        end = script.find("*/", position + 2)
        return len(script) if end < 0 else end + 2
    # MySQL needs a blank after "--". Without one it is a double minus.
    dashes = script.startswith("--", position) and (
        dialect == "postgres" or script[position + 2 : position + 3].strip() == ""
    )
    if dashes or (dialect == "mysql" and script[position] == "#"):
        end = script.find("\n", position)
        return len(script) if end < 0 else end
    return None


def _token_end(script: str, position: int, dialect: SqlDialect) -> int:
    """The end of a quoted section, or the next character."""
    quote = script[position]
    if quote == "$" and dialect == "postgres":
        opening = _DOLLAR_QUOTE.match(script, position)
        if opening:
            end = script.find(opening.group(), opening.end())
            return len(script) if end < 0 else end + len(opening.group())
    if quote not in "'\"`":
        return position + 1
    escapes = dialect == "mysql" and quote != "`"
    index = position + 1
    while index < len(script):
        if escapes and script[index] == "\\":
            index += 2
        elif script[index] != quote:
            index += 1
        elif script.startswith(quote, index + 1):
            index += 2
        else:
            return index + 1
    return len(script)
