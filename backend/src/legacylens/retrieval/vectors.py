"""Semantic search with local embeddings and FAISS."""

import json
import zlib
from pathlib import Path
from typing import Protocol

import faiss
import httpx
import numpy as np
from numpy.typing import NDArray

from legacylens.retrieval.lexical import tokenize

BATCH_SIZE = 16
Matrix = NDArray[np.float32]


class EmbeddingError(Exception):
    """The embedding model could not be used. Search continues without it."""


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> Matrix: ...


class OllamaEmbedder:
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

    def embed(self, texts: list[str]) -> Matrix:
        request = {"model": self.name, "input": texts, "truncate": True}
        try:
            response = self._client.post("/api/embed", json=request)
            if response.is_error:
                # Loading the model can fail while another model still holds the memory.
                response = self._client.post("/api/embed", json=request)
            response.raise_for_status()
            matrix = np.array(response.json()["embeddings"], dtype=np.float32)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise EmbeddingError("EMBEDDING_UNAVAILABLE") from error
        if matrix.ndim != 2 or len(matrix) != len(texts) or not np.isfinite(matrix).all():
            raise EmbeddingError("EMBEDDING_INVALID")
        return matrix


class FakeEmbedder:
    """Deterministic vectors from words, for tests and for demos without a model runtime."""

    name = "fake"

    def embed(self, texts: list[str]) -> Matrix:
        matrix = np.zeros((len(texts), 256), dtype=np.float32)
        for row, text in enumerate(texts):
            for token in tokenize(text):
                matrix[row, zlib.crc32(token.encode()) % 256] += 1
        return matrix


class VectorIndex:
    """Cosine similarity over all vectors. An exact index is fast enough for one repository."""

    def __init__(self, model: str, evidence_ids: list[str], vectors: Matrix) -> None:
        self.model = model
        self.evidence_ids = evidence_ids
        self._vectors = np.ascontiguousarray(vectors, dtype=np.float32)
        faiss.normalize_L2(self._vectors)
        self._index = faiss.IndexFlatIP(self._vectors.shape[1])
        self._index.add(self._vectors)

    @classmethod
    def build(cls, embedder: Embedder, texts: dict[str, str]) -> "VectorIndex":
        values = list(texts.values())
        batches = [
            embedder.embed(values[start : start + BATCH_SIZE])
            for start in range(0, len(values), BATCH_SIZE)
        ]
        return cls(embedder.name, list(texts), np.concatenate(batches))

    def search(self, query: Matrix, limit: int) -> list[tuple[str, float]]:
        vector = np.ascontiguousarray(query, dtype=np.float32).reshape(1, -1)
        if vector.shape[1] != self._index.d:
            raise EmbeddingError("EMBEDDING_INVALID")
        faiss.normalize_L2(vector)
        scores, positions = self._index.search(vector, min(limit, len(self.evidence_ids)))
        return [
            (self.evidence_ids[position], float(score))
            for score, position in zip(scores[0], positions[0], strict=True)
            if position >= 0
        ]

    def save(self, folder: Path) -> None:
        """Only plain numbers are stored, because loading a FAISS file can run crafted code."""
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "vectors.tmp").open("wb") as file:
            np.save(file, self._vectors, allow_pickle=False)
        (folder / "vectors.tmp").replace(folder / "vectors.npy")
        # The manifest is written last. Without it the index counts as missing.
        manifest = {"model": self.model, "evidence_ids": self.evidence_ids}
        (folder / "index.tmp").write_text(json.dumps(manifest), "utf-8")
        (folder / "index.tmp").replace(folder / "index.json")

    @classmethod
    def load(cls, folder: Path, model: str) -> "VectorIndex | None":
        try:
            manifest = json.loads((folder / "index.json").read_text("utf-8"))
            vectors = np.load(folder / "vectors.npy", allow_pickle=False)
        except (OSError, ValueError):
            return None
        if manifest["model"] != model or len(vectors) != len(manifest["evidence_ids"]):
            return None
        return cls(model, manifest["evidence_ids"], vectors)
