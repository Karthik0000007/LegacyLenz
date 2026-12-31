"""Local model access. The model gets text and returns JSON; it has no tools of any kind."""

import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ValidationError

from legacylens.observability.metrics import MODEL_LATENCY, MODEL_REQUESTS

MAX_OUTPUT_TOKENS = 400
CONTEXT_TOKENS = 4096
# Ollama turns the schema into a grammar. Above this it gives up and ignores the whole schema.
MAX_GRAMMAR_LENGTH = 2000


class ModelError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Generation[T: BaseModel]:
    value: T
    model: str
    latency_ms: int


class ModelProvider(Protocol):
    name: str

    def generate[T: BaseModel](
        self, system: str, user: str, output: type[T], schema: dict[str, Any] | None = None
    ) -> Generation[T]: ...


class OllamaProvider:
    def __init__(
        self,
        base_url: str,
        model: str,
        timeout_seconds: float,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.name = model
        self._client = httpx.Client(
            base_url=base_url, timeout=timeout_seconds, transport=transport, trust_env=False
        )

    def generate[T: BaseModel](
        self, system: str, user: str, output: type[T], schema: dict[str, Any] | None = None
    ) -> Generation[T]:
        """Return validated output. Invalid output gets exactly one more attempt."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        started = time.monotonic()
        for _ in range(2):
            content = self._chat(messages, schema or output.model_json_schema())
            try:
                value = output.model_validate_json(content)
            except ValidationError:
                messages = [
                    *messages[:2],
                    {"role": "user", "content": "Return only JSON that matches the schema."},
                ]
                continue
            return Generation(value, self.name, round((time.monotonic() - started) * 1000))
        raise ModelError("GENERATION_INVALID")

    def _chat(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        try:
            response = self._client.post(
                "/api/chat",
                json={
                    "model": self.name,
                    "messages": messages,
                    "stream": False,
                    "format": _for_grammar(schema),
                    "options": {
                        "temperature": 0,
                        "seed": 1,
                        "num_predict": MAX_OUTPUT_TOKENS,
                        "num_ctx": CONTEXT_TOKENS,
                    },
                },
            )
            response.raise_for_status()
            return str(response.json()["message"]["content"])
        except httpx.TimeoutException as error:
            raise ModelError("MODEL_TIMEOUT") from error
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise ModelError("MODEL_UNAVAILABLE") from error


def _for_grammar(schema: Any) -> Any:
    """The schema without long length limits. The answer itself is still checked against them."""
    if isinstance(schema, dict):
        return {
            key: _for_grammar(value)
            for key, value in schema.items()
            if not (key == "maxLength" and isinstance(value, int) and value > MAX_GRAMMAR_LENGTH)
        }
    if isinstance(schema, list):
        return [_for_grammar(value) for value in schema]
    return schema


class MeasuredProvider:
    """Counts requests and their duration. Prompts and answers stay out of the metrics."""

    def __init__(self, provider: ModelProvider) -> None:
        self.name = provider.name
        self._provider = provider

    def generate[T: BaseModel](
        self, system: str, user: str, output: type[T], schema: dict[str, Any] | None = None
    ) -> Generation[T]:
        task = output.__name__
        started = time.monotonic()
        try:
            result = self._provider.generate(system, user, output, schema)
        except ModelError as error:
            MODEL_REQUESTS.labels(self.name, task, error.code).inc()
            raise
        MODEL_REQUESTS.labels(self.name, task, "ok").inc()
        MODEL_LATENCY.labels(self.name, task).observe(time.monotonic() - started)
        return result


class FakeProvider:
    """Deterministic output for tests and for demos without a model runtime."""

    name = "fake"

    def generate[T: BaseModel](
        self, system: str, user: str, output: type[T], schema: dict[str, Any] | None = None
    ) -> Generation[T]:
        ids = [line.split('"')[1] for line in user.splitlines() if line.startswith("<evidence id=")]
        japanese = "言語モデルを使用せずに生成した仮の説明です。"
        english = "Placeholder description produced without a language model."
        values = {
            "description_en": english,
            "description_ja": japanese,
            "evidence_ids": ids[:1],
            "answer": english,
            "answers_question": bool(ids),
            "target_sql": "SELECT 1 AS placeholder",
            "explanation": english,
        }
        wanted = {name: values[name] for name in output.model_fields}
        return Generation(output.model_validate(wanted), self.name, 0)
