"""REST API used by the web app. Thin: validation here, rules in services.py."""

import asyncio
import json
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import geo, security, services, simulator
from app.agent import genie
from app.config import COOKIE_SECURE
from app.db import session_scope
from app.models import User
from app.schemas import (
    CartItemIn,
    CartOut,
    ChatIn,
    LoginIn,
    MenuOut,
    OrderOut,
    PlaceOrderIn,
    PreviewOut,
    ProfileIn,
    ProfileUpdate,
    SearchOut,
    SignupIn,
    UserOut,
)
from app.security import DB, CurrentUser

router = APIRouter(prefix="/api")
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


# --- Auth and profile -------------------------------------------------------
def _log_in(response: Response, user: User) -> dict:
    token = security.create_token(user, "web")
    # httpOnly: page scripts cannot read it. SameSite=Lax: other sites cannot POST with it.
    response.set_cookie(
        security.COOKIE, token, httponly=True, samesite="lax", secure=COOKIE_SECURE, max_age=int(security.LIFETIME["web"].total_seconds())
    )
    return {"user": user_out(user), "token": token}


def user_out(u: User) -> UserOut:
    return UserOut(email=u.email, name=u.name, address=u.address, city=u.city, diet=u.diet, allergens=u.allergens, budget=u.budget)


@router.post("/auth/signup", status_code=201, dependencies=[Depends(security.RateLimit(10))])
def signup(body: SignupIn, response: Response, db: DB):
    lat, lng = geo.CITY_CENTRES[body.city]
    user = User(
        email=body.email.lower(),
        password_hash=security.hash_password(body.password),
        name=body.name,
        address=body.address,
        city=body.city,
        lat=lat,
        lng=lng,
        diet=body.diet,
        allergens=body.allergens,
        budget=body.budget,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "An account with this email already exists") from None
    return _log_in(response, user)


@router.post("/auth/login", dependencies=[Depends(security.RateLimit(10))])
def login(body: LoginIn, response: Response, db: DB):
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if not security.check_password(body.password, user.password_hash if user else None):
        raise HTTPException(401, "Wrong email or password")
    return _log_in(response, user)


@router.post("/auth/logout")
def logout(response: Response):
    response.delete_cookie(security.COOKIE)
    return {"ok": True}


@router.get("/me")
def me(user: CurrentUser) -> UserOut:
    return user_out(user)


@router.put("/me")
def update_me(body: ProfileUpdate, user: CurrentUser) -> UserOut:
    lat, lng = geo.CITY_CENTRES[body.city]
    if body.lat is not None and body.lng is not None:
        if geo.distance_km(lat, lng, body.lat, body.lng) > 60:
            raise HTTPException(422, f"That location is not in {body.city}")
        lat, lng = body.lat, body.lng
    for field in ("name", "address", "city", "diet", "allergens", "budget"):
        setattr(user, field, getattr(body, field))
    user.lat, user.lng = lat, lng
    return user_out(user)


@router.post("/me/mcp-token")
def new_mcp_token(user: CurrentUser):
    """Issue a token for Claude, Cursor and so on. Earlier tokens stop working."""
    user.mcp_token_version += 1
    return {"token": security.create_token(user, "mcp")}


@router.post("/eval/token", dependencies=[Depends(security.RateLimit(240))])
def eval_token(body: ProfileIn, db: DB):
    """Contest contract: a fresh, isolated user with this profile, and a token usable at /mcp.
    The user has no password, so nobody can log in as them."""
    lat, lng = geo.CITY_CENTRES[body.city]
    user = User(
        email=f"eval-{secrets.token_hex(8)}@example.com",
        name="Eval user",
        address=f"1 Test Street, {body.city}",
        city=body.city,
        lat=lat,
        lng=lng,
        diet=body.diet,
        allergens=body.allergens,
        budget=body.budget,
    )
    db.add(user)
    db.flush()
    return {"token": security.create_token(user, "mcp")}


# --- Commerce -----------------------------------------------------------------
@router.get("/restaurants")
def restaurants(
    user: CurrentUser,
    db: DB,
    q: str | None = None,
    cuisine: str | None = None,
    veg: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta: int | None = None,
    include_closed: bool = False,
    sort_by: str = "rating",
    limit: int = 10,
) -> SearchOut:
    return services.search(
        db,
        user,
        query=q,
        cuisine=cuisine,
        veg_only=veg,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta,
        include_closed=include_closed,
        sort_by=sort_by,
        limit=limit,
    )


@router.get("/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, user: CurrentUser, db: DB) -> MenuOut:
    return services.get_menu(db, user, restaurant_id)


@router.get("/cart")
def cart(user: CurrentUser, db: DB) -> CartOut:
    return services.view_cart(db, user)


@router.post("/cart/items")
def cart_item(body: CartItemIn, user: CurrentUser, db: DB) -> CartOut:
    return services.add_to_cart(db, user, body.dish_id, body.quantity, body.mode, body.replace_cart)


@router.delete("/cart")
def empty_cart(user: CurrentUser, db: DB) -> CartOut:
    return services.clear_cart(db, user)


@router.post("/orders/preview")
def preview(user: CurrentUser, db: DB) -> PreviewOut:
    return services.preview_order(db, user)


@router.post("/orders", status_code=201)
def place(body: PlaceOrderIn, user: CurrentUser, db: DB) -> OrderOut:
    return services.place_order(db, user, body.confirmation_id, body.confirm_over_limit)


@router.get("/orders")
def orders(user: CurrentUser, db: DB) -> list[OrderOut]:
    return services.list_orders(db, user)


@router.get("/orders/{order_id}")
def order(order_id: str, user: CurrentUser, db: DB) -> OrderOut:
    return services.track_order(db, user, order_id)


@router.post("/orders/{order_id}/cancel")
def cancel(order_id: str, user: CurrentUser, db: DB) -> OrderOut:
    return services.cancel_order(db, user, order_id)


@router.get("/orders/{order_id}/stream")
async def order_stream(order_id: str, request: Request):
    """Server-sent events: one message each time the order changes status."""

    def read() -> OrderOut:
        with session_scope() as db:
            token = security.token_from_request(request)
            user = security.user_from_token(db, token) if token else None
            if user is None:
                raise HTTPException(401, "Please log in")
            return services.track_order(db, user, order_id)

    first = await run_in_threadpool(read)  # raises 401 or 404 before the stream starts

    async def events():
        current, last = first, None
        while True:
            if current.status != last:
                last = current.status
                yield sse(current.model_dump())
            if last in simulator.FINAL or await request.is_disconnected():
                return
            await asyncio.sleep(3)
            current = await run_in_threadpool(read)

    return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)


# --- Genie ----------------------------------------------------------------------
MEALS = [
    (5, 11, "breakfast", ["Something light for breakfast", "Idli under ₹200", "Masala dosa in 30 minutes"]),
    (11, 16, "lunch", ["A thali for lunch", "Biryani under ₹350", "Something healthy in 40 minutes"]),
    (16, 19, "evening snack", ["Street food under ₹200", "Pav bhaji, not too spicy", "Something sweet under ₹200"]),
    (19, 23, "dinner", ["A spicy dinner under ₹400", "North Indian food for two", "Kuch teekha, 300 ke andar"]),
]


@router.get("/suggestions")
def suggestions(user: CurrentUser, db: DB):
    """Openers that fit the time of day in India, plus the user's usual order if they have one."""
    hour = datetime.now(services.IST).hour
    meal, ideas = next(
        ((m, i) for start, end, m, i in MEALS if start <= hour < end),
        ("late-night bite", ["Something light and quick", "A dessert under ₹200", "Fried rice in 40 minutes"]),
    )
    usual = services.usual_order(db, user)
    return {"meal": meal, "ideas": (["My usual, please"] if usual else []) + ideas}


@router.post("/chat", dependencies=[Depends(security.RateLimit(120))])
async def chat(body: ChatIn, request: Request):
    """One chat turn, streamed as server-sent events. See genie.run_turn for the event types."""

    def identify() -> tuple[int, str]:
        with session_scope() as db:
            token = security.token_from_request(request)
            user = security.user_from_token(db, token) if token else None
            if user is None:
                raise HTTPException(401, "Please log in")
            return user.id, security.create_token(user, "mcp")

    user_id, mcp_token = await run_in_threadpool(identify)

    async def events():
        async for event in genie.run_turn(user_id, mcp_token, body.message, body.session_id):
            yield sse(event)

    return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)
