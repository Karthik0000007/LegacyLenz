import json

import httpx
import pytest

from legacylens.generation.drafting import Description
from legacylens.generation.model import ModelError, OllamaProvider
from legacylens.generation.sql_suggestions import Suggestion
from legacylens.generation.wording import (
    is_sentence,
    japanese_terms,
    speaks_of_other_things,
    stray_latin_words,
    to_plain_style,
    unknown_identifiers,
)

GOOD = json.dumps(
    {"description_en": "Handles orders.", "description_ja": "受注", "evidence_ids": []}
)


def provider(*replies: str | Exception | int) -> tuple[OllamaProvider, list[dict[str, object]]]:
    queue = list(replies)
    requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply)
        return httpx.Response(200, json={"message": {"content": reply}})

    return OllamaProvider("http://model", "m", 1, httpx.MockTransport(respond)), requests


def test_valid_output_is_parsed_and_request_is_deterministic() -> None:
    model, requests = provider(GOOD)
    assert model.generate("s", "u", Description).value.description_ja == "受注"
    assert requests[0]["options"]["temperature"] == 0  # type: ignore[index]
    assert "tools" not in requests[0]


def test_limits_that_ollama_cannot_handle_are_checked_by_us_instead() -> None:
    long_sql = json.dumps({"target_sql": "x" * 6001, "explanation": "Too long."})
    model, requests = provider(long_sql, long_sql)
    with pytest.raises(ModelError, match="GENERATION_INVALID"):
        model.generate("s", "u", Suggestion)
    fields = requests[0]["format"]["properties"]  # type: ignore[index]
    assert "maxLength" not in fields["target_sql"]
    assert fields["explanation"]["maxLength"] == 1000


def test_invalid_output_is_retried_once_only() -> None:
    model, requests = provider("not json", GOOD)
    assert model.generate("s", "u", Description).value.description_en == "Handles orders."
    model, requests = provider("not json", "{}", GOOD)
    with pytest.raises(ModelError, match="GENERATION_INVALID"):
        model.generate("s", "u", Description)
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.ReadTimeout("x"), "MODEL_TIMEOUT"),
        (httpx.ConnectError("x"), "MODEL_UNAVAILABLE"),
        (404, "MODEL_UNAVAILABLE"),
    ],
)
def test_runtime_problems_have_stable_codes(reply: Exception | int, code: str) -> None:
    model, _ = provider(reply)
    with pytest.raises(ModelError, match=code):
        model.generate("s", "u", Description)


def test_unknown_identifiers_are_found_in_both_languages() -> None:
    evidence = "def get_order(id): return db.fetch(OrderRow)"
    assert unknown_identifiers("Uses get_order and OrderRow. 受注を処理する。", evidence) == set()
    assert unknown_identifiers("Calls delete_order via /admin", evidence) == {
        "delete_order",
        "/admin",
    }
    assert unknown_identifiers("PaymentServiceを呼び出す", evidence) == {"PaymentService"}
    assert unknown_identifiers("OrderRowを取得する", evidence) == set()
    assert unknown_identifiers("Loads data, e.g. orders.", evidence) == set()
    assert unknown_identifiers("Uses MySQL.", "import mysql.connector") == set()


def test_garbled_japanese_from_a_small_model_is_found() -> None:
    reference = "api.orders calculates prices using Decimal."
    assert stray_latin_words("Decimalを使用して計算する。", reference) == set()
    assert stray_latin_words("デカimalsを使用して計算する。", reference) == {"imals"}
    assert stray_latin_words("apiordersモジュールの処理。", reference) == {"apiorders"}
    assert stray_latin_words("このGETHTTPエンドポイント", "This GET HTTP endpoint") == set()


def test_design_documents_use_the_plain_style() -> None:
    assert to_plain_style("数量を更新します。") == "数量を更新する。"
    assert to_plain_style("一覧を返します") == "一覧を返す"
    assert to_plain_style("入口です。処理を行います。") == "入口である。処理を行う。"
    assert to_plain_style("作成しますので、") == "作成しますので、"
    assert to_plain_style("レポートを生成します。する") == "レポートを生成する"
    assert to_plain_style("在庫を置き換えるする。") == "在庫を置き換える。"
    assert to_plain_style("処理を行っています。") == "処理を行っている。"
    assert to_plain_style("動作を示す。する") == "動作を示す"
    assert to_plain_style("一覧がありますする") == "一覧がある"
    assert to_plain_style("コードをコンパイルする。") == "コードをコンパイルする。"


def test_only_complete_sentences_count_as_descriptions() -> None:
    assert is_sentence("Lists orders.", "受注の一覧を返す。")
    assert not is_sentence("POST /orders/{id}", "受注を登録する。")
    assert not is_sentence("Lists orders.", "/orders POST")
    assert not is_sentence("Lists orders.", "受注を返すエンドポイントは。")
    # The right script for each language. Quoting a Japanese name in English is fine.
    assert not is_sentence("エンドポイント /vets 返回一个Vets对象 vetRepository", "一覧を返す。")
    assert not is_sentence("Lists orders.", "受注の一覧を返す форма。")
    assert not is_sentence("Adds up the sales.", "売上总额を計算する。")
    assert is_sentence("Adds up the sales.", "売上総額を計算する。")
    assert is_sentence("Adds the prefix 得意先 to the name of a customer.", "接頭辞を付ける。")


def test_only_terms_from_the_source_are_suggested() -> None:
    assert japanese_terms("def find_pending(orderId): ...  # ShipmentService") == {
        "order": "注文",
        "shipment": "出荷",
        "pending": "未処理",
    }
    assert japanese_terms("inventories, properties, orders") == {
        "inventory": "在庫",
        "property": "プロパティ",
        "order": "注文",
    }
    assert japanese_terms("border = reorder(recorder)") == {}
    assert japanese_terms("def health(): ...") == {"health check": "ヘルスチェック"}


def test_a_translation_about_something_else_is_found() -> None:
    assert speaks_of_other_things("Finds customers by name.", "在庫を読み込む。")
    assert not speaks_of_other_things("Finds customers by name.", "顧客を名前で検索する。")
    # Synonyms, a missing word and texts without such words are no reason to complain.
    assert not speaks_of_other_things("Updates the inventory.", "在庫を更新する。")
    assert not speaks_of_other_things("Ships an order.", "注文の出荷を行う。")
    assert not speaks_of_other_things("Finds customers by name.", "名前で検索する。")
