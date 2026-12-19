# Restaurant Ordering Platform

AI-powered ordering for restaurants over WhatsApp. Customers chat in plain language; Claude
(on Amazon Bedrock) helps them browse the menu, build a pickup order and place it; the kitchen
accepts and updates the order; customers get status messages on WhatsApp.

**Scope:** pickup only, pay at the counter, WhatsApp channel, US region. The platform is
multi-tenant: every row carries `tenant_id`, enforced by Postgres row-level security; each
restaurant business can have its own WhatsApp number on its own Twilio subaccount, with its
own credentials; and each has its own API keys with roles. See
[One Twilio subaccount per restaurant business](#one-twilio-subaccount-per-restaurant-business)
for what is verified and what still needs a live run.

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
  depend on the model calling `review_order`. It can be confirmed only after it has been
  sent: a failed send, or a summary prepared in the same turn, places nothing. If the model
  fails after changing the order, the engine reports the change itself. A confirmation is a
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
    access.py             principals, roles, permissions and tenant API keys
    onboarding.py         connecting a restaurant's WhatsApp number (provider-neutral)
    pos_connections.py    Clover: connect (OAuth), settings, disconnect, audit
    pos_menu.py           Clover: catalog snapshots and the menu mirror
    pos_orders.py         Clover: order routing, create/verify/print operations, reconciliation
  ai/
    llm.py                LLM interface, Claude client (Anthropic SDK) and the model router
    nova.py               Amazon Nova client (Bedrock Converse API)
    prompts.py            system prompt and per-turn context
    tools.py              tool definitions + executor
    orchestrator.py       the bounded agent loop, guardrails and rendering
    guardrails.py         price grounding check
    safety.py             PII masking, content moderation, customer-text wrapping
    fake_llm.py           scripted/echo models for tests and offline runs
  integrations/twilio/    Twilio adapter (default): REST client, webhook parsing, signature check,
                          per-sender credentials, and (separately) subaccount provisioning
  integrations/secrets.py secret store for per-restaurant credentials (AWS Secrets Manager)
  integrations/whatsapp/  Meta Cloud API adapter (WHATSAPP_PROVIDER=meta)
  integrations/pos/       POS providers: a neutral contract and the Clover adapter (off by default)
  channels/types.py       channel-neutral message types shared by both adapters
  worker/                 inbound queue and message processor; the POS worker (Clover)
  api/routes/             webhooks, restaurants, menu, orders & conversations, API keys, health, clover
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
| `ADMIN_API_KEY` | yes | `change-me` | The platform operator's key, sent as `X-Admin-Api-Key`. Restaurants use their own API keys (see [Access control](#access-control)). |
| `LLM_PROVIDER` | no | `bedrock` | `fake` runs without AWS (echo replies). |
| `AWS_REGION` | yes | `us-east-1` | Bedrock region. |
| `AWS_PROFILE` / `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | one of | | Standard AWS credential chain; on ECS use the task role. |
| `BEDROCK_MODEL_ID` | no | `amazon.nova-micro-v1:0` | Bedrock model or inference profile. `amazon.nova-*` IDs use the Converse API; Claude IDs (e.g. `us.anthropic.claude-sonnet-5-5`) use the Messages API. |
| `BEDROCK_EFFORT` | no | `low` | Claude 5.x effort level (`low` to `max`); ignored for Nova and older Claude models. |
| `BEDROCK_MAX_TOKENS` | no | `8000` | Output cap per model call. |
| `WHATSAPP_PROVIDER` | no | `twilio` | `twilio` or `meta`. Only the selected provider's webhook routes are served. |
| `WHATSAPP_SEND_ENABLED` | no | `true` | `false` logs outbound messages instead of sending them. |
| `TWILIO_ACCOUNT_SID` | yes | | The platform's own (parent) Account SID (`AC` + 32 hex characters): the Sandbox, and the account that creates subaccounts. Until it is a real SID nothing is sent from it. |
| `TWILIO_AUTH_TOKEN` | yes | | The platform account's auth token. A restaurant's subaccount token is never set here: it is read from the secret store. |
| `SECRETS_NAME_PREFIX` | no | `pingora` | New subaccount secrets are named `<prefix>/tenants/<tenant id>/twilio` in AWS Secrets Manager. |
| `CREDENTIALS_CACHE_SECONDS` | no | `300` | How long a subaccount's credentials stay in memory before they are read again. |
| `TWILIO_WEBHOOK_URL` | behind a proxy | request URL | The exact public inbound URL configured in Twilio, `https://<host>/v1/webhooks/twilio/whatsapp`. |
| `TWILIO_STATUS_CALLBACK_URL` | for delivery reports | | The exact public status URL, `https://<host>/v1/webhooks/twilio/status`. Sent as `StatusCallback` with every message. |
| `TWILIO_VERIFY_SIGNATURE` | no | `true` | Must stay `true` in production (the app refuses to start otherwise). |
| `TWILIO_CONNECTIVITY_TEST_REPLY` | no | | Connectivity test: answer every inbound message with this text and store nothing. |
| `SEED_TWILIO_WHATSAPP_NUMBER` | for seed | `whatsapp:+14155238886` | The Twilio sender linked to the sample restaurant. Default is the shared Sandbox number. |
| `SEED_STAFF_ALERT_WHATSAPP` | no | | Comma-separated numbers that get new-order alerts. |
| `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_API_VERSION`, `SEED_WHATSAPP_PHONE_NUMBER_ID` | only with `meta` | | Meta Cloud API credentials and the phone number id. |
| `CLOVER_ENABLED` and the other `CLOVER_*` variables | no | off | The Clover POS integration. Everything is off by default; see [Clover POS](#clover-pos-optional-off-by-default) and [docs/clover-integration.md](docs/clover-integration.md). |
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

Production needs a registered WhatsApp sender in place of the Sandbox number and approved
templates. Each restaurant gets its own sender on its own Twilio subaccount, described next.

### One Twilio subaccount per restaurant business

Pingora's Twilio account is the parent. Each tenant (restaurant business) gets one
subaccount, which Twilio maps to that business's WhatsApp Business Account, and each of its
numbers is a WhatsApp sender inside that subaccount. This follows Twilio's
[Tech Provider integration guide](https://www.twilio.com/docs/whatsapp/isv/tech-provider-program/integration-guide).

A `channel_account` row describes one sender:

| Column | Meaning |
| --- | --- |
| `external_id` | The sender's number, digits only. |
| `provider_account_sid` | The Twilio subaccount that owns the sender. Empty = the platform account (the Sandbox, and every row from before subaccounts). |
| `credentials_secret_arn` | An AWS Secrets Manager ARN for that subaccount's credentials, `{"account_sid": "AC...", "auth_token": "..."}`. Never the credentials themselves. |
| `provider_metadata` | What onboarding learned: `waba_id`, `sender_sid`, `sender_status`. |
| `status` | `active`, `pending` (subaccount exists, sender not registered yet) or `disabled`. Only `active` senders receive messages. |

What the code guarantees:

- **Inbound is routed by `AccountSid` + `To`.** The sender in `To` (`From` on a delivery
  report) selects the channel account, the request's `AccountSid` must be the account that
  owns it, and `X-Twilio-Signature` must verify with that account's own auth token. A
  valid signature from any other account, the platform's included, is answered with 403.
- **Outbound uses the same credentials.** A reply goes to
  `/2010-04-01/Accounts/<subaccount SID>/Messages.json` with the subaccount's SID and auth
  token. A subaccount sender never falls back to the platform credentials: if its secret
  cannot be read the message is recorded as failed.
- **A subaccount serves one tenant.** A database trigger refuses a `provider_account_sid`
  or a `credentials_secret_arn` that another tenant already uses.
- **Failing closed.** If the secret store is down, or the secret is for a different account
  than the row says, webhooks for that sender get 503 and nothing is stored.
- **Token rotation.** Credentials are cached for `CREDENTIALS_CACHE_SECONDS`. A signature
  that fails triggers one fresh read (at most every 30 seconds per secret), so a rotated
  token starts working without a restart.
- **The Sandbox keeps working unchanged**: its row has no `provider_account_sid`, so it uses
  `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` as before.

The code is split so that messaging knows nothing about onboarding:

| Module | Job |
| --- | --- |
| `app/integrations/twilio/client.py`, `webhook.py` | The messaging adapter: send, parse, verify. |
| `app/integrations/twilio/credentials.py` | Which credentials belong to which sender (secret store + cache). |
| `app/integrations/secrets.py` | The secret store: AWS Secrets Manager, or `env:NAME` outside production. |
| `app/integrations/twilio/provisioning.py` | Twilio account provisioning: create a subaccount, register a sender. |
| `app/services/onboarding.py` | Provider-neutral onboarding. `WhatsAppOnboarding` is the interface; `TwilioSubaccountOnboarding` implements it. Its input is what Meta Embedded Signup returns (WABA id + number), so the Embedded Signup front end, or a direct Meta Cloud API implementation, plugs in here. |

Two ways to connect a restaurant's number, both for the platform operator only:

```bash
# 1. By hand: the subaccount and sender already exist and the credentials are in Secrets Manager.
curl -X POST http://localhost:8000/v1/restaurants/$RID/channels -H "X-Admin-Api-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"external_id": "+15125550142", "provider_account_sid": "ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
       "credentials_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:pingora/tenants/<id>/twilio-AbCdEf"}'

# 2. Provisioned: creates the tenant's subaccount if needed, stores its credentials, registers the sender.
curl -X POST http://localhost:8000/v1/restaurants/$RID/channels/whatsapp/onboard -H "X-Admin-Api-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"phone_number": "+15125550142", "waba_id": "104857600001", "display_name": "Maple Street Grill"}'
```

The second call is safe to repeat: after a failure the number stays `pending` and the next
call continues with the same subaccount. The app's AWS role needs
`secretsmanager:GetSecretValue` on `<prefix>/tenants/*`, plus `CreateSecret` and
`PutSecretValue` for provisioning.

#### What is verified, and what is not

| | Status |
| --- | --- |
| Account-specific signature validation, `AccountSid` + `To` routing, per-tenant deduplication, delivery reports, outbound with subaccount credentials, the single-tenant trigger, row-level security, API keys and roles | **Implemented and covered by the test suite** against a real PostgreSQL (`tests/test_twilio_subaccounts.py`, `tests/test_access.py`). |
| Twilio's REST API (Messages, Accounts, Senders) | **Mocked** in tests with an HTTP mock transport. Webhook signatures are produced by Twilio's own SDK validator, not by Twilio. |
| AWS Secrets Manager | **Mocked**: an in-memory store in tests, and a stubbed boto3 client for `AwsSecretsManagerStore`. |
| Subaccount creation and sender registration (`/channels/whatsapp/onboard`) | **Implemented to Twilio's documented API, mocked, never run against Twilio.** It needs an approved Tech Provider setup first. |
| Anything with a real Twilio subaccount, a real WhatsApp sender or real AWS | **Not live-tested.** Only the Sandbox on the platform account was ever exercised live, before this change. |

Still required before production:

1. Meta and Twilio approvals from the integration guide: Meta business verification, a Meta
   app with App Review and Access Verification, Tech Provider onboarding, and the Twilio
   Partner Solution (which gives the Partner Solution ID and Embedded Signup Configuration ID).
2. The Embedded Signup front end (Facebook Login for Business) that produces the `waba_id`
   and phone number, and the OTP step for numbers that need verification.
3. A live end-to-end run with one real subaccount and sender, including a sender going from
   `CREATING` to `ONLINE` (the stored `sender_status` is not refreshed yet).
4. Approved message templates per subaccount: Content SIDs belong to the account that
   created them.
5. Operations for a subaccount's life cycle: suspend and close, auth-token rotation as a
   procedure, and cleaning up a subaccount whose credentials could not be stored (the SID is
   logged as `onboarding.orphan_subaccount`).
6. Twilio webhook shared keys (`X-Twilio-Webhooks-Signature-Settings`, HMAC-SHA256) are not
   supported; requests must be signed with the account auth token.
7. Sign-in for people. API keys cover services, tablets and scripts; a dashboard needs user
   accounts (SSO or JWT) that resolve to the same `Principal`.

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

Admin and staff routes need the platform key (`X-Admin-Api-Key`) or a tenant API key
(`Authorization: Bearer ...`); see [Access control](#access-control). Interactive docs at `/docs`.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/v1/webhooks/twilio/whatsapp` | Twilio: inbound WhatsApp messages (answers with TwiML) |
| POST | `/v1/webhooks/twilio/status` | Twilio: delivery reports for the messages we send |
| GET / POST | `/v1/webhooks/whatsapp` | Meta (`WHATSAPP_PROVIDER=meta` only): verification handshake / inbound messages and statuses |
| POST / GET | `/v1/admin/tenants` | Create / list tenants (platform only) |
| GET / POST | `/v1/restaurants` | List (a tenant key sees its own) / create (platform only) |
| GET / PATCH | `/v1/restaurants/{rid}` | Profile, tax, prep time, persona, settings |
| PUT | `/v1/restaurants/{rid}/hours` | Weekly opening hours |
| POST | `/v1/restaurants/{rid}/pause` | Pause ordering for N minutes |
| GET / POST | `/v1/restaurants/{rid}/channels` | Connected WhatsApp numbers / connect an existing sender (platform only) |
| POST | `/v1/restaurants/{rid}/channels/whatsapp/onboard` | Provision a Twilio subaccount and WhatsApp sender (platform only) |
| POST / GET | `/v1/tenants/{tid}/api-keys` | Create (token shown once) / list a tenant's API keys |
| DELETE | `/v1/tenants/{tid}/api-keys/{kid}` | Revoke a key |
| GET | `/v1/auth/whoami` | The caller's tenant, role and permissions |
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
| GET / POST / PATCH | `/v1/restaurants/{rid}/integrations/clover[/connect, /settings, /sync, /menu, /order-types, /disconnect]` | Clover connection (only with `CLOVER_ENABLED`); see [docs/clover-integration.md](docs/clover-integration.md) |
| GET / POST | `/v1/restaurants/{rid}/orders/{oid}/pos[/reconcile, /reprint, /resolve]` | Where an order stands in Clover; staff actions on it |
| POST | `/v1/webhooks/clover` | Clover: "something changed" notifications (authenticated with `X-Clover-Auth`) |

Order states: `placed → confirmed → (preparing) → ready → completed`, plus `rejected` and
`cancelled`. Customers can cancel (through the AI) only before preparing starts.

## Access control

Two kinds of caller:

- **The platform operator** sends `X-Admin-Api-Key: $ADMIN_API_KEY`. It reaches every
  tenant and is the only one that creates tenants and restaurants and connects WhatsApp
  senders, because those steps bind provider credentials to a tenant.
- **A tenant API key** is sent as `Authorization: Bearer pgr_...`. It belongs to one tenant,
  has one role, and can be limited to one restaurant (a kitchen tablet, for example).

| Role | Can do |
| --- | --- |
| `staff` | Read the restaurant and menu, "86" an item, work orders, read and answer conversations, claim and report print jobs. |
| `manager` | Everything `staff` can, plus the menu, hours, pause, restaurant settings, print stations, and seeing the connected numbers and the POS connection. |
| `owner` | Everything `manager` can, plus the tenant's API keys (not with a key limited to one restaurant) and connecting, configuring or disconnecting a POS. |

```bash
# The operator creates a tenant's first owner key. The token is shown once; only a hash is stored.
curl -X POST http://localhost:8000/v1/tenants/$TENANT_ID/api-keys -H "X-Admin-Api-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" -d '{"name": "Owner", "role": "owner"}'
# The owner creates a key for the kitchen tablet of one restaurant.
curl -X POST http://localhost:8000/v1/tenants/$TENANT_ID/api-keys -H "Authorization: Bearer $OWNER_KEY" \
  -H "Content-Type: application/json" -d '{"name": "Kitchen tablet", "role": "staff", "restaurant_id": "'$RID'"}'
```

A restaurant of another tenant answers 404, exactly like one that does not exist; a missing
permission answers 403. Keys can expire (`expires_at`) and be revoked, and stop working when
their tenant is suspended. The `api_key` table is under row-level security: a key names its
tenant, so it is looked up inside that tenant and cannot match another tenant's row. Each
route's permission is set in `app/api/deps.py`; the role table is in `app/services/access.py`.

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

## Clover POS (optional, off by default)

A restaurant that uses Clover can have its chat orders created in its own Clover account
instead of printed through a print station: the menu is read from Clover, tax and total come
from Clover, the order is created there once (unpaid, pay at pickup), read back and compared
with what the customer confirmed, and Clover is asked to print it. An order goes one way or
the other, never both, and restaurants that are not connected are unaffected.

It is switched on in stages (`CLOVER_ENABLED`, then `CLOVER_QUOTE_ENABLED`,
`CLOVER_CREATE_ORDERS_ENABLED`, `CLOVER_PRINT_ENABLED`), each also needing the owner's
per-restaurant setting. The integration is tested against a fake Clover only; the points that
need proof in a Clover sandbox before any merchant uses it, the setup steps, the API and the
runbook are in [docs/clover-integration.md](docs/clover-integration.md).

## What is deliberately deferred

Per the architecture doc's MVP cut: SQS FIFO and a separate worker service (the queue is
in-process behind an `InboundQueue` interface), EventBridge (the outbox relay calls the
notification service directly), Redis, sign-in for people (API keys with roles for now), the kitchen
dashboard UI and WebSocket stream, rolling conversation summaries, payments, delivery, and
the 100-conversation eval suite. Each has a clear seam in the code.
