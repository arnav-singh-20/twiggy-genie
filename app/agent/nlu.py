"""Small, predictable text rules. Used where a wrong guess by an LLM would be unsafe:
deciding whether the user said yes, and noticing allergies mentioned in chat."""

import re

from app.guardrails import ALLERGEN_ALIASES, KNOWN_ALLERGENS, normalise_allergens

_YES = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "y",
    "ok",
    "okay",
    "sure",
    "confirm",
    "confirmed",
    "proceed",
    "place",
    "ahead",
    "haan",
    "han",
    "haanji",
    "bilkul",
    "theek",
    "thik",
}
_YES_FILLER = {
    "please",
    "it",
    "the",
    "order",
    "go",
    "do",
    "kar",
    "karo",
    "ji",
    "hai",
    "now",
    "that",
    "this",
    "i",
    "am",
    "thanks",
    "thank",
    "you",
    "de",
    "dijiye",
    "genie",
    "looks",
    "good",
}
_NO = {"no", "nope", "nah", "nahi", "nahin", "cancel", "stop", "dont", "mat", "ruko", "wait", "not"}
_NO_FILLER = _YES_FILLER | {"ok", "okay", "sure", "now", "yet", "never", "mind", "rehne", "place"}


def classify_reply(text: str) -> str:
    """'yes' only if the whole message is agreement. "yes but make it two" is 'other'."""
    tokens = re.findall(r"[a-z]+", text.lower().replace("'", "").replace("’", ""))
    if re.search(r"\d", text) or not tokens:
        return "other"
    if set(tokens) & _NO:
        return "no" if set(tokens) <= _NO | _NO_FILLER else "other"
    if set(tokens) & _YES and set(tokens) <= _YES | _YES_FILLER:
        return "yes"
    return "other"


_NAMES = "|".join(sorted({*KNOWN_ALLERGENS, *(a for a in ALLERGEN_ALIASES)}, key=len, reverse=True)).replace("_", "[ _]")
_LIST = rf"(?:{_NAMES})(?:\s*(?:,|and|or|&)\s*(?:{_NAMES}))*"
_AVOID = re.compile(
    rf"\b(?:no|without|avoid|bina|except|nothing with|not with|allergic to|allergy to|allergy of|can(?:no|')?t (?:have|eat))\s+(?:any\s+)?({_LIST})\b"
    rf"|\b({_NAMES})[\s-]*(?:free|allergy|allergic|se allergy|nahi|mat)\b",
    re.IGNORECASE,
)
_I_AM = re.compile(r"\b(?:i am|i'm|im|i’m|we are|we're|main)\s+(?:a\s+|pure\s+|strictly\s+)*(vegetarian|veg|jain|eggetarian)\b", re.IGNORECASE)


def extract_limits(text: str) -> tuple[list[str], str | None]:
    """Allergens and diet the user states about themselves, e.g. "no peanuts, I am vegetarian"."""
    found: list[str] = []
    for match in _AVOID.finditer(text):
        chunk = match.group(1) or match.group(2)
        found += [m.group(0) for m in re.finditer(_NAMES, chunk, re.IGNORECASE)]
    diet = _I_AM.search(text)
    diet_name = {"vegetarian": "veg", "veg": "veg"}.get(diet.group(1).lower(), diet.group(1).lower()) if diet else None
    return normalise_allergens(found), diet_name


def without_limits(text: str) -> str:
    """The message minus those phrases, so "no peanuts" is not read as a search for peanuts."""
    return _I_AM.sub(" ", _AVOID.sub(" ", text))
