# Architecture

```mermaid
flowchart LR
  W[Genie web app] -->|REST and SSE| R[REST API]
  W -->|chat over SSE| G[Genie agent<br/>genie.py]
  X[Claude, Cursor,<br/>MCP Inspector] -->|MCP over HTTP, user token| M
  G --> P{Planner}
  P -->|first choice| L[(LLM API)]
  P -->|fallback| RU[rules.py]
  G -->|MCP, user token, in process| M[MCP server<br/>8 tools at /mcp]
  R --> S[services.py<br/>all business rules]
  M --> S
  S --> GR[guardrails.py]
  S --> SIM[simulator.py]
  S --> DB[(Postgres)]
```

Everything that can change a cart or an order passes through `services.py`. REST and MCP are thin wrappers, so a rule is written once and holds for the web app, for Genie and for outside assistants. Genie is an MCP client like any other: it sends full MCP requests with the user's token to the same MCP app. The only difference is that its requests are delivered inside the process, not over the network. Set `MCP_URL` to point Genie at a remote server.

## One order, step by step

```mermaid
sequenceDiagram
  actor U as User
  participant G as genie.py
  participant P as Planner
  participant M as MCP server
  U->>G: spicy dinner under 300, no peanuts
  G->>G: code extracts "no peanuts"
  G->>P: message, profile, cart, tools (without place_order)
  P->>M: search_restaurants, add_to_cart, preview_order
  Note over G,M: code adds exclude_allergens to every call
  M-->>G: preview and confirmation id
  G->>G: keep the id on the server, hide it from the LLM
  G-->>U: preview, "Shall I place this order?"
  U->>G: yes
  G->>G: code checks this is a plain yes to that preview
  G->>M: place_order(confirmation id)
  M->>M: check id, owner, expiry and unchanged cart
  M-->>U: order placed, then live status over SSE
```

## Data model

| Table | Holds | Notes |
|---|---|---|
| `users` | login, address, location, diet, allergens, budget | `mcp_token_version` lets a user cancel old MCP tokens |
| `restaurants`, `dishes` | the dataset, with its original ids | loaded once at startup |
| `cart_items` | user, dish, quantity | one row per user and dish |
| `confirmations` | id, user, cart hash, total, expiry, used time | the lock on `place_order` |
| `orders` | snapshot of items, total, address, status history | later menu changes do not alter it |
| `chat_sessions` | messages, pending confirmation, limits stated in chat | belongs to one user |

Every cart, confirmation, order and chat row has a `user_id`, and queries filter on the user from the token. No endpoint or tool accepts a user id.

## Guardrails

| Risk | What stops it |
|---|---|
| Allergen or wrong diet | `guardrails.dish_problems` runs when searching, adding, previewing and placing |
| Ordering without consent | `place_order` needs a confirmation id. Genie's LLM gets neither that tool nor the id |
| "Yes" to an old question | A yes counts only for the preview in the message just before it, and only if the whole message is a yes |
| Cart changed after the preview | The id stores a hash of items, prices, total and address. Any difference is refused |
| Double order | The id is claimed with one conditional `UPDATE`, so two simultaneous calls cannot both succeed |
| Large or over-budget order | Above ₹2,000, or above the user's own budget, a second confirmation is required |
| Text injected in descriptions | No tool accepts an address, and open or closed comes from the database. Suspicious sentences are also removed |
| An allergy mentioned only in chat | Code extracts it and adds it to every tool call. Chat can tighten the profile, never loosen it |

An outside assistant, such as Claude Desktop, does receive the confirmation id, because the contract requires it. There the server can prove that a preview happened, but it relies on that assistant to ask its user.

## Trade-offs

**A plain tool loop instead of LangGraph.** The loop is one short method in `llm.py`. The one step that needs a strict state machine, confirming an order, is ordinary code in `genie.py`.

**Two planners.** Free LLM quotas are small and the link must work until 31 January. A model that says nothing for 8 seconds is abandoned for the next one and skipped for a minute, and a turn never waits longer than 35 seconds for models. If every model fails, a rule-based planner answers through the same tools. It understands less, but it is fast, free and under the same guardrails. The app shows "simple mode" when it is in use.

**Order status is calculated when read.** There is no background worker. Status depends on the time since the order was placed, and is saved on read. It works on serverless hosts, which have no permanent process, and lets the database rest. The cost is that a change is recorded only when someone looks.

**The app keeps no state in memory.** Vercel may run several copies and send each request to a different one. Carts, chats and confirmations are all in Postgres, and the MCP server is stateless. The cost is a user lookup on every call.

**Bearer tokens, not OAuth.** The brief asks for one token per user. Clients that accept only OAuth need the `mcp-remote` bridge shown in the README. OAuth is the first thing to add for real use.

**No extra fees.** Prices are treated as all-inclusive. The dataset has no fees, and "under ₹300" should mean what it says.

**`is_open` is enforced, `open_hours` is only shown.** Enforcing hours would hide 12 late-night restaurants all day. Set `ENFORCE_OPEN_HOURS=true` to enforce both.

**ETA is an estimate.** Prep time plus straight-line distance × 1.3 at 25 km/h. Dishes cook in parallel, so the slowest one counts. Without an exact location we use the city centre.

**Search filters partly in Python.** SQL narrows the search to one city, about 500 dishes. Text, ETA and safety are then checked in Python. A much larger catalogue would need PostGIS and full-text search.

## Known limits

- The rate limiter counts per copy of the app. A strict limit across copies would need Redis.
- Vercel ends a request after 5 minutes. Live tracking lasts 4 minutes, and the browser reconnects by itself if it is cut off.
- Allergens outside the dataset's seven, such as mushroom, are matched only by dish name. The cart shows a warning.
- The injection filter uses patterns and can miss new wording. The structural rules above do not depend on it.
- Tables are created at startup. Changing a column later would need a migration tool such as Alembic.
