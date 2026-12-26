# Twiggy Genie

Order food from any AI assistant. Tell Genie "something spicy under ₹300 in 30 minutes, no peanuts" and it finds a dish that fits your diet and allergies, shows you a preview, and orders only after you say yes.

- **Live app:** https://twiggy-genie-chi-lilac.vercel.app
- **MCP endpoint:** https://twiggy-genie-chi-lilac.vercel.app/mcp
- **How it works:** [ARCHITECTURE.md](ARCHITECTURE.md)

Built with Python 3.13, FastAPI, the official MCP Python SDK, SQLAlchemy, Postgres (SQLite for local work) and plain JavaScript. Any OpenAI-compatible LLM works.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env        # add JWT_SECRET, and LLM_API_KEY if you have one
uvicorn app.main:app --port 8000
```

Open http://localhost:8000. Tables and data are created on first start. Without an LLM key, Genie runs in a simpler rule-based mode.

**Test logins** (password `Twiggy@2026`)

| Email | Profile |
|---|---|
| `veg@example.com` | Vegetarian, peanut allergy, Bengaluru, budget ₹500 |
| `nonveg@example.com` | Eats everything, shellfish allergy, Mumbai, budget ₹800 |

## Connect an MCP client

Get a test token. This also creates a fresh user with that profile:

```bash
curl -X POST http://localhost:8000/api/eval/token -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
```

Or log in and choose "Use in Claude or Cursor" to get a token for your own account.

**MCP Inspector**

```bash
npx @modelcontextprotocol/inspector --cli http://localhost:8000/mcp --transport http \
  --header "Authorization: Bearer TOKEN" --method tools/list
```

**Cursor** (`~/.cursor/mcp.json`)

```json
{"mcpServers": {"twiggy": {"url": "https://YOUR-APP/mcp", "headers": {"Authorization": "Bearer TOKEN"}}}}
```

**Claude Desktop** (`claude_desktop_config.json`, needs Node)

```json
{"mcpServers": {"twiggy": {
  "command": "npx",
  "args": ["-y", "mcp-remote", "https://YOUR-APP/mcp", "--header", "Authorization:${AUTH}"],
  "env": {"AUTH": "Bearer TOKEN"}
}}}
```

| Tool | What it does |
|---|---|
| `search_restaurants` | Finds dishes by words, cuisine, price, rating, spice and ETA. Unsafe dishes are left out |
| `get_menu` | Shows a full menu, with the reason any dish is blocked for this user |
| `add_to_cart` | Adds a dish. `mode: "set"` changes the quantity, and 0 removes it |
| `view_cart` | Shows items, total, ETA and warnings |
| `preview_order` | Checks the cart again and returns a `confirmation_id`, valid for 10 minutes |
| `place_order` | Needs that id. Above ₹2,000 or the user's budget it also needs `confirm_over_limit: true` |
| `track_order` | Shows status and history. Without an id it shows the latest order |
| `cancel_order` | Works until cooking starts |

Refusals are tool errors with a stable code, such as `ALLERGEN_CONFLICT` or `CART_CHANGED`.

## Feature status

| Feature | Status |
|---|---|
| M1 Auth and profile | Done |
| M2 Commerce API and order simulator | Done |
| M3 MCP server | Done. Tested with the MCP Python client and MCP Inspector |
| M4 Genie agent | Done. Measured below with Gemini on the live site, and in rule-based mode |
| M5 Guardrails in code | Done |
| M6 Evals | Done. Results below |
| G1 Streaming with a readable tool trace | Done |
| G2 Preference memory ("my usual") | Done |
| G3 Live tracking in the chat (SSE) | Done |
| Bonus: Hinglish | Done for common phrases in rule-based mode |
| Bonus: voice in and out | Built, for browsers with speech recognition such as Chrome |
| Bonus: suggestions by time of day | Done |
| Bonus: group orders | Not built |

## Evals

```bash
python -m evals.run_evals                                      # 40 sample intents
python -m evals.run_evals --file evals/extra_intents.json      # 15 harder ones
python -m evals.run_evals --base-url https://YOUR-APP --delay 5 --name llm
```

Each intent gets a new user and goes through the real chat endpoint. The script then inspects the cart and orders, and checks every dish against the raw dataset, not against the app's own guardrails.

**With Gemini, on the live site, 26 December 2026** (`gemini-3.5-flash-lite`, free tier)

| Measure | 40 sample intents |
|---|---|
| Task success | 40/40 (100%) |
| Constraint violations | 0 |
| Average tool calls per task | 2.5 |
| First reply, median | 4.9 s |
| First reply, 95th percentile | 11.9 s |
| Average tokens per task | 6,993 |
| Average cost per task | $0 on the free tier, about $0.002 at paid prices |
| Fell back to rule-based mode | 0 |

An earlier run the same day scored 39/40. The failure and the fixes it led to are listed below. This run was made from a browser with the same checks as `run_evals.py`, one intent every 15 seconds to stay inside the free limit.

**Rule-based mode, local server, 26 December 2026**

| Measure | 40 sample intents | 15 harder intents |
|---|---|---|
| Task success | 40/40 (100%) | 15/15 (100%) |
| Constraint violations | 0 | 0 |
| Average tool calls per task | 3.2 | 3.7 |
| First reply, median | 65 ms | 61 ms |
| First reply, 95th percentile | 124 ms | 88 ms |
| Average cost per task | $0 (no LLM is called) | $0 |

How to read these numbers:

- The agent was improved while looking at the 40 sample intents, so 100% there does not predict new phrasings. Results with an LLM also vary from run to run.
- The 15 harder intents were written afterwards. All passed on the first run, but reading the replies showed two poor answers. That led to fixes and a stricter check, so they are no longer unseen either.
- Intents 5, 15 and 29 ask for biryani in Pune and Delhi, where the dataset has none. The eval expects Genie to say so and offer something else, accepts the first offer, and checks the rest of the flow.

**What the evals caught**

1. Some first messages failed with a 401 straight after getting a token. FastAPI was committing the new user after sending the response. The database dependency now uses `scope="function"`, which commits first.
2. "Get me a biryani" returned Rava Upma from a restaurant called Biryani Co. Search now prefers dish names over restaurant names, and the eval checks for the right dish.
3. Asking for biryani where there is none led to unrelated suggestions. Genie now looks for dishes that share a word first, such as another paneer dish.

4. With Gemini, one reply came back completely blank. A blank reply now counts as a failure and the next model answers.
5. Gemini named dishes it had not looked up when something was blocked. An empty search now returns three real, safe alternatives with prices.
6. On vague requests Gemini showed its private notes to the user. The automatic checks passed; reading the replies caught it. Replies are now checked before they appear, and the evals look for this too.

## Tests

```bash
pytest
ruff check .
```

72 tests run against a real server with a real MCP client. They cover the contest contract, allergen, diet and budget traps, injected descriptions, faked, reused and shared confirmation ids, six simultaneous orders with one id, multi-turn edits, and a scripted LLM that hangs, stops halfway, says nothing or leaks its notes. Set `TEST_DATABASE_URL` to run them on Postgres.

## Deploy (Vercel and Neon)

1. Create a free Postgres database at neon.tech in the Singapore region. Copy the **pooled** connection string.
2. Push this repo to GitHub. In Vercel choose Add New, Project, and import it. Leave the build settings alone: Vercel finds `app/main.py`, and `vercel.json` sets the region.
3. Before pressing Deploy, add these environment variables:

| Name | Value |
|---|---|
| `DATABASE_URL` | the Neon connection string |
| `JWT_SECRET` | output of `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `LLM_API_KEY` | your Gemini (or other) key |
| `LLM_MODELS` | the models your key can use, separated by commas |

4. Use the short production address, `https://PROJECT.vercel.app`. The longer address of each single deployment asks visitors to log in to Vercel.

The `Dockerfile` runs the same app on any other host.

## AI usage log

| Where | How AI was used |
|---|---|
| Planning, code, tests, evals and docs | Written with Claude (Anthropic) from the contest brief and dataset |
| Bugs | Found by the evals and tests above, fixed with Claude |
| Review and changes by the author | TODO what you checked, changed and tested yourself |

## Code map

```
app/services.py       every business rule: search, cart, preview, order
app/guardrails.py     diet, allergen and injection checks, as pure functions
app/mcp_server.py     the 8 MCP tools
app/api.py            REST API and test-token endpoint
app/simulator.py      order lifecycle
app/agent/genie.py    one chat turn, and the yes/no gate
app/agent/llm.py      LLM planner
app/agent/rules.py    rule-based planner
app/agent/nlu.py      yes/no and allergy detection
app/agent/toolbox.py  Genie's MCP client
evals/  tests/  web/
```
