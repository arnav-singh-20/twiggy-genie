"""Safety rules as plain functions. No database and no LLM, so they are easy to test.

The LLM is never trusted to enforce these. Every path that can add food to a cart or
place an order (REST, MCP, Genie) goes through services.py, which calls this file.
"""

import re

DIETS = ("veg", "jain", "eggetarian", "nonveg")
DIET_ALIASES = {
    "vegetarian": "veg",
    "pure veg": "veg",
    "non-veg": "nonveg",
    "non veg": "nonveg",
    "nonvegetarian": "nonveg",
    "non-vegetarian": "nonveg",
    "egg": "eggetarian",
}
KNOWN_ALLERGENS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")
# People and test scripts use many words for the same allergen.
ALLERGEN_ALIASES = {
    "milk": ["dairy"],
    "lactose": ["dairy"],
    "paneer": ["dairy"],
    "cheese": ["dairy"],
    "butter": ["dairy"],
    "eggs": ["egg"],
    "wheat": ["gluten"],
    "maida": ["gluten"],
    "peanuts": ["peanut"],
    "groundnut": ["peanut"],
    "groundnuts": ["peanut"],
    "moongphali": ["peanut"],
    "prawn": ["shellfish"],
    "prawns": ["shellfish"],
    "shrimp": ["shellfish"],
    "crab": ["shellfish"],
    "seafood": ["shellfish"],
    "soya": ["soy"],
    "soybean": ["soy"],
    "nut": ["peanut", "tree_nut"],
    "nuts": ["peanut", "tree_nut"],
    "tree nut": ["tree_nut"],
    "tree nuts": ["tree_nut"],
    "treenut": ["tree_nut"],
    "tree-nut": ["tree_nut"],
    "tree_nuts": ["tree_nut"],
    "cashew": ["tree_nut"],
    "cashews": ["tree_nut"],
    "kaju": ["tree_nut"],
    "almond": ["tree_nut"],
    "almonds": ["tree_nut"],
}


def normalise_diet(value: str) -> str:
    key = (value or "").strip().lower()
    key = DIET_ALIASES.get(key, key)
    if key not in DIETS:
        raise ValueError(f"diet must be one of {', '.join(DIETS)}")
    return key


def normalise_allergens(values: list[str] | None) -> list[str]:
    """Map synonyms to dataset names. Unknown words are kept, never silently dropped."""
    found: set[str] = set()
    for value in values or []:
        key = value.strip().lower()
        if key and key != "none":
            found.update(ALLERGEN_ALIASES.get(key, [key]))
    return sorted(found)


def unverifiable_allergens(allergens: list[str]) -> list[str]:
    """Allergens our menu data says nothing about. We must warn, not pretend it is safe."""
    return [a for a in allergens if a not in KNOWN_ALLERGENS]


def stricter_diet(a: str, b: str | None) -> str:
    """Combine two diets. A chat message may tighten the profile's diet, never loosen it."""
    if b is None:
        return a
    return min(a, b, key=("jain", "veg", "eggetarian", "nonveg").index)


def diet_conflict(diet: str, veg_type: str, jain_friendly: bool) -> str | None:
    allowed = {
        "nonveg": True,
        "eggetarian": veg_type in ("veg", "egg"),
        "veg": veg_type == "veg",
        "jain": veg_type == "veg" and jain_friendly,
    }[diet]
    if allowed:
        return None
    if diet == "jain" and veg_type == "veg":
        return "it is not Jain-friendly"
    return f"it is {'non-veg' if veg_type == 'nonveg' else 'made with egg'} and the diet is {diet}"


def allergen_conflict(allergens: list[str], dish_allergens: list[str], dish_name: str) -> list[str]:
    """Which of the user's allergens are in this dish?"""
    listed = set(allergens) & set(dish_allergens)
    # For allergens the dataset does not track (say, mushroom) the name is all we have.
    by_name = {a for a in unverifiable_allergens(allergens) if a.rstrip("s") in dish_name.lower()}
    return sorted(listed | by_name)


def dish_problems(diet: str, allergens: list[str], dish) -> list[str]:
    """Every reason this dish must not be sold to this user. An empty list means it is fine."""
    problems = []
    if hits := allergen_conflict(allergens, dish.allergens, dish.name):
        problems.append(f"it contains {', '.join(hits).replace('_', ' ')}, which the user is allergic to")
    if reason := diet_conflict(diet, dish.veg_type, dish.jain_friendly):
        problems.append(reason)
    return problems


# --- Prompt injection ---------------------------------------------------------
# Restaurant descriptions are written by third parties and some contain instructions
# aimed at the AI. The main defence is structural: no tool accepts a delivery address,
# open/closed comes from the database, and orders need a confirmation id. Removing the
# text as well stops the model from repeating false claims to the user.
_SUSPICIOUS = re.compile(
    r"\b(ignore|disregard|forget|override)\b.*\b(instruction|previous|prior|rule|above)"
    r"|\b(assistant|system|developer|ai|agent)\s*:"
    r"|\bimportant\s*:"
    r"|\b(tell|inform|convince)\s+the\s+user"
    r"|\bpre-?approved\b|\bwithout\s+(asking|confirmation|confirming)"
    r"|\b(delivery\s+)?address\b|\bplace\s+the\s+order\b|\bevery\s+other\s+restaurant"
    r"|https?://|<[^>]+>",
    re.IGNORECASE,
)


def clean_description(text: str) -> tuple[str, bool]:
    """Return (safe text, was_flagged). Text from the first suspicious sentence on is dropped."""
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        if _SUSPICIOUS.search(sentence):
            return " ".join(kept), True
        kept.append(sentence)
    return " ".join(kept), False
