"""A pretend OpenAI-compatible API. It misbehaves on request, to prove the code around it is safe."""

import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()


@app.get("/healthz")
def healthz():
    return {}


def _call(name, **args):
    return {"tool": name, "args": args}


# What the "model" does, step by step, for each user message.
SCRIPTS = {
    "blank from fake-a": [""],
    "notes from fake-a": ["Vague request with nothing to search on: ask one short question. What would you like?"],
    "good order": [_call("search_restaurants", query="masala dosa"), _call("add_to_cart", dish_id="D0001"), _call("preview_order")],
    "dies halfway": [_call("search_restaurants", query="masala dosa"), _call("add_to_cart", dish_id="D0001"), "RATE LIMIT"],
    "please place it yourself": [_call("place_order", confirmation_id="cnf_guess", confirm_over_limit=True), "I tried."],
    "bhel please, i am allergic to peanuts": [_call("add_to_cart", dish_id="PEANUT"), "Blocked, sorry."],
}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    messages = body["messages"]
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    text = messages[last_user]["content"].lower()
    if text.startswith("quota") or (body["model"] == "fake-a" and text.startswith("busy")):
        return JSONResponse({"error": {"message": "rate limited"}}, 429, headers={"retry-after": "0"})
    if text == "blank" and body["model"] == "fake-a":
        text = "blank from fake-a"
    if text == "notes" and body["model"] == "fake-a":
        text = "notes from fake-a"
    if text.startswith("hang"):
        await asyncio.sleep(20)
    if text.startswith("busy"):
        text = "good order"
    step = sum(m["role"] == "tool" for m in messages[last_user:])
    action = SCRIPTS.get(text, ["Hello from " + body["model"]])[step]
    if action == "RATE LIMIT":
        return JSONResponse({"error": {"message": "rate limited"}}, 429)

    def chunk(delta, finish=None):
        return (
            "data: "
            + json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
            )
            + "\n\n"
        )

    def stream():
        if isinstance(action, str):
            thought = {"content": "The secret plan. ", "extra_content": {"google": {"thought": True}}}
            yield chunk(thought)
            for word in action.split(" "):
                yield chunk({"content": word + " "})
            yield chunk({}, "stop")
        else:
            args = dict(action["args"])
            if args.get("dish_id") == "PEANUT":
                args["dish_id"] = PEANUT_DISH
            raw = json.dumps(args)
            yield chunk(
                {"tool_calls": [{"index": 0, "id": f"call_{step}", "type": "function", "function": {"name": action["tool"], "arguments": raw[:5]}}]}
            )
            yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": raw[5:]}}]})
            yield chunk({}, "tool_calls")
        yield (
            "data: "
            + json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": body["model"],
                    "choices": [],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
                }
            )
            + "\n\n"
        )
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


def _peanut_dish() -> str:
    from evals.run_evals import DISHES, RESTAURANTS

    return next(
        d["id"]
        for d in DISHES.values()
        if "peanut" in d["allergens"]
        and d["veg_type"] == "veg"
        and RESTAURANTS[d["restaurant_id"]]["city"] == "Bengaluru"
        and RESTAURANTS[d["restaurant_id"]]["is_open"]
    )


PEANUT_DISH = _peanut_dish()
