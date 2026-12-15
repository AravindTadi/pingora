# Restaurant Ordering Platform

AI-powered ordering for restaurants over WhatsApp. Customers chat in plain language; Claude
(on Amazon Bedrock) helps them browse the menu, build a pickup order and place it; the kitchen
accepts and updates the order; customers get status messages on WhatsApp.

**MVP scope:** one restaurant, pickup only, pay at the counter, WhatsApp channel, US region.
The data model is multi-tenant from day one (every row carries `tenant_id`, enforced by
Postgres row-level security), so onboarding more restaurants later is configuration, not a
data migration.

## How it works

```
WhatsApp ──webhook──▶ /v1/webhooks/whatsapp ──▶ inbound queue ──▶ worker
                       (verify signature,          (in-process      │
                        dedupe, store, 200)         for the MVP)    ▼
                                                           AI orchestrator ──▶ Claude on Bedrock
                                                                 │  ▲            (tool use)
                                                     tool calls  ▼  │ results
                                              catalog · cart/pricing · order engine
                                                                 │
                                          order events (outbox) ─┴─▶ notifications ──▶ WhatsApp
Kitchen / owner ──▶ admin & staff API (/v1/restaurants/...)
```

Design rules the code follows:

- **The LLM proposes, the engine decides.** Prices, totals, tax, availability and status
  changes are computed in code. The model only picks tools and phrases replies. Carts store
  menu ids, never prices.
- **Explicit confirmation before an order exists.** `review_order` shows an engine-generated
  itemized summary with Confirm / Edit buttons; `place_order` is rejected unless the customer
  confirmed that exact cart (fingerprint match) in their latest message. The summary is
  also shown automatically whenever a turn leaves a changed cart complete, so it does not
  depend on the model calling `review_order`. A confirmation is a
  Confirm tap or a plain yes ("yes but no fries" is not one), the summary expires after
  `ORDER_CONFIRMATION_TTL_MINUTES`, and `clear_cart` voids it when the customer declines.
- **Customer text is data.** It reaches the model inside `<customer_message>` tags with
  emails, phone numbers and card numbers masked; the customer's phone number and profile
  name are never put in the prompt. Abusive messages (Bedrock Guardrails via
  `BEDROCK_GUARDRAIL_ID`, plus optional `MODERATION_BLOCKED_TERMS`) get a fixed reply and
  never reach the model.
- **No guessing.** Menu questions get one or two sentences; when the answer is not in the
  menu or a tool result the assistant says so and gives the restaurant's phone number.
- **Grounded replies.** Every dollar amount in the assistant's reply must match the menu,
  the cart or a tool result; otherwise the model is asked to rewrite once, then a safe
  fallback is sent.
- **Channel-independent core.** WhatsApp is an adapter (`app/integrations/whatsapp`) that
  produces a neutral `InboundMessage` and renders an `OutboundMessage`.
- **Tenant ids come from the session, never from the model**, so a prompt injection cannot
  reach another tenant's data.
- **One state machine** (`app/services/order_state.py`) for every status change, with an
  audit row, optimistic locking and an outbox event in the same transaction.

## Project layout

```
app/
  main.py                 FastAPI app factory; starts the inbound workers and outbox relay
  config.py               Pydantic settings (env vars / .env)
  logging_config.py       structlog setup (console or JSON)
  db/session.py           async engine, sessions, tenant scoping for row-level security
  models/                 SQLAlchemy models (tenant, restaurant, menu, customer, conversation, order, outbox)
  schemas/                Pydantic request/response models for the API
  services/
    catalog.py            menu reads, search, compact menu index for the prompt
    cart.py               cart lines, option validation, pricing and tax
    orders.py             order placement and transitions (the order engine)
    order_state.py        state machine and customer status texts
    hours.py              opening hours, pickup-time rules (restaurant timezone)
    conversations.py      customers, conversations, message log, LLM history
    notifications.py      order-event notifications and the outbox relay
  ai/
    llm.py                LLM interface, Claude client (Anthropic SDK) and the model router
    nova.py               Amazon Nova client (Bedrock Converse API)
    prompts.py            system prompt and per-turn context
    tools.py              tool definitions + executor
    orchestrator.py       the bounded agent loop, guardrails and rendering
    guardrails.py         price grounding check
    safety.py             PII masking, content moderation, customer-text wrapping
    fake_llm.py           scripted/echo models for tests and offline runs
  integrations/whatsapp/  Cloud API client, webhook parsing and signature verification
  channels/types.py       channel-neutral message types
  worker/                 inbound queue and message processor
  api/routes/             webhooks, restaurants, menu, orders & conversations, health
alembic/                  migrations (schema + row-level security policies + grants)
scripts/seed.py           sample restaurant: "Maple Street Grill", Austin TX, 37 items
tests/                    pytest suite (runs against real PostgreSQL)
```

## Quick start (Docker)

Requirements: Docker with Compose v2.

```bash
cp .env.example .env          # fill in AWS and WhatsApp values (see below)
docker compose up --build     # Postgres, migrations + seed, then the API on :8000
```

Open http://localhost:8000/docs for the interactive API. Without AWS credentials yet, set
`LLM_PROVIDER=fake` in `.env` to run the whole pipeline with an echo bot.

## Local development (without Docker for the app)

Requirements: Python 3.12+, PostgreSQL 16 (or `docker compose up -d db`).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
docker compose up -d db       # creates the restaurant_app role on first start
alembic upgrade head          # uses DATABASE_ADMIN_URL
python -m scripts.seed        # prints the restaurant id
uvicorn app.main:app --reload
```

Run the checks:

```bash
pytest -q                     # creates and drops its own restaurant_test database
ruff check . && ruff format --check . && mypy app
```

## Environment variables

| Variable | Required | Default | Purpose |
| --- | --- | --- | --- |
| `DATABASE_URL` | yes | local `restaurant_app` URL | Runtime DB role. Must **not** have `BYPASSRLS`, so row-level security applies. |
| `DATABASE_ADMIN_URL` | yes | same as `DATABASE_URL` | Privileged role for migrations and the seed script. |
| `DATABASE_APP_ROLE` | no | `restaurant_app` | Role that migrations grant table privileges to. |
| `ADMIN_API_KEY` | yes | `change-me` | Shared key for the admin/staff API, sent as `X-Admin-Api-Key`. |
| `LLM_PROVIDER` | no | `bedrock` | `fake` runs without AWS (echo replies). |
| `AWS_REGION` | yes | `us-east-1` | Bedrock region. |
| `AWS_PROFILE` / `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | one of | | Standard AWS credential chain; on ECS use the task role. |
| `BEDROCK_MODEL_ID` | no | `amazon.nova-micro-v1:0` | Bedrock model or inference profile. `amazon.nova-*` IDs use the Converse API; Claude IDs (e.g. `us.anthropic.claude-sonnet-5-5`) use the Messages API. |
| `BEDROCK_EFFORT` | no | `low` | Claude 5.x effort level (`low` to `max`); ignored for Nova and older Claude models. |
| `BEDROCK_MAX_TOKENS` | no | `8000` | Output cap per model call. |
| `WHATSAPP_ACCESS_TOKEN` | yes | | Cloud API token (system user token for production). |
| `WHATSAPP_APP_SECRET` | yes | | Meta app secret, used to verify `X-Hub-Signature-256`. |
| `WHATSAPP_VERIFY_TOKEN` | yes | | Any random string; enter the same value in the Meta webhook settings. |
| `WHATSAPP_API_VERSION` | no | `v27.0` | Graph API version. |
| `WHATSAPP_SEND_ENABLED` | no | `true` | `false` logs outbound messages instead of sending them. |
| `SEED_WHATSAPP_PHONE_NUMBER_ID` | for seed | | Your WhatsApp phone number id, linked to the sample restaurant. |
| `SEED_STAFF_ALERT_WHATSAPP` | no | | Comma-separated numbers that get new-order alerts. |
| `LOG_LEVEL`, `LOG_JSON` | no | `INFO`, `false` | Logging. Use JSON in deployed environments. |

## Connecting WhatsApp

1. In the [Meta developer console](https://developers.facebook.com/), create an app with the
   WhatsApp product and note the **phone number id**, **access token** and **app secret**.
2. Put them in `.env` and set `SEED_WHATSAPP_PHONE_NUMBER_ID`, then re-run
   `python -m scripts.seed --reset` (or `POST /v1/restaurants/{id}/channels`).
3. Expose the API over HTTPS (for local testing, a tunnel such as ngrok or cloudflared) and
   set the webhook URL to `https://<host>/v1/webhooks/whatsapp` with your
   `WHATSAPP_VERIFY_TOKEN`. Subscribe to the `messages` field.
4. Message your test number. Order status updates outside WhatsApp's 24-hour window need
   approved templates; map them in the restaurant's `settings.whatsapp_templates`
   (for example `{"order_ready": "order_ready", "language": "en_US"}`).

## Enabling the model on Bedrock

The default model is Amazon Nova Micro (`amazon.nova-micro-v1:0`), called through the Bedrock
Converse API. The credentials the app uses need `bedrock:InvokeModel` on that model. The Nova
client translates the app's tool calls to Converse, uses greedy decoding (temperature 0, topK 1)
as AWS recommends for Nova tool calling, caps output at 5,000 tokens, and strips Nova's
`<thinking>` text so customers never see it.

To use Claude instead, set `BEDROCK_MODEL_ID` to a Claude ID:

Enable access to Claude Sonnet 5.5 in the Bedrock console for your account, then make sure the
credentials the app uses can call `bedrock:InvokeModel` on the `us.anthropic.claude-sonnet-5-5`
inference profile. The client sets adaptive thinking with `effort`, uses prompt caching on the
static system prompt, and opts into `drop_block` for preserved-thinking checks so trimming
old history never fails a request. A restaurant can override the model in
`settings.bedrock_model_id` for A/B tests.

## API overview

All admin/staff routes need `X-Admin-Api-Key`. Interactive docs at `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET / POST | `/v1/webhooks/whatsapp` | Meta verification handshake / inbound messages and statuses |
| POST / GET | `/v1/admin/tenants` | Create / list tenants |
| GET / POST | `/v1/restaurants` | List / create restaurants |
| GET / PATCH | `/v1/restaurants/{rid}` | Profile, tax, prep time, persona, settings |
| PUT | `/v1/restaurants/{rid}/hours` | Weekly opening hours |
| POST | `/v1/restaurants/{rid}/pause` | Pause ordering for N minutes |
| GET / POST | `/v1/restaurants/{rid}/channels` | Connected WhatsApp numbers |
| GET | `/v1/restaurants/{rid}/menu` | Full menu tree |
| POST / PATCH / DELETE | `/v1/restaurants/{rid}/menus[/{id}]`, `/menus/{id}/categories`, `/categories/{id}` | Menus and categories |
| POST / GET / PATCH / DELETE | `/v1/restaurants/{rid}/items[/{id}]` | Items with option groups (delete archives) |
| PATCH | `/v1/restaurants/{rid}/items/{id}/availability` | "86" an item |
| GET | `/v1/restaurants/{rid}/orders?status=placed&status=confirmed` | Kitchen board |
| GET | `/v1/restaurants/{rid}/orders/{oid}` | Order detail with items and history |
| POST | `/v1/restaurants/{rid}/orders/{oid}/transitions` | `{"to": "confirmed", "version": 1, "eta_minutes": 20}` |
| GET | `/v1/restaurants/{rid}/conversations?needs_human=true` | Handoff queue |
| GET / POST | `/v1/restaurants/{rid}/conversations/{cid}/messages` | Transcript / reply as staff (pauses AI) |
| POST | `/v1/restaurants/{rid}/conversations/{cid}/resume-ai` | Hand back to the AI |
| GET / POST | `/v1/restaurants/{rid}/print-stations` | Receipt printers (one per tablet) |
| PATCH / DELETE | `/v1/restaurants/{rid}/print-stations/{sid}` | Rename, enable, auto-print, paper width / remove |
| POST | `/v1/restaurants/{rid}/print-stations/{sid}/claim` | Tablet takes its next receipts to print |
| POST | `/v1/restaurants/{rid}/print-jobs/{jid}/result` | Tablet reports printed or failed |
| GET | `/v1/restaurants/{rid}/print-jobs?order_id=` | Print history |
| POST | `/v1/restaurants/{rid}/orders/{oid}/print` | Print the receipt again |
| GET | `/v1/restaurants/{rid}/orders/{oid}/receipt` | Receipt content for an order |

Order states: `placed → confirmed → (preparing) → ready → completed`, plus `rejected` and
`cancelled`. Customers can cancel (through the AI) only before preparing starts.

## Receipt printing

Each tablet with a Bluetooth receipt printer is a **print station**. The server owns the print
queue, so a receipt is not lost when a tablet is asleep or the printer is off.

- When an order is placed, one `new_order` job is created for every station that is enabled and
  has `auto_print` on. It is written in the same transaction as the order, and a unique key per
  order and station means a retried placement never creates a second one.
- The tablet polls `POST /print-stations/{sid}/claim` (`{"limit": 5}`, 1 to 10). It gets the
  oldest pending jobs, each with the full `receipt` (restaurant, order number, local times,
  customer name and phone, items with options and notes, totals, paid or pay at pickup). The
  dashboard turns the receipt into ESC/POS bytes and hands them to the Android app.
- After printing, the tablet calls `POST /print-jobs/{jid}/result` with
  `{"station_id": "...", "ok": true}` or `{"station_id": "...", "ok": false, "error": "..."}`.
  A failure puts the job back in the queue; after 5 failures it is marked `failed`.
- `POST /orders/{oid}/print` queues a `reprint` on one station (`{"station_id": "..."}`) or on
  every enabled station. With no enabled station it answers 409 `NO_PRINT_STATION`.

Delivery is **at least once**: a claim that gets no result within 120 seconds expires and the
job is handed out again. A receipt can therefore print twice (for example if the tablet loses
its connection right after printing), but it does not go missing. Reprints carry
`is_reprint: true` so the receipt can say so. Job states: `pending → claimed → printed`, or
`failed`.

## AI tools

| Tool | What it does |
| --- | --- |
| `get_restaurant_info` | Hours, open now, address, payment and policies |
| `get_menu` | Menu lookup by category |
| `search_menu` | Keyword, dietary tag and price search |
| `get_item_details` | Description, allergens, option groups |
| `get_cart` | Lines and engine-computed totals |
| `add_to_cart` / `update_cart_item` / `remove_from_cart` | Build and modify the order before it is placed |
| `clear_cart` | Empties the cart and voids the pending summary |
| `set_pickup_details` | ASAP or a time today, and the name for the order |
| `review_order` | Shows the itemized summary with Confirm / Edit buttons |
| `place_order` | Creates the order (only after confirmation) |
| `get_order_status` / `cancel_order` | After placement |
| `handoff_to_staff` | Flags the conversation for a human and pauses the AI |

## What is deliberately deferred

Per the architecture doc's MVP cut: SQS FIFO and a separate worker service (the queue is
in-process behind an `InboundQueue` interface), EventBridge (the outbox relay calls the
notification service directly), Redis, Cognito auth (shared admin key for now), the kitchen
dashboard UI and WebSocket stream, rolling conversation summaries, payments, delivery, and
the 100-conversation eval suite. Each has a clear seam in the code.
