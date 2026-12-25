# Store operations agent

A manager asks why revenue fell. The agent measures the decline, proposes changes and waits for a reviewer. Try the [interview exercises](INTERVIEW.md) after running the demo. The original starter documentation follows below.

## Quick start

For a reproducible run with Python 3.11+ and uv, use `uv run --locked --extra dev python demo.py`. This installs the locked dependencies, runs both services in process against a private store, simulates approval and prints the trace. No API key is needed.

Alternatively, use Python 3.11+ in a virtual environment. One installation command from the project root, then an isolated demonstration with simulated approvals.

```sh
python -m pip install -e ".[dev]"
python demo.py
```

### Choosing a planner

The service loads a local `.env` at startup. Without a Gemini key it uses deterministic offline rules. With `GEMINI_API_KEY` present it uses Gemini. Set `PLANNER_MODE=offline` to force local planning or `PLANNER_MODE=gemini` to require a key. The demo and evals always use offline rules or test doubles. Copy [.env.example](.env.example) to a private .env only if you need a new configuration. Never commit keys.

Gemini receives the request, aggregate summary and relevant candidate evidence, including matching changes or open orders. The model defaults to gemini-3.1-flash-lite. Override GEMINI_MODEL if needed. A failed model call or unsupported selection fails the run before writes. Review the model event to diagnose errors. Avoid sensitive input, as local event logs include prompts and raw model replies.

### Running both services

For interactive review, run each command in a separate terminal using the same environment. Keep the agent on a single worker. Both servers bind to localhost. The agent persists in runs.db. The mock store resets in memory when restarted.

```sh
python -m store_api.app
python -m uvicorn my_agent.app:app --port 8000
```

For the exact example below, start with a fresh mock store and offline mode. In PowerShell, run `$env:PLANNER_MODE="offline"` in the agent terminal before starting Uvicorn. The selected IDs can vary with Gemini. Always inspect pending changes before reviewing.

Open [agent docs](http://127.0.0.1:8000/docs) or use Bash below. In Windows PowerShell 5, the docs page avoids shell quoting issues. The start and review calls wait for their work to finish. Run IDs below are illustrative.

```bash
base=http://127.0.0.1:8000/runs
curl -s "$base" -H 'Content-Type: application/json' -d '{"request":"Revenue down. Diagnose and fix it."}'
# {"run_id":"bd0154b5984041bc9ff13fd44c05007c","status":"awaiting_review"}
id=bd0154b5984041bc9ff13fd44c05007c  # replace with returned ID
curl -s "$base/$id"
curl -i "$base/$id/report"  # 409 {"detail":"Report pending"}
curl -s "$base/$id/review" -H 'Content-Type: application/json' -d '{
  "decisions":[
    {"id":"SKU-001","decision":"edit","value":105},
    {"id":"SKU-008","decision":"reject","comment":"Wait for warehouse count"},
    {"id":"SKU-014","decision":"approve"}
  ]}'
curl -s "$base/$id/events"
curl -s "$base/$id/report"
# Expected excerpt after mixed review
# {"status":"partial","revisions":[{"omit":"SKU-008","reason":"Wait for warehouse count","next_step":"Leave unchanged for manual follow-up"}]}
```

Submit any subset of pending IDs. To accept all three, use approve for each and omit value. Rejection removes the action from the selected plan, preserves the comment and records a manual follow-up in a replan event. It never silently substitutes a new write. Remaining proposals stay available. Invalid edits return 422 before batch execution. Replayed decisions return 409. A verified subset plus failures or rejections yields partial. No verified changes with outstanding failures or rejections yields incomplete. Analysis without planned writes returns analysis_only. Inspect changes for final targets, observed values and errors. Findings preserve the original recommendations.

## How it works

1. [Run.investigate](my_agent/app.py) fetches data through [Tools.call](my_agent/tools.py). A fixed sequence keeps the cost and scope predictable. SQLite checkpoints store proposals, decisions, evidence and ordered events together. A process lock serializes review requests.
2. [Analysis](my_agent/analysis.py) binds metrics into a temporary in-memory database, enables query_only and runs fixed read-only SQL. Revenue is summed in cents. The latest ten dates are compared with the preceding ten. Conversion is total orders divided by total views. Python joins results to history, products and open orders. This assumes complete daily rows and enough history. The SQL interface accepts no user SQL, paths or code. It offers no OS isolation, CPU budget or protection against oversized inputs.
3. [Planner](my_agent/planner.py) chooses supported SKU and action pairs. Offline rules recognize repair verbs, inventory requests and SKU scope. Intent and negation handling are limited. [Gemini](my_agent/llm.py) uses the Interactions API with a Pydantic Plan schema. Unknown pairs, duplicate selections and extra model-supplied target fields are rejected. The report uses computed evidence and deterministic reasons. Only the trace contains free-form model output. Monitoring never becomes a write. Model events include latency and token usage when supplied. Offline usage is zero.
4. [Tools](my_agent/tools.py) owns the typed registry and policy. Reads and SQL are allowed. Writes require approval matching the exact action and unchanged product snapshot. Edits and retries go through dispatch again. Price must be in whole cents, at least unit cost and within ±30% of current price, inclusive. No discounts at zero stock. Restocks require positive integer quantity within supplier maximum, no open order and cost at most $5,000 per order. Demand assumes one unit per order. Low stock means at most five days of cover. Target quantity is five days of recent demand rounded to nearest integer, capped by supplier and budget.
5. HTTP 429 gets up to three retries with exponential backoff respecting Retry-After. A price mismatch gets one more PATCH. Status polls every 250 ms for roughly three seconds plus network/backoff time. Orders are checked by ID, SKU, open status, quantity and total cost. Ambiguous transport failures remain unverified. No automatic compensation or blind reordering. A later status change may still settle after timeout. Reconcile before another action.

## Walkthrough of a real demo run

Run `bd0154b5984041bc9ff13fd44c05007c` used the default faults and offline planner. Event positions start at one. Rerun with `python demo.py` for a fresh isolated trace. Poll counts can vary.

- Events 1–16 loaded data and selected three repairs and one monitoring action. Nov 11–20 vs Nov 21–30, 2026 showed revenue $160,043 → $131,734 (−17.69%), views 39,305 → 38,650 (−1.67%) and conversion 6.10% → 5.11%.
- SKU-001 revenue fell $29,782 → $9,730 alongside the Nov 20 price increase from $99 to $139. SKU-014 fell $17,516 → $1,682 after a Nov 22 catalog hide. Other products offset some losses. The timing suggests likely contributors, without proving causality. SKU-008 had 105 units and 349 orders over ten days, about 3.01 days of cover. SKU-019 had zero stock and open RO-002.
- Events 26–27 retried a rate-limited read. Event 36 paused. Three simulated reviewer approvals preceded execution at 40.
- Event 45 returned 200 but the read still showed $139. Events 54–55 hit 429 then 200. Event 60 verified $99. The reversal is a 28.78% cut because the denominator is $139.
- Event 73 verified open RO-003 for 174 units at $28 each ($4,872). Event 79 requested visibility. Polls continued through another 429 until event 97 verified active. Event 98 recorded success. This confirms state changes only. Revenue recovery requires future measurements.

## Evals

`python -m pytest -q` runs the complete suite. With uv, run `uv run --locked --extra dev python -m pytest -q`. Latest output from an isolated Python 3.12 installation follows.

```text
...........................                                              [100%]
27 passed in 29.03s
```

[Agent evals](tests/test_agent.py) reset the mock and set faults per case through admin endpoints. Graders check independent Python sums, seed diagnoses, blocked writes, restart and edits, stale state, transient faults, permanent silent failure, delayed status timeout, invalid batch edits, new orders arriving during review, rejection and stubbed Gemini responses. The adapter test checks the schema sent to the SDK and ensures that a fabricated dollar figure in the model reason never enters the report. No paid API calls. With always-drop, the price stays $139, the order and visibility verify, and the run is partial.

## What I'd improve next

A Shopify deployment would first need authenticated reviewers, tenant isolation, pagination and versioned conditional updates. The current check and write can race external writers. A crash during execution requires manual reconciliation. Use an idempotency key and durable job per action before adding workers. Keep a redacted append-only event store instead of rewriting full raw metrics in SQLite. Add bounded queries, better seasonal baselines and post-change monitoring.

---


# Store Operations Starter Kit

Deterministic mock e-commerce API and take-home starter kit for **Express Analytics** Agentic Systems roles.

Use this service as the target store for your agent so you can spend your time on what matters: agent architecture, deterministic policy hooks, human-in-the-loop approvals, read-back verification, tracing, and evals.

## Assignments

Pick the brief for the role you are applying to:

- **AI Engineer - Agentic Systems (1-3 Years):** [ASSIGNMENT.md](./ASSIGNMENT.md)
- **AI Engineering Intern - Agentic Systems:** [ASSIGNMENT_INTERN.md](./ASSIGNMENT_INTERN.md)

## Quick Start

Requires Python 3.11+.

```bash
git clone https://github.com/ExpressAnalytics/store-ops-starter-kit.git
cd store-ops-starter-kit

# With uv (recommended)
uv sync --extra dev
uv run store-api
```

Or with `pip`:

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
store-api
```

The API starts on `http://127.0.0.1:8100` (override with `STORE_API_PORT`). Interactive OpenAPI docs live at `http://127.0.0.1:8100/docs`.

Quick smoke check in a second terminal:

```bash
curl -s http://127.0.0.1:8100/health
curl -s "http://127.0.0.1:8100/products?category=audio" | head -c 300
```

Run the starter kit's own checks:

```bash
uv run pytest
uv run ruff check .
```

## What Is Inside the Mock Store

- **Deterministic seed data:** 3 categories (`audio`, `home_office`, `accessories`), 20 products (`SKU-001` through `SKU-020`), 30 days of daily metrics (`2026-11-01` to `2026-11-30`), price/status change history, and restock orders.
- **Planted operational issues:** Store-wide daily revenue drops ~20% in the final 10 days while overall page views stay roughly flat. Your agent must diagnose the causes from the data and history, not guess.
- **Realistic API failure modes:** Rate limits, validation errors, silent write failures, and eventual consistency lag are enabled by default so your agent is tested against how real commerce and ad platforms behave.

## API Reference

### Read Endpoints

| Method | Path | Query Params | Purpose |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | | Health check (never rate-limited). |
| `GET` | `/products` | `category`, `status` | List products with current price, unit cost, stock, status, and supplier max restock. |
| `GET` | `/products/{product_id}` | | Fetch a single product. Returns `404` for unknown IDs. |
| `GET` | `/metrics` | `product_id`, `category`, `start_date`, `end_date` | Daily `page_views`, `add_to_carts`, `orders`, and `revenue` (inclusive ISO `YYYY-MM-DD` filters). |
| `GET` | `/change-history` | `product_id`, `since` | Price and status audit log (`actor`, `field`, `old_value`, `new_value`, `timestamp`, `note`). |
| `GET` | `/restock-orders` | `product_id`, `status` | Existing restock orders (`open`, `received`, `cancelled`). |

### Write Endpoints

| Method | Path | JSON Body | Purpose |
| :--- | :--- | :--- | :--- |
| `PATCH` | `/products/{product_id}/price` | `{"price": float, "reason": str}` | Update product price (`422` if `<= 0`). |
| `PATCH` | `/products/{product_id}/status` | `{"status": "active" \| "hidden", "reason": str}` | Show or hide a product in the catalog. |
| `POST` | `/restock-orders` | `{"product_id": str, "quantity": int, "reason": str}` | Place a restock order (`422` if `<= 0` or above `supplier_max_restock`). |

### Failure Modes

1. **HTTP 429 rate limiting:** Every 7th store API request returns `429 Too Many Requests` with `Retry-After: 1`.
2. **Validation errors (`422`):** Rejected immediately with a descriptive `detail` message.
3. **Silent price write failure:** In default `first_write` mode, the first `PATCH /products/{id}/price` for any SKU returns `200 OK` (`{"accepted": true}`) without changing the stored price. Reading the product back reveals the mismatch; retrying applies the update.
4. **Eventual consistency lag:** `PATCH /products/{id}/status` returns `200 OK`, and the new status appears on reads after ~2 seconds.

### Admin & Eval Controls

Admin routes are exempt from rate limiting so automated evals stay fast and repeatable:

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `POST` | `/admin/reset` | Restore the initial seed catalog, metrics, history, restock orders, and fault counters. |
| `GET` | `/admin/faults` | Inspect active fault settings. |
| `POST` | `/admin/faults` | Override fault settings at runtime (partial JSON body). |

Example: force unrecoverable silent write failures in a failure-path eval, then reset:

```bash
curl -s -X POST http://127.0.0.1:8100/admin/reset
curl -s -X POST http://127.0.0.1:8100/admin/faults \
  -H "Content-Type: application/json" \
  -d '{"silent_price_fail_mode": "always", "status_lag_seconds": 0.2}'
```

Environment variables (defaults applied on startup and on `/admin/reset`):

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `STORE_API_PORT` | `8100` | Local listen port for `store-api`. |
| `STORE_RATE_LIMIT_EVERY` | `7` | Return `429` every Nth store request (`0` disables). |
| `STORE_SILENT_PRICE_FAIL_MODE` | `first_write` | One of `first_write`, `always`, `off`. |
| `STORE_STATUS_LAG_SECONDS` | `2.0` | Propagation delay for status updates (`0` applies immediately). |

## Repository Layout

| Path | Role |
| :--- | :--- |
| `store_api/app.py` | FastAPI server, middleware, and `StoreBackend` state manager. |
| `store_api/seed.py` | Deterministic catalog, 30-day metrics, change history, and restock orders. |
| `store_api/faults.py` | Rate-limit counter, silent-write fault state, and delayed status queue. |
| `store_api/models.py` | Pydantic request/response schemas and fault configuration. |
| `tests/test_store_api.py` | Automated tests verifying seed math, planted issues, and all fault modes. |
| `ASSIGNMENT.md` | Take-home brief for AI Engineer - Agentic Systems (1-3 Years). |
| `ASSIGNMENT_INTERN.md` | Take-home brief for AI Engineering Intern - Agentic Systems. |
