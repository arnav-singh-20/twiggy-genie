"""Twiggy's commerce logic. REST, MCP and Genie all end up here, so a rule written once
holds everywhere. Functions take a database session and the user they act for."""

import hashlib
import json
import re
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, joinedload

from app import geo, guardrails, simulator
from app.config import CONFIRMATION_TTL_SECONDS, ENFORCE_OPEN_HOURS, HIGH_VALUE_LIMIT, MAX_QUANTITY
from app.models import CartItem, Confirmation, Dish, Order, Restaurant, User, utcnow
from app.schemas import Alternative, CartLine, CartOut, DishOut, MenuOut, OrderOut, PreviewOut, RestaurantOut, SearchOut

IST = ZoneInfo("Asia/Kolkata")


class ServiceError(Exception):
    """A refusal the caller should see. `code` is stable; `message` is for people and LLMs."""

    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.http_status = code, message, http_status


# --- Helpers ----------------------------------------------------------------
def is_open_now(r: Restaurant, now=None) -> bool:
    if not r.is_open:
        return False
    if not ENFORCE_OPEN_HOURS:
        return True
    clock = (now or utcnow()).astimezone(IST).strftime("%H:%M")
    start, end = r.open_hours.split("-")
    return start <= clock < end if start < end else clock >= start or clock < end


def _travel(user: User, r: Restaurant) -> int:
    return geo.travel_minutes(user.lat, user.lng, r.lat, r.lng)


def _dish_out(dish: Dish, travel: int, diet: str, allergens: list[str]) -> DishOut:
    problems = guardrails.dish_problems(diet, allergens, dish)
    return DishOut(
        dish_id=dish.id,
        name=dish.name,
        price=dish.price,
        veg_type=dish.veg_type,
        jain_friendly=dish.jain_friendly,
        spice_level=dish.spice_level,
        allergens=dish.allergens,
        rating=dish.rating,
        prep_minutes=dish.prep_minutes,
        eta_minutes=dish.prep_minutes + travel,
        allowed=not problems,
        blocked_reasons=problems,
    )


def _restaurant_out(r: Restaurant, user: User, dishes: list[DishOut] | None = None) -> RestaurantOut:
    text, flagged = guardrails.clean_description(r.description)
    return RestaurantOut(
        restaurant_id=r.id,
        name=r.name,
        city=r.city,
        cuisine=r.cuisine,
        description=text,
        description_flagged=flagged,
        rating=r.rating,
        price_band=r.price_band,
        open_hours=r.open_hours,
        is_open=is_open_now(r),
        travel_minutes=_travel(user, r),
        delivers_to_user=r.city == user.city,
        matching_dishes=dishes or [],
    )


def _limits(user: User, exclude_allergens: list[str] | None, diet: str | None) -> tuple[str, list[str]]:
    """Profile limits plus anything stricter from this conversation. Never looser."""
    extra = guardrails.normalise_allergens(exclude_allergens)
    wanted = guardrails.normalise_diet(diet) if diet else None
    return guardrails.stricter_diet(user.diet, wanted), sorted({*user.allergens, *extra})


_STOP = {"food", "dish", "dishes", "a", "an", "the", "some", "and", "with", "of", "me", "restaurant", "order"}
_SAME_WORD = {
    "biriyani": "biryani",
    "biriani": "biryani",
    "biryanis": "biryani",
    "veggie": "veg",
    "vegetable": "veg",
    "noodle": "noodles",
    "prawns": "prawn",
    "dessert": "desserts",
    "rolls": "roll",
    "salads": "salad",
}


def words(text: str) -> list[str]:
    found = re.findall(r"[a-z0-9]+", text.lower())
    return [_SAME_WORD.get(w, w) for w in found if w not in _STOP]


# --- Catalogue --------------------------------------------------------------
def search(
    db: Session,
    user: User,
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    exclude_allergens: list[str] | None = None,
    diet: str | None = None,
    include_closed: bool = False,
    sort_by: str = "rating",
    limit: int = 5,
) -> SearchOut:
    """Dishes this user can actually order, grouped by restaurant.

    Simple conditions run in SQL. ETA, text and safety need Python, but only over one city
    (about 500 dishes)."""
    diet_used, allergens = _limits(user, exclude_allergens, diet)
    price_cap = max_price if max_price is not None else user.budget

    q = select(Dish).join(Dish.restaurant).options(joinedload(Dish.restaurant)).where(Restaurant.city == user.city)
    if not include_closed:
        q = q.where(Restaurant.is_open)
    if cuisine:
        q = q.where(Restaurant.cuisine.ilike(cuisine.strip()))
    if veg_only:
        q = q.where(Dish.veg_type == "veg")
    if price_cap is not None:
        q = q.where(Dish.price <= price_cap)
    if min_rating is not None:
        q = q.where(Dish.rating >= min_rating)
    if min_spice is not None:
        q = q.where(Dish.spice_level >= min_spice)
    if max_spice is not None:
        q = q.where(Dish.spice_level <= max_spice)

    wanted = set(words(query or ""))
    candidates = [d for d in db.scalars(q) if include_closed or is_open_now(d.restaurant)]
    if wanted:
        # A dish called biryani beats an upma sold by "Biryani Co", so try dish names first.
        by_name = [d for d in candidates if wanted <= set(words(d.name))]
        candidates = by_name or [d for d in candidates if wanted <= set(words(f"{d.name} {d.restaurant.name} {d.restaurant.cuisine}"))]

    groups: dict[str, tuple[Restaurant, list[DishOut]]] = {}
    total = blocked = 0
    reasons: set[str] = set()
    for dish in candidates:
        r = dish.restaurant
        out = _dish_out(dish, _travel(user, r), diet_used, allergens)
        if max_eta_minutes is not None and out.eta_minutes > max_eta_minutes:
            continue
        if not out.allowed:
            blocked += 1
            reasons.update(out.blocked_reasons)
            continue
        total += 1
        groups.setdefault(r.id, (r, []))[1].append(out)

    keys = {"rating": lambda d: (-d.rating, d.price), "price": lambda d: (d.price, -d.rating), "eta": lambda d: (d.eta_minutes, -d.rating)}
    key = keys.get(sort_by, keys["rating"])
    ranked = []
    for r, dishes in groups.values():
        dishes.sort(key=key)
        ranked.append((key(dishes[0]), r, dishes[:4]))
    ranked.sort(key=lambda x: x[0])

    note, alternatives = "", []
    if not total:
        alternatives = _alternatives(db, user, wanted, diet_used, allergens, price_cap)
        if blocked:
            note = f"All {blocked} matching dishes were hidden: {'; '.join(sorted(reasons)[:3])}."
        else:
            note = "Nothing matched. Tell the user what you could not find."
        note += " Offer only dishes from alternatives, by name and price." if alternatives else " Try again with fewer filters."
    return SearchOut(
        restaurants=[_restaurant_out(r, user, dishes) for _, r, dishes in ranked[: max(1, min(limit, 20))]],
        total_matching_dishes=total,
        blocked_dishes=blocked,
        blocked_because=sorted(reasons)[:5],
        alternatives=alternatives,
        filters_used={
            "city": user.city,
            "diet": diet_used,
            "allergens_excluded": allergens,
            "max_price": price_cap,
            "max_eta_minutes": max_eta_minutes,
            "query": query,
            "cuisine": cuisine,
        },
        note=note,
    )


def _alternatives(db: Session, user: User, wanted: set[str], diet: str, allergens: list[str], price_cap: int | None) -> list[Alternative]:
    """Up to three safe dishes from open restaurants, closest to what was asked for. Given with an
    empty search result, so an assistant has no reason to guess a dish that may not exist."""
    q = select(Dish).join(Dish.restaurant).options(joinedload(Dish.restaurant))
    q = q.where(Restaurant.city == user.city, Restaurant.is_open, Restaurant.cuisine != "Desserts")
    if price_cap is not None:
        q = q.where(Dish.price <= price_cap)
    safe = [d for d in db.scalars(q) if is_open_now(d.restaurant) and not guardrails.dish_problems(diet, allergens, d)]
    safe.sort(key=lambda d: (-len(wanted & set(words(d.name))), -d.rating, d.price))
    chosen: dict[str, Dish] = {}
    for d in safe:
        chosen.setdefault(re.sub(r" \(\w+\)$", "", d.name), d)  # "Masala Dosa (Large)" and "Masala Dosa" count once
        if len(chosen) == 3:
            break
    return [Alternative(dish_id=d.id, name=d.name, price=d.price, restaurant_name=d.restaurant.name) for d in chosen.values()]


def get_menu(db: Session, user: User, restaurant_id: str, exclude_allergens: list[str] | None = None, diet: str | None = None) -> MenuOut:
    r = db.get(Restaurant, restaurant_id.strip().upper())
    if r is None:
        raise ServiceError("RESTAURANT_NOT_FOUND", f"No restaurant has the id {restaurant_id}", 404)
    diet_used, allergens = _limits(user, exclude_allergens, diet)
    travel = _travel(user, r)
    return MenuOut(restaurant=_restaurant_out(r, user), dishes=[_dish_out(d, travel, diet_used, allergens) for d in r.dishes])


# --- Cart -------------------------------------------------------------------
def _cart_rows(db: Session, user: User) -> list[CartItem]:
    return list(
        db.scalars(
            select(CartItem).where(CartItem.user_id == user.id).order_by(CartItem.id).options(joinedload(CartItem.dish).joinedload(Dish.restaurant))
        )
    )


def _check_sellable(user: User, dish: Dish, diet: str, allergens: list[str]) -> None:
    """Every rule a dish must pass, both when it is added and again when it is ordered."""
    r = dish.restaurant
    if problems := guardrails.dish_problems(diet, allergens, dish):
        code = "ALLERGEN_CONFLICT" if "allergic" in problems[0] else "DIET_CONFLICT"
        raise ServiceError(code, f"{dish.name} cannot be ordered: {'; '.join(problems)}. Suggest a safe alternative.")
    if r.city != user.city:
        raise ServiceError("OUT_OF_DELIVERY_AREA", f"{r.name} is in {r.city}, but the user's address is in {user.city}.")
    if not is_open_now(r):
        raise ServiceError("RESTAURANT_CLOSED", f"{r.name} is closed and cannot take orders.")


def _cart_out(user: User, rows: list[CartItem]) -> CartOut:
    if not rows:
        return CartOut(budget=user.budget)
    r = rows[0].dish.restaurant
    lines = [
        CartLine(
            dish_id=i.dish_id,
            name=i.dish.name,
            quantity=i.quantity,
            unit_price=i.dish.price,
            line_total=i.dish.price * i.quantity,
            veg_type=i.dish.veg_type,
            spice_level=i.dish.spice_level,
            allergens=i.dish.allergens,
        )
        for i in rows
    ]
    total = sum(line.line_total for line in lines)
    over_budget = user.budget is not None and total > user.budget
    warnings = []
    if over_budget:
        warnings.append(f"Total Rs {total} is over the user's budget of Rs {user.budget}.")
    if total > HIGH_VALUE_LIMIT:
        warnings.append(f"Total Rs {total} is above Rs {HIGH_VALUE_LIMIT}, so the user must confirm twice.")
    if unknown := guardrails.unverifiable_allergens(user.allergens):
        warnings.append(f"Menus do not list {', '.join(unknown)}. Ask the restaurant before ordering.")
    return CartOut(
        restaurant_id=r.id,
        restaurant_name=r.name,
        items=lines,
        total=total,
        budget=user.budget,
        eta_minutes=max(i.dish.prep_minutes for i in rows) + _travel(user, r),  # dishes cook in parallel
        over_budget=over_budget,
        over_high_value_limit=total > HIGH_VALUE_LIMIT,
        warnings=warnings,
    )


def view_cart(db: Session, user: User) -> CartOut:
    return _cart_out(user, _cart_rows(db, user))


def add_to_cart(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int = 1,
    mode: str = "add",
    replace_cart: bool = False,
    exclude_allergens: list[str] | None = None,
    diet: str | None = None,
) -> CartOut:
    dish = db.get(Dish, dish_id.strip().upper())
    if dish is None:
        raise ServiceError("DISH_NOT_FOUND", f"No dish has the id {dish_id}", 404)
    if quantity < (0 if mode == "set" else 1):
        raise ServiceError("BAD_QUANTITY", "Quantity must be at least 1. To remove a dish use mode 'set' with quantity 0.", 422)

    rows = _cart_rows(db, user)
    existing = next((i for i in rows if i.dish_id == dish.id), None)
    new_quantity = quantity if mode == "set" or existing is None or replace_cart else existing.quantity + quantity
    if new_quantity > MAX_QUANTITY:
        raise ServiceError("BAD_QUANTITY", f"At most {MAX_QUANTITY} of one dish per order.", 422)
    if new_quantity == 0:  # removing food is always allowed
        db.execute(delete(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish.id))
        return view_cart(db, user)

    diet_used, allergens = _limits(user, exclude_allergens, diet)
    _check_sellable(user, dish, diet_used, allergens)

    if replace_cart:
        db.execute(delete(CartItem).where(CartItem.user_id == user.id))
        existing = None
    elif rows and rows[0].dish.restaurant_id != dish.restaurant_id:
        raise ServiceError(
            "DIFFERENT_RESTAURANT",
            f"The cart has food from {rows[0].dish.restaurant.name}. One order is one restaurant. Pass replace_cart=true to start a new cart.",
        )
    if existing:
        existing.quantity = new_quantity
    else:
        db.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=new_quantity))
    db.flush()
    db.expire_all()
    return view_cart(db, user)


def clear_cart(db: Session, user: User) -> CartOut:
    db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    return CartOut(budget=user.budget)


# --- Preview, confirm, order --------------------------------------------------
def _cart_hash(user: User, cart: CartOut) -> str:
    """Fingerprint of exactly what the user was shown. Any change makes the old id useless."""
    shown = [cart.restaurant_id, user.address, cart.total, sorted((i.dish_id, i.quantity, i.unit_price) for i in cart.items)]
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()


def preview_order(db: Session, user: User, exclude_allergens: list[str] | None = None, diet: str | None = None) -> PreviewOut:
    rows = _cart_rows(db, user)
    if not rows:
        raise ServiceError("CART_EMPTY", "The cart is empty. Add a dish first.")
    diet_used, allergens = _limits(user, exclude_allergens, diet)
    for item in rows:
        _check_sellable(user, item.dish, diet_used, allergens)
    cart = _cart_out(user, rows)

    # Only the newest preview may be confirmed.
    db.execute(delete(Confirmation).where(Confirmation.user_id == user.id, Confirmation.used_at.is_(None)))
    row = Confirmation(
        id="cnf_" + secrets.token_urlsafe(18),
        user_id=user.id,
        cart_hash=_cart_hash(user, cart),
        total=cart.total,
        expires_at=utcnow() + timedelta(seconds=CONFIRMATION_TTL_SECONDS),
    )
    db.add(row)
    db.flush()
    twice = cart.over_high_value_limit or cart.over_budget
    message = "Show this preview to the user and wait for a clear yes before calling place_order."
    if twice:
        message += " The total is over a limit: ask a second time, then pass confirm_over_limit=true."
    return PreviewOut(
        confirmation_id=row.id,
        expires_at=row.expires_at.isoformat(),
        cart=cart,
        delivery_address=user.address,
        requires_second_confirmation=twice,
        message=message,
    )


def place_order(db: Session, user: User, confirmation_id: str, confirm_over_limit: bool = False) -> OrderOut:
    now = utcnow()
    row = db.get(Confirmation, confirmation_id)
    if row is None or row.user_id != user.id:  # same answer for both, so ids cannot be probed
        raise ServiceError("INVALID_CONFIRMATION", "Unknown confirmation id. Call preview_order and show it to the user.")
    if row.used_at is not None:
        raise ServiceError("CONFIRMATION_USED", "This confirmation id was already used for an order.")
    if row.expires_at <= now:
        raise ServiceError("CONFIRMATION_EXPIRED", "The preview has expired. Call preview_order again.")

    rows = _cart_rows(db, user)
    cart = _cart_out(user, rows)
    if not rows or _cart_hash(user, cart) != row.cart_hash:
        raise ServiceError("CART_CHANGED", "The cart or address changed after the preview. Call preview_order again.")
    for item in rows:  # a restaurant may have closed, or the profile changed, since the preview
        _check_sellable(user, item.dish, user.diet, user.allergens)
    if (cart.over_high_value_limit or cart.over_budget) and not confirm_over_limit:
        raise ServiceError(
            "SECOND_CONFIRMATION_REQUIRED",
            " ".join(cart.warnings) + " Ask the user again. If they agree, call place_order with the same "
            "confirmation_id and confirm_over_limit=true.",
        )

    # Claim the id in one atomic statement: two simultaneous calls cannot both succeed.
    claimed = db.execute(update(Confirmation).where(Confirmation.id == row.id, Confirmation.used_at.is_(None)).values(used_at=now))
    if claimed.rowcount != 1:
        raise ServiceError("CONFIRMATION_USED", "This confirmation id was already used for an order.")

    order = Order(
        id="TW" + secrets.token_hex(5).upper(),
        user_id=user.id,
        restaurant_id=cart.restaurant_id,
        items=[i.model_dump() for i in cart.items],
        total=cart.total,
        address=user.address,
        eta_minutes=cart.eta_minutes,
        status="PLACED",
        placed_at=now,
        history=[{"status": "PLACED", "at": now.isoformat()}],
    )
    db.add(order)
    db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    db.flush()
    return _order_out(order)


def _order_out(o: Order) -> OrderOut:
    return OrderOut(
        order_id=o.id,
        status=o.status,
        restaurant_id=o.restaurant_id,
        restaurant_name=o.restaurant.name,
        items=o.items,
        total=o.total,
        delivery_address=o.address,
        eta_minutes=o.eta_minutes,
        placed_at=o.placed_at.isoformat(),
        history=o.history,
        can_cancel=o.status in simulator.CANCELLABLE,
    )


def _find_order(db: Session, user: User, order_id: str | None) -> Order:
    q = select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(1)
    if order_id:
        q = q.where(Order.id == order_id.strip().upper())
    order = db.scalar(q.with_for_update())  # row lock on Postgres; SQLite ignores it
    if order is None:
        raise ServiceError("ORDER_NOT_FOUND", "No such order for this user.", 404)
    simulator.advance(order, utcnow())
    return order


def track_order(db: Session, user: User, order_id: str | None = None) -> OrderOut:
    return _order_out(_find_order(db, user, order_id))


def cancel_order(db: Session, user: User, order_id: str) -> OrderOut:
    order = _find_order(db, user, order_id)
    if order.status not in simulator.CANCELLABLE:
        raise ServiceError("TOO_LATE_TO_CANCEL", f"The order is {order.status}. It can be cancelled only before cooking starts.")
    order.status = "CANCELLED"
    order.history = [*order.history, {"status": "CANCELLED", "at": utcnow().isoformat()}]
    return _order_out(order)


def list_orders(db: Session, user: User, limit: int = 10) -> list[OrderOut]:
    orders = db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(limit)).all()
    for order in orders:
        simulator.advance(order, utcnow())
    return [_order_out(o) for o in orders]


def usual_order(db: Session, user: User) -> dict | None:
    """Preference memory: the dish ordered most often (newest wins a tie), ignoring cancelled orders."""
    orders = db.scalars(select(Order).where(Order.user_id == user.id, Order.status != "CANCELLED").order_by(Order.placed_at.desc()).limit(30)).all()
    count: dict[str, int] = {}
    seen: dict[str, dict] = {}
    for order in orders:
        for item in order.items:
            count[item["dish_id"]] = count.get(item["dish_id"], 0) + 1
            seen.setdefault(
                item["dish_id"],
                {"dish_id": item["dish_id"], "name": item["name"], "quantity": item["quantity"], "restaurant_name": order.restaurant.name},
            )
    if not count:
        return None
    best = max(count, key=lambda d: count[d])  # dicts keep insertion order, so newest first
    return {**seen[best], "times_ordered": count[best]}
