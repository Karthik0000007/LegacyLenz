"""Decode source files, including the encodings common in Japanese legacy systems."""

from dataclasses import dataclass


@dataclass(frozen=True)
class DecodedText:
    text: str
    encoding: str


def decode_source(data: bytes) -> DecodedText | None:
    """Return text with normalized line endings, or None when the file is not readable text."""
    if b"\0" in data:
        return None
    try:
        return DecodedText(_normalize(data.decode("utf-8-sig")), "utf-8")
    except UnicodeDecodeError:
        pass

    candidates: list[tuple[int, DecodedText]] = []
    for encoding in ("cp932", "euc_jp"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        # EUC-JP bytes often decode "successfully" as Shift_JIS, but into runs of half-width
        # katakana, which real source rarely contains.
        half_width = sum("\uff61" <= char <= "\uff9f" for char in text)
        candidates.append((half_width, DecodedText(_normalize(text), encoding)))
    return min(candidates, key=lambda item: item[0])[1] if candidates else None


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")
