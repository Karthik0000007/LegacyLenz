"""Date formats and units.

SQLGlot copies letters in a format string as they are, but TO_CHAR would read some of them as
patterns: the T in "%dT%H" becomes the ordinal suffix TH. Literal text is therefore quoted here.
"""

# SQLGlot stores MySQL formats with the format codes of Python.
_PATTERNS = {
    "Y": "YYYY",
    "y": "YY",
    "m": "MM",
    "-m": "FMMM",
    "d": "DD",
    "-d": "FMDD",
    "H": "HH24",
    "-H": "FMHH24",
    "I": "HH12",
    "-I": "FMHH12",
    "M": "MI",
    "S": "SS",
    "f": "US",
    "p": "AM",
    "j": "DDD",
    "B": "FMMonth",
    "b": "Mon",
    "A": "FMDay",
    "a": "Dy",
}
_COMBINED = {"T": "%H:%M:%S", "F": "%Y-%m-%d", "X": "%H:%M:%S", "r": "%I:%M:%S %p"}

INTERVAL_UNITS = {"SECOND", "MINUTE", "HOUR", "DAY", "WEEK", "MONTH", "YEAR"}
SECONDS = {"SECOND": 1, "MINUTE": 60, "HOUR": 3600, "DAY": 86400, "WEEK": 604800}
MONTHS = {"MONTH": 1, "QUARTER": 3, "YEAR": 12}


def to_char_format(python_format: str) -> str | None:
    """The TO_CHAR pattern, or None when a code has no equivalent."""
    for code, value in _COMBINED.items():
        python_format = python_format.replace(f"%{code}", value)
    result, text, index = "", "", 0

    def flush() -> str:
        # Punctuation is copied by TO_CHAR. Letters and digits need quotes.
        if any(character.isalnum() for character in text):
            return '"' + text.replace('"', '\\"') + '"'
        return text

    while index < len(python_format):
        if python_format[index] != "%":
            text += python_format[index]
            index += 1
            continue
        length = 2 if python_format[index + 1 : index + 2] == "-" else 1
        code = python_format[index + 1 : index + 1 + length]
        index += 1 + length
        if code == "%":
            text += "%"
        elif code in _PATTERNS:
            result += flush() + _PATTERNS[code]
            text = ""
        else:
            return None
    return result + flush()
