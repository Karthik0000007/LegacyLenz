"""Parse files in a separate process that can be killed.

Imported source is untrusted. A file that makes a parser hang, crash or use too much memory must
cost only that file, not the worker. The process is a program of its own, not a copy of the
worker, so it holds no credentials and only the modules it needs. Results come back as JSON,
because unpickling data from a process that handled hostile input could run code here.
"""

import base64
import json
import logging
import os
import subprocess  # nosec B404
import sys
import threading
from types import TracebackType
from typing import Any, Self, cast

from legacylens.analyzers.facts import Fact, ParseIssue
from legacylens.core.types import Json
from legacylens.evidence.scan import Chunk, FileScan
from legacylens.ingestion.secrets import SecretFinding

logger = logging.getLogger(__name__)

START_TIMEOUT_SECONDS = 60
# Isolated mode ignores the current directory and PYTHON* variables.
COMMAND = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "legacylens.evidence.parser_process"]


class ParserFailedError(Exception):
    """The parser process crashed or reached a limit."""


class ParserProcess:
    """Use as a context manager. The process is started on demand and reused between files."""

    def __init__(self, timeout_seconds: float) -> None:
        self._timeout = timeout_seconds
        self._process: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self._stop()

    def scan(self, path: str, language: str | None, data: bytes) -> FileScan:
        try:
            return _decode(self._call("scan", path, language, base64.b64encode(data).decode()))
        except TimeoutError:
            return _failed(path, language, "PARSE_TIMEOUT", "Parsing took too long.")
        except ParserFailedError as error:
            logger.warning("parser_failed", extra={"error_code": str(error)})
            return _failed(path, language, "PARSER_CRASHED", "The parser stopped unexpectedly.")

    def build_catalog(self, scripts: list[tuple[str, str]]) -> Json:
        """What SQL scripts say about their tables. Raises ParserFailedError or TimeoutError."""
        return cast(Json, self._call("catalog", scripts))

    def convert(self, script: str, catalog: Json) -> list[Json]:
        """Converted statements in JSON form. Raises ParserFailedError or TimeoutError."""
        return cast(list[Json], self._call("convert", script, catalog))

    def _call(self, task: str, *arguments: object) -> Any:
        process = self._start()
        answer = self._exchange(process, json.dumps([task, arguments]).encode(), self._timeout)
        if "failed" in answer:
            raise ParserFailedError(answer["failed"])
        return answer["result"]

    def _start(self) -> "subprocess.Popen[bytes]":
        if self._process is None:
            self._process = subprocess.Popen(  # noqa: S603  # nosec B603  # a constant command
                COMMAND,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                # Error output can quote the source.
                stderr=subprocess.DEVNULL,
                # Windows cannot start a program without this variable.
                env={k: v for k, v in os.environ.items() if k.upper() == "SYSTEMROOT"},
            )
            # The first line says that all imports are done, so they do not count as parsing time.
            self._exchange(self._process, b"", START_TIMEOUT_SECONDS)
        return self._process

    def _exchange(self, process: "subprocess.Popen[bytes]", request: bytes, timeout: float) -> Any:
        """Send one line, if there is one, and read one line. Killing the process ends both."""
        expired = threading.Event()

        def stop() -> None:
            expired.set()
            process.kill()

        assert process.stdin is not None and process.stdout is not None  # noqa: S101  # nosec B101
        timer = threading.Timer(timeout, stop)
        timer.start()
        try:
            if request:
                process.stdin.write(request + b"\n")
                process.stdin.flush()
            line = process.stdout.readline()
            if line.endswith(b"\n"):
                return json.loads(line)
            reason = "PROCESS_ENDED"
        except (OSError, ValueError) as error:
            reason = type(error).__name__
        finally:
            timer.cancel()
        self._stop()
        if expired.is_set():
            raise TimeoutError
        raise ParserFailedError(reason)

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    # Unsent data of a killed process.
                    logger.debug("parser_pipe_closed")


def _decode(values: Json) -> FileScan:
    values["facts"] = [Fact(**item) for item in values["facts"]]
    values["chunks"] = [Chunk(**item) for item in values["chunks"]]
    values["issues"] = [ParseIssue(**item) for item in values["issues"]]
    values["secrets"] = [SecretFinding(**item) for item in values["secrets"]]
    return FileScan(**values)


def _failed(path: str, language: str | None, code: str, message: str) -> FileScan:
    return FileScan(path, language, "failed", issues=[ParseIssue(code, message)])
