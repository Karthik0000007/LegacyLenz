"""Keyword search with BM25. It works without a model and suits identifiers and error texts."""

import math
import re
from collections import Counter, defaultdict
from collections.abc import Sequence

K1 = 1.2
B = 0.75
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_STOP_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "did",
        "do",
        "does",
        "for",
        "from",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "there",
        "this",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
    ]
)


def tokenize(text: str) -> list[str]:
    """Split camelCase and snake_case names. Japanese has no spaces, so it becomes letter pairs.

    Hiragana is left out, because it mostly carries grammar.
    """
    tokens: list[str] = []
    for run in re.findall(r"[A-Za-z]+|[0-9]+|[一-龯々ァ-ヶー]+", _CAMEL.sub(" ", text)):
        if run.isascii():
            word = run.lower()
            if word not in _STOP_WORDS:
                tokens.append(_stem(word))
        elif len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _stem(word: str) -> str:
    """Treat simple plurals and verb forms as one word: orders, order, cancelled, cancel."""
    for suffix, minimum in (("ies", 5), ("ing", 6), ("ed", 5), ("es", 5), ("s", 4)):
        if word.endswith(suffix) and len(word) >= minimum and not word.endswith("ss"):
            stem = word[: -len(suffix)]
            if suffix == "ies":
                return stem + "y"
            if suffix in {"ing", "ed"} and len(stem) > 3 and stem[-1] == stem[-2]:
                return stem[:-1]
            if suffix == "es" and not stem.endswith(("s", "x", "z", "ch", "sh")):
                return word[:-1]
            return stem
    return word


class LexicalIndex:
    def __init__(self, texts: Sequence[str]) -> None:
        self._lengths: list[int] = []
        self._postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for position, text in enumerate(texts):
            counts = Counter(tokenize(text))
            self._lengths.append(sum(counts.values()))
            for token, count in counts.items():
                self._postings[token].append((position, count))
        self._average = sum(self._lengths) / len(self._lengths) if self._lengths else 0.0

    def search(self, query: str) -> list[tuple[int, float]]:
        """Matching positions, best first."""
        scores: dict[int, float] = defaultdict(float)
        for token in set(tokenize(query)):
            postings = self._postings.get(token, [])
            rarity = math.log(
                1 + (len(self._lengths) - len(postings) + 0.5) / (len(postings) + 0.5)
            )
            for position, count in postings:
                length = 1 - B + B * self._lengths[position] / self._average
                scores[position] += rarity * count * (K1 + 1) / (count + K1 * length)
        return sorted(scores.items(), key=lambda item: (-item[1], item[0]))

    def coverage(self, query: str, position: int) -> float:
        """The share of the query's words that a text contains."""
        tokens = set(tokenize(query))
        found = sum(
            any(p == position for p, _ in self._postings.get(token, [])) for token in tokens
        )
        return found / len(tokens) if tokens else 0.0
