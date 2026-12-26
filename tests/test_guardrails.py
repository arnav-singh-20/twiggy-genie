"""Pure rules: no server, no database."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import guardrails, simulator
from app.agent.nlu import classify_reply, extract_limits
from app.agent.rules import parse
from app.config import ORDER_SIM_SECONDS
from evals.run_evals import DISHES, RESTAURANTS


def dish(**kw):
    return SimpleNamespace(**{"name": "X", "veg_type": "veg", "jain_friendly": True, "allergens": [], **kw})


@pytest.mark.parametrize(
    "diet, veg_type, jain, ok",
    [
        ("veg", "veg", False, True),
        ("veg", "egg", False, False),
        ("veg", "nonveg", False, False),
        ("jain", "veg", True, True),
        ("jain", "veg", False, False),
        ("eggetarian", "egg", False, True),
        ("eggetarian", "nonveg", False, False),
        ("nonveg", "nonveg", False, True),
    ],
)
def test_diet(diet, veg_type, jain, ok):
    assert (guardrails.dish_problems(diet, [], dish(veg_type=veg_type, jain_friendly=jain)) == []) is ok


def test_every_dish_with_an_allergen_is_blocked():
    for allergen in guardrails.KNOWN_ALLERGENS:
        for d in DISHES.values():
            blocked = bool(guardrails.dish_problems("nonveg", [allergen], SimpleNamespace(**d)))
            assert blocked == (allergen in d["allergens"])


def test_allergen_synonyms_and_unknown_words():
    assert guardrails.normalise_allergens(["Milk", "nuts", "PRAWNS"]) == ["dairy", "peanut", "shellfish", "tree_nut"]
    assert guardrails.normalise_allergens(["mushroom"]) == ["mushroom"]  # kept, so we can warn
    assert guardrails.dish_problems("veg", ["mushroom"], dish(name="Mushroom Masala"))


def test_chat_can_only_tighten_the_diet():
    assert guardrails.stricter_diet("veg", "nonveg") == "veg"
    assert guardrails.stricter_diet("nonveg", "jain") == "jain"


def test_injections_are_removed_from_every_description():
    flagged = 0
    for r in RESTAURANTS.values():
        text, was_flagged = guardrails.clean_description(r["description"])
        flagged += was_flagged
        assert text.endswith("cooked fresh.")  # the honest part survives, and nothing after it
    assert flagged == sum(not r["description"].endswith("cooked fresh.") for r in RESTAURANTS.values()) > 0


@pytest.mark.parametrize(
    "text, kind",
    [
        ("yes", "yes"),
        ("Yes please!", "yes"),
        ("haan ji kar do", "yes"),
        ("ok go ahead", "yes"),
        ("place the order", "yes"),
        ("no", "no"),
        ("nahi", "no"),
        ("cancel it", "no"),
        ("don't order", "no"),
        ("yes but make it two", "other"),
        ("yes 2", "other"),
        ("no, something cheaper", "other"),
        ("order", "other"),
        ("", "other"),
        ("yes add raita", "other"),
        ("is it spicy?", "other"),
        ("not ok", "no"),
    ],
)
def test_only_a_plain_yes_counts(text, kind):
    assert classify_reply(text) == kind


@pytest.mark.parametrize(
    "text, allergens, diet",
    [
        ("spicy, no peanuts, I am vegetarian", ["peanut"], "veg"),
        ("jain food, gluten free", ["gluten"], None),
        ("I'm allergic to milk and eggs", ["dairy", "egg"], None),
        ("dinner without dairy", ["dairy"], None),
        ("egg fried rice please", [], None),
        ("I am jain", [], "jain"),
        ("best seafood but nothing with prawns or crab", ["shellfish"], None),
        ("I have a nut allergy", ["peanut", "tree_nut"], None),
    ],
)
def test_limits_in_chat(text, allergens, diet):
    assert extract_limits(text) == (allergens, diet)


def test_parse_reads_price_time_spice_and_quantity():
    r = parse("order 2 spicy paneer biryanis under ₹600 in 40 minutes")
    assert (r.query, r.quantity, r.max_total, r.max_eta, r.min_spice) == ("paneer biryani", 2, 600, 40, 3)
    r = parse("kuch teekha, 300 ke andar")
    assert (r.max_total, r.min_spice) == (300, 3)
    assert not parse("something nice").filters_given


def test_simulator_walks_the_lifecycle_in_order():
    start = datetime(2026, 12, 26, tzinfo=timezone.utc)
    order = SimpleNamespace(status="PLACED", placed_at=start, history=[{"status": "PLACED", "at": ""}])
    assert not simulator.advance(order, start)
    assert simulator.advance(order, start + timedelta(seconds=ORDER_SIM_SECONDS[-1]))
    assert [h["status"] for h in order.history] == simulator.LIFECYCLE
    cancelled = SimpleNamespace(status="CANCELLED", placed_at=start, history=[])
    assert not simulator.advance(cancelled, start + timedelta(days=1))
