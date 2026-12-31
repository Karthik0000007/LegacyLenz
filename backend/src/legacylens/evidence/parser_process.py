"""The program that reads untrusted files. Started and killed by isolated.py.

It knows no secrets: its environment is empty, and it answers one JSON line for every JSON line.
"""

import base64
import json
import os
import sys
from collections.abc import Callable
from dataclasses import asdict

from legacylens.analyzers.facts import ParseIssue
from legacylens.core.types import Json
from legacylens.evidence.scan import FileScan, scan_file
from legacylens.migration.catalog import Catalog, build_catalog
from legacylens.migration.convert import convert_script

MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024


def main() -> None:
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    # Nothing else may write into the answers, not even a library that prints a warning.
    answers = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    _write(answers.fileno(), "ready")
    for line in sys.stdin.buffer:
        task, arguments = json.loads(line)
        try:
            answer = {"result": _TASKS[task](*arguments)}
        except Exception as error:
            # The name is enough. Messages can quote the source.
            answer = {"failed": type(error).__name__}
        _write(answers.fileno(), answer)


def _write(descriptor: int, answer: object) -> None:
    data = memoryview(json.dumps(answer).encode() + b"\n")
    while data:
        data = data[os.write(descriptor, data) :]


def _scan(path: str, language: str | None, data: str) -> Json:
    try:
        return asdict(scan_file(path, language, base64.b64decode(data)))
    except (MemoryError, RecursionError):
        issue = ParseIssue("PARSER_LIMIT", "The file could not be parsed safely.")
        return asdict(FileScan(path, language, "failed", issues=[issue]))


def _build_catalog(scripts: list[tuple[str, str]]) -> Json:
    return build_catalog(scripts).to_json()


def _convert(script: str, catalog: Json) -> list[Json]:
    statements = convert_script(script, Catalog.from_json(catalog))
    return [
        {**asdict(item), "findings": [asdict(finding) for finding in item.findings]}
        for item in statements
    ]


_TASKS: dict[str, Callable[..., object]] = {
    "scan": _scan,
    "catalog": _build_catalog,
    "convert": _convert,
}


if __name__ == "__main__":
    main()
