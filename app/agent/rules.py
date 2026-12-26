"""The rule-based planner. It needs no LLM.

It is the safety net: if there is no API key, or every model is rate limited, Genie still
takes orders through the same MCP tools and the same guardrails. It understands common
English and Hinglish phrasing, and asks when it does not.
"""

import difflib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache

from app.agent import nlu
from app.agent.toolbox import Toolbox, ToolFailure
from app.config import ROOT
from app.services import words

NUMBERS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "ek": 1,
    "teen": 3,
    "char": 4,
    "chaar": 4,
    "paanch": 5,
    "das": 10,
    "dozen": 12,
}
CUISINES = {
    "Chinese": r"chinese|indo.?chinese",
    "South Indian": r"south indian",
    "North Indian": r"north indian|punjabi",
    "Seafood": r"seafood|coastal",
    "Street Food": r"street food|chaat|snacks?",
    "Healthy": r"health(y|ier)",
    "Desserts": r"desserts?|sweets?|meetha|mithai",
}
ASK = "Happy to help! What are you in the mood for: a spicy biryani, something light like idli, or a dessert? A budget helps too."


@lru_cache
def dish_words() -> frozenset[str]:
    names = {d["name"] for d in json.loads((ROOT / "data" / "dishes.json").read_text())}
    sizes = {"veg", "combo", "large", "regular", "special"}
    return frozenset(w for name in names for w in words(name)) - sizes


@dataclass
class Request:
    query: str = ""
    cuisine: str | None = None
    max_total: int | None = None
    max_eta: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    quantity: int = 1
    diet: str | None = None
    cheap: bool = False
    filters_given: bool = False  # is there anything to search on?
    notes: list[str] = field(default_factory=list)


def parse(message: str) -> Request:
    stated_allergens, stated_diet = nlu.extract_limits(message)
    text = nlu.without_limits(message).lower().replace("₹", " ").replace("rs.", " ").replace(",", "")
    r = Request(diet=stated_diet)

    if m := re.search(r"(\d+)\s*(?:-?\s*)(?:min|mins|minute|minutes)\b", text):
        r.max_eta = int(m.group(1))
        text = text.replace(m.group(0), " ")
    price = re.search(r"(?:under|below|within|less than|up ?to|max(?:imum)?|budget(?: of)?)\s*(?:rs|inr|rupees)?\s*(\d{2,5})", text) or re.search(
        r"(\d{2,5})\s*(?:rs|rupees|rupaye)?\s*(?:ke andar|ke under|se kam|tak|max)", text
    )
    if price:
        r.max_total = int(price.group(1))
        text = text.replace(price.group(0), " ")

    if re.search(r"(less|not (too|very)|kam|mild|no)\s*(spicy|teekha|spice)|\bmild\b|\blight\b|\bhalka\b", text):
        r.max_spice = 2
    elif re.search(r"\b(spicy|teekha|tikha|hot)\b", text):
        r.min_spice = 3
    r.cheap = bool(re.search(r"\b(cheap|cheapest|sasta|saste)\b", text))

    if re.search(r"\bjain\b", text):
        r.diet = "jain"
    elif re.search(r"(?<!non[ -])\b(veg|vegetarian|shakahari|eggless)\b", text) and r.diet is None:
        r.diet = "veg"

    for cuisine, pattern in CUISINES.items():
        if re.search(rf"\b({pattern})\b", text):
            r.cuisine = cuisine
            text = re.sub(rf"\b({pattern})\b", " ", text)
            break

    r.quantity = find_quantity(text) or 1
    r.query = " ".join(w for w in words(text) if w in dish_words())
    r.filters_given = bool(
        r.query or r.cuisine or r.max_total or r.max_eta or r.min_spice or r.cheap or r.max_spice is not None or r.diet or stated_allergens
    )
    return r


def find_quantity(text: str) -> int | None:
    if m := re.search(r"\b(\d{1,2})\b", text):
        return int(m.group(1))
    if m := re.search(r"\b(" + "|".join(NUMBERS) + r")\b", text.lower()):
        # "the first one" and "that one" are not quantities
        if not re.search(r"\b(that|this|first|second|third|the)\s+one\b", text.lower()):
            return NUMBERS[m.group(1)]
    # "do" is Hindi for two, but only just before food: "do masala dosa"
    if (m := re.search(r"\bdo\s+(?:plate\s+)?(\w+)", text.lower())) and words(m.group(1)) and words(m.group(1))[0] in dish_words():
        return 2
    return None


def rupees(n: int) -> str:
    return f"₹{n:,}"


class RulesPlanner:
    model = "rules"
    tokens_in = tokens_out = 0
    cost_usd = 0.0

    async def run(self, box: Toolbox, state: dict, profile: dict, usual: dict | None, message: str) -> str:
        text = message.lower().strip()
        try:
            return await self._route(box, state, profile, usual, message, text)
        except ToolFailure as err:
            reason = str(err).split(":", 1)[-1].strip()
            return f"I can't do that: {reason}"

    async def _route(self, box, state, profile, usual, message, text) -> str:
        if re.search(r"\b(cancel)\b.*\border\b", text):
            order = await box.call("track_order")
            await box.call("cancel_order", order_id=order["order_id"])
            return f"Done. Order {order['order_id']} is cancelled."
        if re.search(r"\b(track|status|where('s| is)|kahan|kaha)\b", text) and re.search(r"\b(order|food|khana|it)\b", text):
            o = await box.call("track_order")
            return f"Order {o['order_id']} from {o['restaurant_name']} is **{o['status'].replace('_', ' ').lower()}**."
        if re.search(r"\b(empty|clear)\b.*\bcart\b", text):
            for item in (await box.call("view_cart"))["items"]:
                await box.call("add_to_cart", dish_id=item["dish_id"], quantity=0, mode="set")
            return "Your cart is empty now. What would you like instead?"
        if re.search(r"\b(my|the) usual\b|\bsame as (last|usual)\b", text):
            return await self._usual(box, state, usual)
        if re.search(r"\b(swap|replace|change)\b", text):
            return await self._swap(box, state, text)
        if re.search(r"\b(remove|delete|hata)\b", text):
            return await self._remove(box, state, text)
        if m := re.search(r"\b(?:make (?:it|that|them)|change to|sirf)\s+(\w+)|\b(\w+)\s+kar\s+do\b", text):
            word = m.group(1) or m.group(2)
            quantity = int(word) if word.isdigit() else NUMBERS.get(word, 2 if word == "do" else None)
            if quantity:
                return await self._make_it(box, state, quantity)
        if re.search(r"\b(show|view|what('s| is) in)\b.*\bcart\b|^cart$", text):
            return await self._show_cart(box)
        if re.search(r"\b(checkout|check out|place (the |my )?order|order it|preview)\b", text):
            await box.call("preview_order")
            return "Here is your order."
        if state.get("options") and (choice := pick_option(state["options"], text)):
            return await self._add(
                box, state, choice["dish_id"], state.get("options_quantity", 1), f"Good choice: {choice['name']} from {choice['restaurant_name']}."
            )
        if re.fullmatch(r"\W*(hi|hello|hey|namaste|help|thanks|thank you|yo)\W*(genie)?\W*", text):
            return 'Hi! Tell me what you\'d like, for example "something spicy under ₹300, no peanuts".'
        return await self._order(box, state, profile, message)

    # --- New order ----------------------------------------------------------
    async def _order(self, box, state, profile, message) -> str:
        r = parse(message)
        restaurant, near = None, []
        if re.search(r"\bfrom\b|\bse\b", message.lower()):
            restaurant, near = await self._find_restaurant(box, message)
            if near:
                names = ", ".join(near)
                return f"I couldn't find that restaurant in {profile['city']}. The closest names are {names}. Which one should I use?"
        if not (r.filters_given or restaurant):
            state["options"] = []
            return ASK
        if restaurant:  # read the rest without the name, or "Dosa House 41" means 41 dosas
            r = parse(re.sub(re.escape(restaurant["name"]), " ", message, flags=re.IGNORECASE))
            return await self._from_restaurant(box, state, r, restaurant)
        if re.search(r"\b(add|also|aur)\b", message.lower()):
            cart = await box.call("view_cart")
            if cart["items"]:
                return await self._add_from_same_place(box, state, cart, r)

        filters = {
            "cuisine": r.cuisine,
            "max_eta_minutes": r.max_eta,
            "min_spice": r.min_spice,
            "max_spice": r.max_spice,
            "diet": r.diet,
            "max_price": max(1, r.max_total // r.quantity) if r.max_total else None,
            "sort_by": "price" if r.cheap else "rating",
            "limit": 8,
        }
        filters = {k: v for k, v in filters.items() if v is not None}
        found = await box.call("search_restaurants", query=r.query or None, **filters)
        if found["total_matching_dishes"]:
            place = best_place(found, wants_dessert=r.cuisine == "Desserts" or bool(r.query))
            dish = place["matching_dishes"][0]
            why = f"I picked **{dish['name']}** ({dish['rating']}★) from {place['name']}, about {dish['eta_minutes']} minutes away."
            return await self._add(box, state, dish["dish_id"], r.quantity, why, new_order=True)

        # Nothing safe matched. Explain, then offer the closest things that are safe.
        asked = r.query or (r.cuisine or "that")
        if found["blocked_dishes"]:
            why = f"I can't offer {asked}: {'; '.join(found['blocked_because'][:2])}.".replace("the user is", "you are")
        else:
            why = f"I couldn't find {asked} in {profile['city']} that fits what you asked for."
        base = {k: v for k, v in filters.items() if k in ("max_price", "diet", "max_eta_minutes", "sort_by", "limit")}
        places = []
        if len(r.query.split()) > 1:  # "egg fried rice" is blocked, but another fried rice may be fine
            for word in r.query.split()[:3]:
                places += (await box.call("search_restaurants", query=word, **base))["restaurants"]
        if len(places) < 3:
            places += (await box.call("search_restaurants", **base))["restaurants"]
        if not places:
            places = (await box.call("search_restaurants", sort_by="eta", limit=8, **({"diet": r.diet} if r.diet else {})))["restaurants"]
            why += " These are the quickest dishes that suit you, though they may miss one of your limits."
        state["options_quantity"] = r.quantity
        return why + " " + self._offer(state, places)

    def _offer(self, state, places) -> str:
        options, names = [], set()
        for place in places:
            if place["cuisine"] == "Desserts" and len(places) > 3:
                continue
            for dish in place["matching_dishes"]:
                base = re.sub(r" \(\w+\)$", "", dish["name"])
                if base not in names:
                    names.add(base)
                    options.append({"dish_id": dish["dish_id"], "name": dish["name"], "price": dish["price"], "restaurant_name": place["name"]})
                    break
            if len(options) == 3:
                break
        state["options"] = options
        if not options:
            return "I have no safe alternative to suggest right now. Shall we try a different kind of food?"
        lines = [f"{n}. {o['name']}, {rupees(o['price'])}, from {o['restaurant_name']}" for n, o in enumerate(options, 1)]
        return "Would one of these work instead?\n" + "\n".join(lines)

    async def _add(self, box, state, dish_id, quantity, why, new_order=False) -> str:
        note = ""
        try:
            await box.call("add_to_cart", dish_id=dish_id, quantity=quantity, mode="set")
        except ToolFailure as err:
            if err.code != "DIFFERENT_RESTAURANT":
                raise
            await box.call("add_to_cart", dish_id=dish_id, quantity=quantity, mode="set", replace_cart=True)
            note = " I started a new cart, because one order can have only one restaurant."
        state["last_dish"], state["options"] = dish_id, []
        await box.call("preview_order")
        return why + note

    # --- Restaurants ----------------------------------------------------------
    async def _find_restaurant(self, box, message) -> tuple[dict | None, list[str]]:
        """Exact name in the message, or the closest names if it looks like one we do not have."""
        everything = await box.call("search_restaurants", include_closed=True, limit=20, max_price=100000)
        by_name = {p["name"].lower(): p for p in everything["restaurants"]}
        for name, place in by_name.items():
            if name in message.lower():
                return place, []
        m = re.search(r"\bfrom\s+([A-Za-z][\w' ]*?\d*)(?:[,.!?]|\bfor\b|\bunder\b|$)", message, re.IGNORECASE)
        if not m or m.group(1).lower().strip() in ("anywhere", "any restaurant", "somewhere"):
            return None, []
        close = difflib.get_close_matches(m.group(1).lower().strip(), by_name, n=3, cutoff=0.3) or list(by_name)[:3]
        return None, [by_name[c]["name"] for c in close]

    async def _from_restaurant(self, box, state, r: Request, place) -> str:
        if not place["is_open"]:
            return f"{place['name']} is closed right now, so it can't take orders. Shall I look somewhere else?"
        menu = await box.call("get_menu", restaurant_id=place["restaurant_id"], **({"diet": r.diet} if r.diet else {}))
        dish = best_dish(menu["dishes"], r)
        if dish is None:
            return f"{place['name']} has nothing that matches and is safe for you. Shall I look somewhere else?"
        return await self._add(
            box,
            state,
            dish["dish_id"],
            r.quantity,
            f"From {place['name']}, I picked their best-rated match for you: **{dish['name']}** ({dish['rating']}★).",
        )

    async def _add_from_same_place(self, box, state, cart, r: Request) -> str:
        menu = await box.call("get_menu", restaurant_id=cart["restaurant_id"], **({"diet": r.diet} if r.diet else {}))
        dish = best_dish(menu["dishes"], r)
        if dish is None:
            return (
                f"{cart['restaurant_name']} has no {r.query or 'match'} that is safe for you. Your cart is unchanged. Want something else from there?"
            )
        return await self._add(box, state, dish["dish_id"], r.quantity, f"Added **{dish['name']}** from the same restaurant.")

    # --- Edits ----------------------------------------------------------------
    async def _make_it(self, box, state, quantity: int) -> str:
        items = (await box.call("view_cart"))["items"]
        if not items:
            return f"Your cart is empty, so I'm not sure what to make {quantity} of. Which dish would you like?"
        item = next((i for i in items if i["dish_id"] == state.get("last_dish")), items[0] if len(items) == 1 else None)
        if item is None:
            return f"Which dish should I make {quantity} of: {' or '.join(i['name'] for i in items)}?"
        return await self._add(box, state, item["dish_id"], quantity, f"Now {quantity} × **{item['name']}**.")

    async def _remove(self, box, state, text) -> str:
        cart = await box.call("view_cart")
        item = match_item(cart["items"], text)
        if item is None:
            return "Which dish should I remove?" if cart["items"] else "Your cart is already empty. What would you like?"
        left = await box.call("add_to_cart", dish_id=item["dish_id"], quantity=0, mode="set")
        if not left["items"]:
            return f"Removed {item['name']}. Your cart is empty now. What would you like instead?"
        await box.call("preview_order")
        return f"Removed {item['name']}."

    async def _swap(self, box, state, text) -> str:
        cart = await box.call("view_cart")
        if not cart["items"]:
            return "Your cart is empty, so there is nothing to swap yet. What would you like to eat?"
        old_text, _, new_text = re.split(r"\b(for|with|to)\b", text, maxsplit=1) if re.search(r"\b(for|with|to)\b", text) else (text, "", "")
        old = match_item(cart["items"], old_text)
        if old is None:
            return f"Which dish should I swap: {' or '.join(i['name'] for i in cart['items'])}?"
        wanted = parse(new_text)
        menu = await box.call("get_menu", restaurant_id=cart["restaurant_id"], **({"diet": wanted.diet} if wanted.diet else {}))
        choices = [d for d in menu["dishes"] if d["allowed"] and d["dish_id"] != old["dish_id"]]
        if re.search(r"less spicy|milder|kam teekha|not (so|too) spicy", new_text):
            choices = [d for d in choices if d["spice_level"] < old["spice_level"]]
        elif wanted.min_spice:
            choices = [d for d in choices if d["spice_level"] > old["spice_level"]]
        if "cheaper" in new_text or "sasta" in new_text:
            choices = [d for d in choices if d["price"] < old["unit_price"]]
        if wanted.query:
            choices = [d for d in choices if set(wanted.query.split()) <= set(words(d["name"]))]
        if not choices:
            return f"{cart['restaurant_name']} has nothing like that which is safe for you. I kept the {old['name']}. Shall I look at another restaurant?"
        shared = set(words(old["name"])) & dish_words()
        new = max(choices, key=lambda d: (len(shared & set(words(d["name"]))), d["rating"], -d["price"]))
        await box.call("add_to_cart", dish_id=old["dish_id"], quantity=0, mode="set")
        return await self._add(
            box, state, new["dish_id"], old["quantity"], f"Swapped {old['name']} for **{new['name']}** (spice {new['spice_level']} of 5)."
        )

    # --- Others -----------------------------------------------------------------
    async def _usual(self, box, state, usual) -> str:
        if usual is None:
            return "You haven't ordered with me yet, so I don't know your usual. What do you feel like today?"
        times = "once" if usual["times_ordered"] == 1 else f"{usual['times_ordered']} times"
        return await self._add(
            box,
            state,
            usual["dish_id"],
            usual["quantity"],
            f"Your usual from {usual['restaurant_name']}: **{usual['name']}**. You've ordered it {times}.",
        )

    async def _show_cart(self, box) -> str:
        cart = await box.call("view_cart")
        if not cart["items"]:
            return "Your cart is empty. What would you like?"
        lines = "\n".join(f"- {i['quantity']} × {i['name']}, {rupees(i['line_total'])}" for i in cart["items"])
        return f'From {cart["restaurant_name"]}:\n{lines}\nTotal {rupees(cart["total"])}. Say "checkout" when you\'re ready.'


# --- Choosing -------------------------------------------------------------------
def best_place(found: dict, wants_dessert: bool) -> dict:
    """Search results are already ranked. Skip dessert shops when the user wants a meal."""
    if not wants_dessert:
        for place in found["restaurants"]:
            if place["cuisine"] != "Desserts":
                return place
    return found["restaurants"][0]


def best_dish(dishes: list[dict], r: Request) -> dict | None:
    cap = r.max_total // r.quantity if r.max_total else None
    fits = [
        d
        for d in dishes
        if d["allowed"]
        and (cap is None or d["price"] <= cap)
        and (r.min_spice is None or d["spice_level"] >= r.min_spice)
        and (r.max_spice is None or d["spice_level"] <= r.max_spice)
        and (r.max_eta is None or d["eta_minutes"] <= r.max_eta)
        and set(r.query.split()) <= set(words(d["name"]))
    ]
    return max(fits, key=lambda d: (d["rating"], -d["price"]), default=None)


def match_item(items: list[dict], text: str) -> dict | None:
    """The cart line the user is talking about; None if it is unclear."""
    if len(items) == 1:
        return items[0]
    said = set(words(text)) & dish_words()
    hits = [i for i in items if said & set(words(i["name"]))]
    return hits[0] if len(hits) == 1 else None


def pick_option(options: list[dict], text: str) -> dict | None:
    """Understand "2", "the second one" or "the dosa" after we listed options."""
    for n, names in enumerate((("1", "first", "pehla"), ("2", "second", "dusra"), ("3", "third", "teesra"))):
        if n < len(options) and re.search(rf"^\W*({'|'.join(names)})\b|\b({'|'.join(names[1:])})\b", text):
            return options[n]
    said = set(words(text)) & dish_words()
    hits = [o for o in options if said and said <= set(words(o["name"]))]
    return hits[0] if len(hits) == 1 else None
