"""Genie's only way to touch the shop: the same MCP server outside assistants use.

By default the requests go to the MCP app in this process instead of over the network. They are
still full MCP requests with a bearer token, handled by the same code as a request to /mcp."""

import json
import time
from collections.abc import Callable

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from app.config import MCP_URL
from app.mcp_server import mcp_app

# Arguments that code adds to these tools, so a limit stated in chat holds even if the LLM forgets it.
_LIMITED = {"search_restaurants", "get_menu", "add_to_cart", "preview_order"}
_CHANGES_STATE = {"add_to_cart", "preview_order", "place_order", "cancel_order"}


class ToolFailure(Exception):
    """The tool refused. The text starts with a stable code such as ALLERGEN_CONFLICT."""

    @property
    def code(self) -> str:
        return str(self).split(":", 1)[0]


class Toolbox:
    def __init__(self, token: str, emit: Callable[[dict], None], allergens: list[str], diet: str | None):
        self.token, self.emit = token, emit
        self.allergens, self.diet = allergens, diet
        self.calls = 0
        self.changed_state = False
        self.preview: dict | None = None  # set when preview_order ran in this turn

    async def __aenter__(self):
        transport = None if MCP_URL else httpx2.ASGITransport(app=mcp_app)
        self._http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, timeout=30, transport=transport)
        self._client = Client(streamable_http_client(MCP_URL or "http://twiggy.internal/mcp", http_client=self._http))
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self._client.__aexit__(*exc)
        await self._http.aclose()

    async def list_tools(self):
        return (await self._client.list_tools()).tools

    async def call(self, name: str, **args) -> dict:
        if name in _LIMITED:
            if self.allergens:
                args["exclude_allergens"] = sorted({*(args.get("exclude_allergens") or []), *self.allergens})
            if self.diet:
                args["diet"] = self.diet
        self.calls += 1
        call_id = self.calls
        shown = {k: ("cnf_…" if k == "confirmation_id" else v) for k, v in args.items() if v is not None}
        self.emit({"type": "tool", "id": call_id, "name": name, "args": shown})
        started = time.perf_counter()
        result = await self._client.call_tool(name, args)
        ms = round((time.perf_counter() - started) * 1000)

        if result.is_error:
            text = result.content[0].text if result.content else "Tool failed"
            text = text.removeprefix(f"Error executing tool {name}: ")
            self.emit({"type": "tool_result", "id": call_id, "ok": False, "ms": ms, "summary": text})
            raise ToolFailure(text)

        data = result.structured_content
        self.emit({"type": "tool_result", "id": call_id, "ok": True, "ms": ms, "summary": _summary(name, data)})
        if name in _CHANGES_STATE:
            self.changed_state = True
        if name == "add_to_cart":
            self.preview = None  # the cart moved on, so an earlier preview is void
            self.emit({"type": "cart", "cart": data})
        elif name == "preview_order":
            self.preview = data
            self.emit({"type": "cart", "cart": data["cart"]})
        elif name in ("place_order", "cancel_order"):
            self.emit({"type": "order", "order": data})
        return data


def _summary(name: str, d: dict) -> str:
    """One readable line for the tool trace."""
    if name == "search_restaurants":
        hidden = f", {d['blocked_dishes']} hidden for safety" if d["blocked_dishes"] else ""
        return f"{d['total_matching_dishes']} dishes found{hidden}"
    if name == "get_menu":
        return f"{d['restaurant']['name']}: {sum(x['allowed'] for x in d['dishes'])} of {len(d['dishes'])} dishes suit you"
    if name in ("add_to_cart", "view_cart"):
        return f"{sum(i['quantity'] for i in d['items'])} item(s), ₹{d['total']}" if d["items"] else "Cart is empty"
    if name == "preview_order":
        return f"₹{d['cart']['total']}, waiting for your yes"
    return f"{d['order_id']}: {d['status']}"


_NOISE = {
    "allowed",
    "lat",
    "lng",
    "price_band",
    "delivers_to_user",
    "description_flagged",
    "message",
    "expires_at",
    "confirmation_id",
    "open_hours",
    "line_total",
    "city",
}


def compact(value):
    """Shrink a tool result for the LLM: fewer tokens, and no confirmation id in its context."""
    if isinstance(value, dict):
        if value.get("allowed") is False:
            return {"name": value["name"], "blocked": value["blocked_reasons"]}
        return {k: compact(v) for k, v in value.items() if k not in _NOISE and v not in (None, [], "", {})}
    if isinstance(value, list):
        return [compact(v) for v in value]
    return value


def as_llm_text(value: dict) -> str:
    return json.dumps(compact(value), ensure_ascii=False, separators=(",", ":"))
