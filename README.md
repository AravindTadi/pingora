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
WhatsApp ─▶ Twilio ──webhook──▶ /v1/webhooks/twilio/whatsapp ──▶ inbound queue ──▶ worker
                                 (verify signature, dedupe,        (in-process      │
                                  store, empty TwiML 200)           for the MVP)    ▼
                                                           AI orchestrator ──▶ Claude on Bedrock
                                                                 │  ▲            (tool use)
                                                     tool calls  ▼  │ results
                                              catalog · cart/pricing · order engine
                                                                 │
                                          order events (outbox) ─┴─▶ notifications ──▶ Twilio ─▶ WhatsApp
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
- **Channel-independent core.** WhatsApp reaches the app through a provider adapter that
  produces a neutral `InboundMessage` and renders an `OutboundMessage`. Twilio Programmable
  Messaging (`app/integrations/twilio`) is the default; the Meta Cloud API adapter
  (`app/integrations/whatsapp`) is kept behind the same interface and selected with
  `WHATSAPP_PROVIDER=meta`. Nothing behind the adapter knows which one is in use.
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
  integrations/twilio/    Twilio adapter (default): REST client, webhook parsing, signature check
  integrations/whatsapp/  Meta Cloud API adapter (WHATSAPP_PROVIDER=meta)
  channels/types.py       channel-neutral message types shared by both adapters
  worker/                 inbound queue and message processor
  api/routes/             webhooks, restaurants, menu, orders & conversations, health
alembic/                  migrations (schema + row-level security policies + grants)
scripts/seed.py           sample restaurant: "Maple Street Grill", Austin TX, 37 items
tests/                    pytest suite (runs against real PostgreSQL)
```

## Quick start (Docker)

Requirements: Docker with Compose v2.

```bash
cp .env.example .env          # fill in AWS and Twilio values (see below)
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
| `WHATSAPP_PROVIDER` | no | `twilio` | `twilio` or `meta`. Only the selected provider's webhook routes are served. |
| `WHATSAPP_SEND_ENABLED` | no | `true` | `false` logs outbound messages instead of sending them. |
| `TWILIO_ACCOUNT_SID` | yes | | Account SID (`AC` + 32 hex characters). Until it is a real SID nothing is sent. |
| `TWILIO_AUTH_TOKEN` | yes | | Auth token: authenticates sends and verifies `X-Twilio-Signature`. |
| `TWILIO_WEBHOOK_URL` | behind a proxy | request URL | The exact public inbound URL configured in Twilio, `https://<host>/v1/webhooks/twilio/whatsapp`. |
| `TWILIO_STATUS_CALLBACK_URL` | for delivery reports | | The exact public status URL, `https://<host>/v1/webhooks/twilio/status`. Sent as `StatusCallback` with every message. |
| `TWILIO_VERIFY_SIGNATURE` | no | `true` | Must stay `true` in production (the app refuses to start otherwise). |
| `TWILIO_CONNECTIVITY_TEST_REPLY` | no | | Connectivity test: answer every inbound message with this text and store nothing. |
| `SEED_TWILIO_WHATSAPP_NUMBER` | for seed | `whatsapp:+14155238886` | The Twilio sender linked to the sample restaurant. Default is the shared Sandbox number. |
| `SEED_STAFF_ALERT_WHATSAPP` | no | | Comma-separated numbers that get new-order alerts. |
| `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_API_VERSION`, `SEED_WHATSAPP_PHONE_NUMBER_ID` | only with `meta` | | Meta Cloud API credentials and the phone number id. |
| `LOG_LEVEL`, `LOG_JSON` | no | `INFO`, `false` | Logging. Use JSON in deployed environments. |

## Connecting WhatsApp (Twilio)

Development uses the Twilio WhatsApp Sandbox: one shared number, `+1 415 523 8886`, that
only reaches people who have joined your Sandbox.

1. Create a Twilio account and open **Messaging > Try it out > Send a WhatsApp message** in
   the [Twilio Console](https://console.twilio.com/) to activate the Sandbox.
2. Put the **Account SID** and **Auth Token** (Console > Account Info) in `.env` as
   `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN`.
3. Expose the API over HTTPS, for example `ngrok http 8000`.
4. In the Sandbox settings set **When a message comes in** to
   `https://<host>/v1/webhooks/twilio/whatsapp` and **Status callback URL** to
   `https://<host>/v1/webhooks/twilio/status`, both `POST`. Put the same two URLs in `.env`
   as `TWILIO_WEBHOOK_URL` and `TWILIO_STATUS_CALLBACK_URL`. Twilio signs each request with
   the URL it called, so they must match character for character.
5. Link the Sandbox number to the restaurant. `python -m scripts.seed` does this for the
   sample restaurant (also when it already exists); for any other restaurant call
   `POST /v1/restaurants/{id}/channels` with `{"external_id": "whatsapp:+14155238886"}`.
6. From each test phone, send `join <your sandbox code>` to the Sandbox number. Then message
   it normally.

**Check the connection first.** Set `TWILIO_CONNECTIVITY_TEST_REPLY=Pingora is connected`,
restart, and send any message: the reply comes straight back from the webhook as TwiML, which
proves the tunnel, the URL and the signature check without involving the database, the model or
outbound credentials. Clear the variable again to take orders; from then on every reply goes
out through Twilio's REST API.

How the adapter behaves:

- **Signatures.** Every request is checked with Twilio's own validator
  (`twilio.request_validator`) and must carry your Account SID. A failed check answers 403
  and logs `twilio.signature_invalid` with the URL it validated against. Until real
  credentials replace the placeholders, every Twilio webhook is rejected and nothing is sent.
- **Duplicates.** A message is stored once per `MessageSid`; a redelivered webhook is
  acknowledged and ignored.
- **Replies.** Free-form text inside WhatsApp's 24-hour customer service window. A reply
  longer than Twilio's 1,600-character limit is sent as several messages, split at line
  breaks. Confirm / Edit are shown as "Reply 'Confirm order'" hints, and typing that (or a
  plain yes) confirms the order.
- **Outside the 24-hour window** WhatsApp only accepts approved templates. Map each status to
  the template's Twilio Content SID in the restaurant's `settings.whatsapp_templates`, for
  example `{"order_ready": "HXxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"}`. The order number is passed as
  variable `{{1}}`. Without a mapping the update is skipped and logged.
- **Delivery reports** update `message.delivery_status` and only ever move it forward
  (`sent` → `delivered` → `read`), because Twilio does not guarantee their order. A report
  that arrives before the sent message is saved is dropped, so a status can lag one step.
- **Senders without a phone number** (WhatsApp usernames) are acknowledged and skipped with a
  `twilio.unsupported_address` warning: customers are keyed by phone number for now.

Sandbox limits to expect: each tester must join, and rejoin after three days; the Sandbox
sends at most one message every three seconds; custom templates are not available. Staff
alert numbers (`SEED_STAFF_ALERT_WHATSAPP`) must have joined the Sandbox too.

Production needs a registered WhatsApp sender in place of the Sandbox number (connect it with
`POST /v1/restaurants/{id}/channels`), approved templates, and one Twilio account for all
senders: per-restaurant subaccounts and credentials are not implemented yet.

### Using the Meta Cloud API instead

Set `WHATSAPP_PROVIDER=meta`, fill in `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET` and
`WHATSAPP_VERIFY_TOKEN`, connect the restaurant to its **phone number id**
(`SEED_WHATSAPP_PHONE_NUMBER_ID`, or `POST /v1/restaurants/{id}/channels`), and point the Meta
webhook at `https://<host>/v1/webhooks/whatsapp` with the `messages` field subscribed. Templates
in `settings.whatsapp_templates` are then Meta template names, with `"language": "en_US"`.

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
| POST | `/v1/webhooks/twilio/whatsapp` | Twilio: inbound WhatsApp messages (answers with TwiML) |
| POST | `/v1/webhooks/twilio/status` | Twilio: delivery reports for the messages we send |
| GET / POST | `/v1/webhooks/whatsapp` | Meta (`WHATSAPP_PROVIDER=meta` only): verification handshake / inbound messages and statuses |
| POST / GET | `/v1/admin/tenants` | Create / list tenants |
| GET / POST | `/v1/restaurants` | List / create restaurants |
| GET / PATCH | `/v1/restaurants/{rid}` | Profile, tax, prep time, persona, settings |
| PUT | `/v1/restaurants/{rid}/hours` | Weekly opening hours |
| POST | `/v1/restaurants/{rid}/pause` | Pause ordering for N minutes |
| GET / POST | `/v1/restaurants/{rid}/channels` | Connected WhatsApp numbers |
| GET | `/v1/restaurants/{rid}/menu` | Full menu tree |
| POST / PATCH / DELETE | `/v1/restaurants/{rid}/menus[/{id}]`, `/menus/{id}/categories`, `/categories/{id}` | Menus and categories. DELETE answers 409 (`MENU_NOT_EMPTY` / `CATEGORY_NOT_EMPTY`) while any item, archived or not, is still inside: move the items out first |
| POST / GET / PATCH / DELETE | `/v1/restaurants/{rid}/items[/{id}]` | Items with option groups (delete archives). PATCH with `option_groups` sends the full list: groups and options are matched by `id`, else by name, and keep their ids, so open carts stay valid |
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
