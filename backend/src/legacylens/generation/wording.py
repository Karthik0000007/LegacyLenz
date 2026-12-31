"""Checks and small corrections for text written by the model."""

import re

# snake_case, camelCase, dotted names and URL paths: words that look like code.
# ASCII only, so that Japanese text directly after a name is not read as part of it.
_IDENTIFIER = re.compile(
    r"/[A-Za-z][\w/{}-]*|[A-Za-z]\w*(?:\.[A-Za-z]\w*)+|[A-Za-z]\w*_\w+|[A-Za-z]*[a-z][A-Z]\w*",
    re.ASCII,
)
_ABBREVIATIONS = {"e.g", "i.e"}
_JAPANESE = re.compile(r"[ぁ-んァ-ヶ一-龯]")
_LATIN_WORD = re.compile(r"[A-Za-z]{3,}")
# Cyrillic, Thai and Korean. Small models sometimes switch to another language.
_OTHER_SCRIPT = re.compile(r"[\u0400-\u04ff\u0e00-\u0e7f\uac00-\ud7af]")
# A Japanese sentence never ends in one of these particles.
_CUT_OFF = re.compile(r"[はがをへ、，]。?$")

_END = r"(?=[。）]|$)"
_PLAIN_STYLE = [
    # Told to end in する, a small model sometimes adds it to a finished sentence.
    (re.compile(r"(?<=[るす])(。?)する(?=。?$)"), ""),
    # Verbs from a noun, such as 作成します, and verbs with one character, such as 返します.
    (re.compile(rf"([一-龯ァ-ヶー]{{2,}})します{_END}"), r"\1する"),
    (re.compile(rf"([一-龯])します{_END}"), r"\1す"),
    (re.compile(rf"([てで])います{_END}"), r"\1いる"),
    (re.compile(rf"あります{_END}"), "ある"),
    (re.compile(rf"されます{_END}"), "される"),
    (re.compile(rf"行います{_END}"), "行う"),
    (re.compile(rf"含みます{_END}"), "含む"),
    (re.compile(rf"書きます{_END}"), "書く"),
    (re.compile(rf"できます{_END}"), "できる"),
    (re.compile(rf"です{_END}"), "である"),
]

# Usual words of Japanese design documents. Small models write オーダー or 健康チェック instead.
_GLOSSARY = {
    "order": "注文",
    "customer": "顧客",
    "product": "商品",
    "stock": "在庫",
    "inventory": "在庫",
    "shipment": "出荷",
    "invoice": "請求書",
    "payment": "支払い",
    "price": "価格",
    "quantity": "数量",
    "sales": "売上",
    "monthly": "月次",
    "pending": "未処理",
    "user": "ユーザー",
    "report": "レポート",
    "health check": "ヘルスチェック",
    "router": "ルーター",
    "endpoint": "エンドポイント",
    "entry point": "エントリポイント",
    "interface": "インターフェース",
    "property": "プロパティ",
    "schema": "スキーマ",
    "cache": "キャッシュ",
    "exception": "例外",
}
# How a term appears in code, where that differs.
_IN_CODE = {"health check": "health"}
# Things that a translation must not exchange for each other.
_THINGS = ("order", "customer", "stock", "inventory", "shipment", "invoice", "payment")
_WORD_START = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|_")


def japanese_terms(text: str) -> dict[str, str]:
    """The usual Japanese word for each known term in the text, also inside names."""
    words = _WORD_START.sub(" ", text).lower()
    return {
        term: japanese
        for term, japanese in _GLOSSARY.items()
        if _has_word(words, _IN_CODE.get(term, term))
    }


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"\b{word.removesuffix('y')}(?:y|ies|s|es)?\b", text) is not None


def speaks_of_other_things(english: str, japanese: str) -> bool:
    """One language is about customers and the other about stock, for example.

    Only a complete mismatch counts, because a translation may leave a word out.
    """
    in_english = {_GLOSSARY[thing] for thing in _THINGS if _has_word(english.lower(), thing)}
    in_japanese = {_GLOSSARY[thing] for thing in _THINGS if _GLOSSARY[thing] in japanese}
    return bool(in_english and in_japanese) and not in_english & in_japanese


def is_japanese(text: str) -> bool:
    return _JAPANESE.search(text) is not None


def to_plain_style(japanese: str) -> str:
    """Change common です・ます endings to the である style of design documents."""
    for pattern, replacement in _PLAIN_STYLE:
        japanese = pattern.sub(replacement, japanese)
    return japanese


def is_cut_off(text: str) -> bool:
    return is_japanese(text) and _CUT_OFF.search(text.strip()) is not None


def is_sentence(english: str, japanese: str) -> bool:
    """Reject text that only repeats a name, such as "POST /orders", or that stops halfway.

    Text that starts with "--" or "//" is a comment copied from the source.
    """
    if english.lstrip().startswith(("--", "//", "#", "/*")):
        return False
    words = _LATIN_WORD.findall(_IDENTIFIER.sub(" ", english))
    letters = _JAPANESE.findall(_IDENTIFIER.sub(" ", japanese))
    return (
        len(words) >= 2
        and len(letters) >= 4
        and _is_english(english)
        and not is_cut_off(japanese)
        and _OTHER_SCRIPT.search(japanese) is None
        and not any(_is_foreign_kanji(character) for character in japanese)
    )


def _is_foreign_kanji(character: str) -> bool:
    """Chinese characters that Japanese does not use, such as 总 instead of 総."""
    if not "\u4e00" <= character <= "\u9fff":
        return False
    try:
        character.encode("cp932")
    except UnicodeEncodeError:
        return True
    return False


def _is_english(text: str) -> bool:
    """A sentence may quote a Japanese name, but most of its letters have to be Latin."""
    letters = [character for character in text if character.isalpha()]
    return sum(character.isascii() for character in letters) > 0.8 * len(letters)


def unknown_identifiers(text: str, evidence_text: str) -> set[str]:
    """Code-like words in the text that do not occur in the cited evidence.

    Case is ignored, because prose writes "MySQL" where code writes "mysql".
    """
    known = evidence_text.lower()
    words = set(_IDENTIFIER.findall(text)) - _ABBREVIATIONS
    return {word for word in words if word.lower() not in known}


def stray_latin_words(japanese: str, reference: str) -> set[str]:
    """Latin words in the Japanese text that appear in neither the English text nor the source.

    Small models sometimes break words apart, such as "デカimals" for "Decimal".
    """
    known = {word.lower() for word in _LATIN_WORD.findall(reference)}
    return {
        word
        for word in _LATIN_WORD.findall(japanese)
        if word.lower() not in known
        and not (word.isupper() and _is_joined_from(word.lower(), known))
    }


def _is_joined_from(word: str, known: set[str]) -> bool:
    """Known words without a space between them, such as "GETHTTP"."""
    return word in known or any(
        word[:end] in known and _is_joined_from(word[end:], known)
        for end in range(3, len(word) - 2)
    )
