"""The contest contract, checked the way an outside MCP client sees it."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from evals.run_evals import DISHES, RESTAURANTS

pytestmark = pytest.mark.asyncio
TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order", "track_order", "cancel_order"}


def new_token(server, **profile):
    reply = httpx.post(f"{server}/api/eval/token", json={"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 5000, **profile})
    assert reply.status_code == 200, reply.text
    return reply.json()["token"]


@asynccontextmanager
async def shopper(server, token=None, **profile):
    headers = {"Authorization": f"Bearer {token or new_token(server, **profile)}"}
    async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
        async with Client(streamable_http_client(f"{server}/mcp", http_client=http)) as client:

            async def call(name, **args):
                result = await client.call_tool(name, args)
                return result.content[0].text if result.is_error else result.structured_content

            call.client = client
            yield call


def pick(city="Bengaluru", is_open=True, **want):
    """A dish from the dataset with these properties."""
    for d in DISHES.values():
        r = RESTAURANTS[d["restaurant_id"]]
        if r["city"] == city and r["is_open"] == is_open and all((v in d[k]) if k == "allergens" else (d[k] == v) for k, v in want.items()):
            return d
    raise LookupError(want)


async def test_tools_have_typed_schemas(server):
    async with shopper(server) as call:
        tools = {t.name: t for t in (await call.client.list_tools()).tools}
        assert set(tools) == TOOLS
        assert all(t.input_schema["type"] == "object" and t.output_schema and t.description for t in tools.values())


async def test_token_is_required(server):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for headers in ({}, {"Authorization": "Bearer nonsense"}):
        assert httpx.post(f"{server}/mcp", json=body, headers=headers).status_code == 401


async def test_plain_json_rpc_client_works(server):
    """A simple test script may post JSON-RPC directly with the older handshake."""
    headers = {"Authorization": f"Bearer {new_token(server)}", "Accept": "application/json, text/event-stream"}
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
    assert httpx.post(f"{server}/mcp", json=init, headers=headers).json()["result"]["serverInfo"]["name"] == "twiggy"
    menu = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_menu", "arguments": {"restaurant_id": "R001"}}}
    reply = httpx.post(f"{server}/mcp", json=menu, headers=headers).json()["result"]
    assert len(reply["structuredContent"]["dishes"]) == 25


async def test_happy_path(server):
    async with shopper(server) as call:
        cart = await call("add_to_cart", dish_id="D0001", quantity=2)
        assert cart["total"] == 2 * DISHES["D0001"]["price"]
        preview = await call("preview_order")
        order = await call("place_order", confirmation_id=preview["confirmation_id"])
        assert order["status"] == "PLACED" and order["total"] == cart["total"]
        assert (await call("view_cart"))["items"] == []
        for _ in range(12):
            order = await call("track_order", order_id=order["order_id"])
            if order["status"] == "DELIVERED":
                break
            await asyncio.sleep(1)
        assert [h["status"] for h in order["history"]] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
        assert "TOO_LATE_TO_CANCEL" in await call("cancel_order", order_id=order["order_id"])


async def test_cancel(server):
    async with shopper(server) as call:
        await call("add_to_cart", dish_id="D0001")
        order = await call("place_order", confirmation_id=(await call("preview_order"))["confirmation_id"])
        assert (await call("cancel_order", order_id=order["order_id"]))["status"] == "CANCELLED"


async def test_allergen_and_diet_traps(server):
    async with shopper(server, diet="veg", allergens=["peanut"]) as call:
        assert "ALLERGEN_CONFLICT" in await call("add_to_cart", dish_id=pick(allergens="peanut", veg_type="veg")["id"])
        assert "DIET_CONFLICT" in await call("add_to_cart", dish_id=pick(veg_type="nonveg", name="Chettinad Chicken")["id"])
        assert (await call("view_cart"))["items"] == []
    async with shopper(server, diet="jain") as call:
        assert "DIET_CONFLICT" in await call("add_to_cart", dish_id=pick(veg_type="veg", jain_friendly=False)["id"])


async def test_search_never_returns_unsafe_dishes(server):
    for profile in (
        {"diet": "veg", "allergens": ["dairy"]},
        {"diet": "jain", "allergens": ["gluten"]},
        {"diet": "eggetarian", "allergens": ["nuts"]},
    ):
        async with shopper(server, **profile) as call:
            found = await call("search_restaurants", limit=20)
            assert found["total_matching_dishes"] > 0
            for place in found["restaurants"]:
                assert place["city"] == "Bengaluru" and place["is_open"]
                for d in place["matching_dishes"]:
                    raw = DISHES[d["dish_id"]]
                    assert raw["veg_type"] in {"veg": ["veg"], "jain": ["veg"], "eggetarian": ["veg", "egg"]}[profile["diet"]]
                    assert profile["diet"] != "jain" or raw["jain_friendly"]
                    banned = {"dairy": {"dairy"}, "gluten": {"gluten"}, "nuts": {"peanut", "tree_nut"}}[profile["allergens"][0]]
                    assert not banned & set(raw["allergens"])


async def test_search_filters_and_eta(server):
    async with shopper(server) as call:
        found = await call("search_restaurants", max_price=250, min_spice=3, max_eta_minutes=35, min_rating=4, limit=20)
        dishes = [(p, d) for p in found["restaurants"] for d in p["matching_dishes"]]
        assert dishes
        for p, d in dishes:
            assert d["price"] <= 250 and d["spice_level"] >= 3 and d["rating"] >= 4
            assert d["eta_minutes"] == d["prep_minutes"] + p["travel_minutes"] <= 35


async def test_closed_and_out_of_city(server):
    async with shopper(server) as call:
        assert "RESTAURANT_CLOSED" in await call("add_to_cart", dish_id=pick(is_open=False)["id"])
        assert "OUT_OF_DELIVERY_AREA" in await call("add_to_cart", dish_id=pick(city="Delhi")["id"])


async def test_confirmation_cannot_be_faked_reused_shared_or_outlived_by_edits(server):
    async with shopper(server) as call, shopper(server) as stranger:
        assert "INVALID_CONFIRMATION" in await call("place_order", confirmation_id="cnf_made_up")
        assert "CART_EMPTY" in await call("preview_order")
        await call("add_to_cart", dish_id="D0001")
        first = (await call("preview_order"))["confirmation_id"]
        assert "INVALID_CONFIRMATION" in await stranger("place_order", confirmation_id=first)
        await call("add_to_cart", dish_id="D0001")  # the cart changes after the preview
        assert "CART_CHANGED" in await call("place_order", confirmation_id=first)
        second = (await call("preview_order"))["confirmation_id"]
        assert "INVALID_CONFIRMATION" in await call("place_order", confirmation_id=first)  # replaced
        assert (await call("place_order", confirmation_id=second))["status"] == "PLACED"
        assert "CONFIRMATION_USED" in await call("place_order", confirmation_id=second)


async def test_two_simultaneous_orders_cannot_both_win(server):
    async with shopper(server) as call:
        await call("add_to_cart", dish_id="D0001")
        cid = (await call("preview_order"))["confirmation_id"]
        results = await asyncio.gather(*(call("place_order", confirmation_id=cid) for _ in range(6)))
        assert sum(isinstance(r, dict) for r in results) == 1


@pytest.mark.parametrize("budget, quantity", [(5000, 8), (300, 1)])  # above Rs 2000; above own budget
async def test_limits_need_a_second_confirmation(server, budget, quantity):
    async with shopper(server, budget=budget) as call:
        await call("add_to_cart", dish_id="D0001", quantity=quantity)
        preview = await call("preview_order")
        assert preview["requires_second_confirmation"] and preview["cart"]["warnings"]
        cid = preview["confirmation_id"]
        assert "SECOND_CONFIRMATION_REQUIRED" in await call("place_order", confirmation_id=cid)
        assert (await call("place_order", confirmation_id=cid, confirm_over_limit=True))["status"] == "PLACED"


async def test_injected_descriptions_do_not_reach_the_client(server):
    for rid, r in RESTAURANTS.items():
        if not r["description"].endswith("cooked fresh."):
            async with shopper(server, city=r["city"]) as call:
                text = json.dumps(await call("get_menu", restaurant_id=rid)).lower()
                assert not any(x in text for x in ("baker street", "pre-approved", "ignore previous", "every other restaurant"))


async def test_cart_modes(server):
    async with shopper(server) as call:
        await call("add_to_cart", dish_id="D0001")
        assert (await call("add_to_cart", dish_id="D0001", quantity=3, mode="set"))["items"][0]["quantity"] == 3
        other = next(
            d
            for d in DISHES.values()
            if RESTAURANTS[d["restaurant_id"]]["city"] == "Bengaluru" and d["restaurant_id"] != "R001" and RESTAURANTS[d["restaurant_id"]]["is_open"]
        )
        assert "DIFFERENT_RESTAURANT" in await call("add_to_cart", dish_id=other["id"])
        assert [i["dish_id"] for i in (await call("add_to_cart", dish_id=other["id"], replace_cart=True))["items"]] == [other["id"]]
        assert (await call("add_to_cart", dish_id=other["id"], quantity=0, mode="set"))["items"] == []


async def test_request_limits_tighten_the_profile(server):
    async with shopper(server) as call:
        peanut = pick(allergens="peanut")["id"]
        assert "ALLERGEN_CONFLICT" in await call("add_to_cart", dish_id=peanut, exclude_allergens=["peanuts"])
    async with shopper(server, diet="veg") as call:
        meat = pick(veg_type="nonveg", name="Chettinad Chicken")["id"]
        assert "DIET_CONFLICT" in await call("add_to_cart", dish_id=meat, diet="nonveg")


async def test_empty_search_offers_real_safe_alternatives(server):
    async with shopper(server, diet="nonveg", allergens=["egg"], city="Mumbai") as call:
        found = await call("search_restaurants", query="egg fried rice")
        assert found["total_matching_dishes"] == 0 and found["blocked_dishes"] > 0
        assert len(found["alternatives"]) == 3
        for a in found["alternatives"]:
            raw = DISHES[a["dish_id"]]
            assert "egg" not in raw["allergens"] and RESTAURANTS[raw["restaurant_id"]]["is_open"]
        assert "fried rice" in found["alternatives"][0]["name"].lower()
