import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from legacylens.retrieval.lexical import LexicalIndex, tokenize
from legacylens.retrieval.vectors import (
    EmbeddingError,
    FakeEmbedder,
    OllamaEmbedder,
    VectorIndex,
)


def test_tokens_from_code_and_japanese() -> None:
    assert tokenize("cancelOrder HTTPServer order_items") == [
        "cancel", "order", "http", "server", "order", "item",
    ]  # fmt: skip
    assert tokenize("受注を取り消す処理") == ["受注", "取", "消", "処理"]
    assert tokenize("在庫管理") == ["在庫", "庫管", "管理"]
    assert tokenize("cancelled cancel entries classes status") == [
        "cancel", "cancel", "entry", "class", "statu",
    ]  # fmt: skip


def test_rare_words_win_and_missing_words_find_nothing() -> None:
    index = LexicalIndex(["order list order", "order cancel", "stock"])
    assert [position for position, _ in index.search("cancel an order")] == [1, 0]
    assert index.search("weather") == []
    assert index.coverage("cancel order today", 1) == pytest.approx(2 / 3)
    assert LexicalIndex([]).search("x") == []


def test_vector_index_round_trip(tmp_path: Path) -> None:
    embedder = FakeEmbedder()
    index = VectorIndex.build(embedder, {"ev_a": "cancel order", "ev_b": "stock level"})
    index.save(tmp_path)
    loaded = VectorIndex.load(tmp_path, "fake")
    assert loaded is not None
    (best, _) = loaded.search(embedder.embed(["order"]), 5)
    assert best[0] == "ev_a"
    assert best[1] == pytest.approx(0.707, abs=0.01)
    assert VectorIndex.load(tmp_path, "another-model") is None
    assert VectorIndex.load(tmp_path / "missing", "fake") is None
    (tmp_path / "vectors.npy").write_bytes(b"broken")
    assert VectorIndex.load(tmp_path, "fake") is None
    with pytest.raises(EmbeddingError):
        loaded.search(np.ones((1, 3), dtype=np.float32), 1)


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500),
        httpx.Response(200, json={"embeddings": [[1.0]]}),
        httpx.Response(200, content=json.dumps({"x": 1})),
    ],
)
def test_unusable_embeddings_are_one_kind_of_error(reply: httpx.Response) -> None:
    embedder = OllamaEmbedder("http://m", "m", 1, httpx.MockTransport(lambda _: reply))
    with pytest.raises(EmbeddingError):
        embedder.embed(["a", "b"])
