"""One chat turn, start to finish.

Who decides what:
  * the planner (LLM, or rules as a fallback) decides what to search, add and say;
  * this file decides whether an order is placed. The confirmation id is kept here, on the
    server. The LLM never sees it and is never given place_order, so neither a confused
    model nor text hidden in a menu can place an order.
"""

import asyncio
import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime

from fastapi.concurrency import run_in_threadpool

from app import guardrails, services
from app.agent import nlu
from app.agent.llm import LLMPlanner, LLMUnavailable
from app.agent.rules import RulesPlanner, rupees
from app.agent.toolbox import Toolbox, ToolFailure
from app.config import HIGH_VALUE_LIMIT, LLM_API_KEY
from app.db import session_scope
from app.models import ChatSession, User, utcnow

log = logging.getLogger("twiggy.genie")
HISTORY_LIMIT = 16  # messages the LLM sees


def _load(user_id: int, session_id: str | None) -> dict:
    with session_scope() as db:
        user = db.get(User, user_id)
        chat = db.get(ChatSession, session_id) if session_id else None
        if chat is None or chat.user_id != user_id:  # never open somebody else's chat
            chat = ChatSession(id=secrets.token_urlsafe(16), user_id=user_id, history=[], state={})
            db.add(chat)
        return {
            "session_id": chat.id,
            "history": list(chat.history or []),
            "state": dict(chat.state or {}),
            "profile": {
                "name": user.name,
                "diet": user.diet,
                "allergens": user.allergens,
                "city": user.city,
                "address": user.address,
                "budget": user.budget,
            },
            "cart": services.view_cart(db, user).model_dump(),
            "usual": services.usual_order(db, user),
        }


def _save(session_id: str, history: list, state: dict) -> None:
    with session_scope() as db:
        chat = db.get(ChatSession, session_id)
        chat.history, chat.state, chat.updated_at = history[-40:], state, utcnow()


async def run_turn(user_id: int, mcp_token: str, message: str, session_id: str | None) -> AsyncIterator[dict]:
    """Yields events: session, token, tool, tool_result, cart, preview, order, notice, done."""
    queue: asyncio.Queue[dict | None] = asyncio.Queue()

    async def work():
        try:
            await _turn(user_id, mcp_token, message, session_id, queue.put_nowait)
        except Exception:
            log.exception("Chat turn failed")
            queue.put_nowait({"type": "error", "text": "Something went wrong on our side. Your cart is safe. Please try again."})
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(work())
    try:
        while (event := await queue.get()) is not None:
            yield event
    finally:
        await asyncio.shield(task)  # if the browser leaves, still finish and save the turn


async def _turn(user_id: int, mcp_token: str, message: str, session_id: str | None, emit: Callable[[dict], None]) -> None:
    started = time.perf_counter()
    ctx = await run_in_threadpool(_load, user_id, session_id)
    state, history = ctx["state"], ctx["history"]
    emit({"type": "session", "session_id": ctx["session_id"]})

    # Limits stated in chat ("no peanuts, I am vegetarian") apply to the rest of this chat.
    allergens, diet = nlu.extract_limits(message)
    state["allergens"] = sorted({*state.get("allergens", []), *allergens})
    if diet:
        state["diet"] = guardrails.stricter_diet(diet, state.get("diet"))

    # A yes counts only for the preview shown in the message right before it.
    pending = state.pop("pending", None)
    reply_kind = nlu.classify_reply(message) if pending else "other"

    async with Toolbox(mcp_token, emit, state["allergens"], state.get("diet")) as box:
        planner = None
        if reply_kind == "yes":
            text = await _confirm(box, state, pending)
            emit({"type": "token", "text": text})
        elif reply_kind == "no":
            text = "No problem, I haven't ordered anything. Your cart is still there if you want to change it."
            emit({"type": "token", "text": text})
        else:
            text, planner = await _plan(box, ctx, state, history, message, emit)

        if box.preview:
            text += _show_preview(box.preview, state, emit)

        history += [{"role": "user", "content": message}, {"role": "assistant", "content": text}]
        await run_in_threadpool(_save, ctx["session_id"], history, state)
        emit(
            {
                "type": "done",
                "planner": planner.model if planner else "code",
                "tool_calls": box.calls,
                "latency_ms": round((time.perf_counter() - started) * 1000),
                "tokens_in": planner.tokens_in if planner else 0,
                "tokens_out": planner.tokens_out if planner else 0,
                "cost_usd": planner.cost_usd if planner else 0,
                "model_calls": getattr(planner, "model_calls", []),
            }
        )


async def _plan(box: Toolbox, ctx: dict, state: dict, history: list, message: str, emit) -> tuple[str, LLMPlanner | RulesPlanner]:
    if LLM_API_KEY:
        planner = LLMPlanner()
        try:
            return await planner.run(box, _context(ctx, state), history[-HISTORY_LIMIT:], message, emit), planner
        except LLMUnavailable as err:
            log.warning("LLM unavailable (%s)", err)
            if box.changed_state:
                return await _finish_without_llm(box, emit), planner
            emit({"type": "notice", "text": "The AI model is busy, so I'm using simple mode."})
    planner = RulesPlanner()
    text = await planner.run(box, state, ctx["profile"], ctx["usual"], message)
    emit({"type": "token", "text": text})
    return text, planner


async def _finish_without_llm(box: Toolbox, emit) -> str:
    """The model stopped after changing the cart. Keep its work and show the preview ourselves."""
    text = "The AI model went quiet, but your cart is saved."
    if not box.preview:
        try:
            await box.call("preview_order")
        except ToolFailure:
            text += " What would you like to eat?"
    emit({"type": "token", "text": text})
    return text


def _context(ctx: dict, state: dict) -> str:
    """Facts the LLM needs on every turn."""
    p, cart, usual = ctx["profile"], ctx["cart"], ctx["usual"]
    items = "; ".join(f"{i['quantity']} x {i['name']} (id {i['dish_id']}, Rs {i['unit_price']}, spice {i['spice_level']})" for i in cart["items"])
    lines = [
        f"Now: {datetime.now(services.IST):%A %H:%M} in India.",
        f"User: {p['name'] or 'guest'}, city {p['city']}, diet {p['diet']}, allergies {', '.join(p['allergens']) or 'none'}, "
        f"usual budget {'Rs ' + str(p['budget']) if p['budget'] else 'not set'}.",
        f"Also avoid in this chat: {', '.join(state['allergens']) or 'nothing extra'}.",
        f"Cart: {items + ' from ' + cart['restaurant_name'] + ' (id ' + cart['restaurant_id'] + ')' if items else 'empty'}.",
    ]
    if usual:
        lines.append(
            f"Their usual: {usual['quantity']} x {usual['name']} (id {usual['dish_id']}) from {usual['restaurant_name']}, "
            f"ordered {usual['times_ordered']} time(s). Offer it when they ask for their usual."
        )
    return "Context\n" + "\n".join(lines)


def _show_preview(preview: dict, state: dict, emit) -> str:
    """Always shown by code after preview_order, so it cannot be skipped or misquoted."""
    cart = preview["cart"]
    state["pending"] = {
        "id": preview["confirmation_id"],
        "total": cart["total"],
        "twice": preview["requires_second_confirmation"],
        "asks_left": 2 if preview["requires_second_confirmation"] else 1,
        "over_high_value": cart["over_high_value_limit"],
        "budget": cart["budget"],
    }
    public = {k: v for k, v in preview.items() if k not in ("confirmation_id", "message")}
    emit({"type": "preview", "preview": public})
    items = ", ".join(f"{i['quantity']} × {i['name']}" for i in cart["items"])
    question = (
        f"\n\n{items} from {cart['restaurant_name']}. Total {rupees(cart['total'])}, arriving in about {cart['eta_minutes']} minutes "
        f"at {preview['delivery_address']}. Shall I place this order? (yes / no)"
    )
    if preview["requires_second_confirmation"]:
        question = question.replace(" Shall I", f" This is {_limit_text(state['pending'])}, so I'll check with you twice. Shall I")
    emit({"type": "token", "text": question})
    return question


def _limit_text(pending: dict) -> str:
    return f"above {rupees(HIGH_VALUE_LIMIT)}" if pending["over_high_value"] else f"over your {rupees(pending['budget'])} budget"


async def _confirm(box: Toolbox, state: dict, pending: dict) -> str:
    """The user said yes to the preview. This is the only place Genie calls place_order."""
    if pending["asks_left"] > 1:
        state["pending"] = {**pending, "asks_left": pending["asks_left"] - 1}
        return (
            f"Just to be sure: this order is {rupees(pending['total'])}, which is {_limit_text(pending)}. "
            "Do you really want me to place it? (yes / no)"
        )
    try:
        order = await box.call("place_order", confirmation_id=pending["id"], confirm_over_limit=pending["twice"])
    except ToolFailure as err:
        if err.code in ("CONFIRMATION_EXPIRED", "CART_CHANGED", "INVALID_CONFIRMATION"):
            try:
                await box.call("preview_order")
                return "That preview is out of date, so here is a fresh one."
            except ToolFailure as again:
                err = again
        return f"I couldn't place the order: {str(err).split(':', 1)[-1].strip()}"
    state["options"] = []
    return (
        f"Order placed! {order['restaurant_name']} has it. Order {order['order_id']}, {rupees(order['total'])}, "
        f"arriving in about {order['eta_minutes']} minutes. I'll post updates here."
    )
