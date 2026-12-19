# Clover POS integration

Pingora can send a restaurant's WhatsApp pickup orders into the restaurant's own Clover
account: the menu is read from Clover, the order is created there unpaid, and Clover is asked
to print the ticket. The standalone path (print stations and the Android tablet) is unchanged
and stays the default for every restaurant that is not connected.

**Status: built and tested against a fake Clover only.** No request has been sent to Clover,
sandbox or production, and no sandbox credentials were used. Every Clover feature flag is off
by default. The points Clover's documentation leaves open are listed under
[What still needs sandbox proof](#what-still-needs-sandbox-proof); they are release gates, not
details.

## What it does

| Stage | What happens | Switch |
| --- | --- | --- |
| Connect | Owner approves the app in their own Clover account (OAuth v2, expiring tokens). Tokens go to the secret store, never the database. | `CLOVER_ENABLED` |
| Menu | Categories, items, modifier groups and order types are read from Clover (read only) and, if the owner asks, mirrored into the Pingora menu. | connection setting `menu_mirror` |
| Quote | Tax and total shown to the customer come from Clover's atomic checkout. If Clover cannot price the cart, the cart cannot be ordered. | `CLOVER_QUOTE_ENABLED` |
| Create | A confirmed order is created in Clover once, unpaid, with all items and modifiers in one request (`atomic_order/orders`). | `CLOVER_CREATE_ORDERS_ENABLED` + setting `create_orders` + connection `active` |
| Verify | The order is read back and compared with what the customer confirmed (items, modifiers, currency, total, open and unpaid, visible). A mismatch holds the order for a person. | always |
| Print | One `print_event` per verified order. "Printed" is only recorded when Clover marks every line item printed. | `CLOVER_PRINT_ENABLED` + setting `auto_print` |
| Reconcile | Webhooks and a timer trigger fresh reads of orders and the menu. A notification's content is never used. | always |

Pingora never calls a Clover payment API and never marks an order paid. `provider_payment_state`
is whatever Clover reported at the last read.

### Rules the code holds to

- **A create or a print is sent at most once per operation.** A timeout, a 5xx, an unreadable
  answer or a crash after the "about to send" mark is an *unknown outcome*: the order is looked
  up in Clover by its marker (the order title, `PG<order number>-<8 hex>`), never sent again.
  Exactly one match is linked; none or several goes to a person.
- Only a clean refusal with nothing executed (429, connection never opened, 401/403) is queued
  again automatically.
- Right before the create, Clover's total is asked for once more. If it is no longer the amount
  the customer confirmed, nothing is sent (`PRICE_CHANGED`).
- Only ids, a title and notes go to Clover. Prices, names and tax are Clover's own.
- One merchant is connected to one restaurant at a time, across all tenants.
- Sandbox and production cannot be mixed: hosts are fixed per `CLOVER_ENV`, a connection row
  carries its environment, and `CLOVER_ENV=production` is refused unless `ENVIRONMENT=production`.

## Setup

### 1. Clover developer account (you do this; no credentials in chat or in git)

1. Create a developer account at <https://www.clover.com/global-developer-home> and switch to
   the **sandbox**.
2. Create a **private web app** (North America / United States) with these permissions and no
   others: read merchant, read inventory, read orders, write orders.
3. In the app's REST configuration set
   - Site URL / alternate launch path: `https://<host>/v1/integrations/clover/launch`
   - Redirect (callback) URL: `https://<host>/v1/integrations/clover/oauth/callback`
4. Create a test merchant with a few items, modifier groups and a pickup **order type**, and
   install the app on it.
5. Put the app id and secret into your untracked `.env` (see below). The app secret and tokens
   must never be pasted into a chat, a ticket or a commit.

### 2. Configuration

Add to `.env` (all of this is also in `.env.example`):

```dotenv
CLOVER_ENABLED=true
CLOVER_ENV=sandbox
CLOVER_CLIENT_ID=<app id>
CLOVER_CLIENT_SECRET=<app secret>
CLOVER_REDIRECT_URI=https://<host>/v1/integrations/clover/oauth/callback
CLOVER_WEBHOOK_AUTH_CODE=<the "Clover Auth Code" shown after webhook verification>
# Leave these off until the stage before them is proven in the sandbox:
CLOVER_QUOTE_ENABLED=false
CLOVER_CREATE_ORDERS_ENABLED=false
CLOVER_PRINT_ENABLED=false
```

The app refuses to start on an unsafe combination: a host that does not belong to `CLOVER_ENV`,
a redirect URI that is not https (http is accepted for `localhost` in the sandbox only) or does
not end in the callback path, the sandbox test token with `CLOVER_ENV=production`, webhook
setup mode in production, or production Clover from a non-production deployment.

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLOVER_ENABLED` | `false` | Master switch. Off: every Clover route answers 404, nothing is polled, orders are standalone. |
| `CLOVER_ENV` | `sandbox` | `sandbox` or `production`. Selects Clover's hosts. |
| `CLOVER_API_BASE_URL`, `CLOVER_AUTHORIZE_BASE_URL` | empty | Leave empty. A value is accepted only if it equals Clover's host for `CLOVER_ENV`. |
| `CLOVER_CLIENT_ID`, `CLOVER_CLIENT_SECRET` | empty | The Clover app id and secret. |
| `CLOVER_REDIRECT_URI` | empty | The exact callback registered in Clover. |
| `CLOVER_ADMIN_RETURN_URL` | empty | Where the owner's browser lands after connecting (`?clover=connected` or `?clover=error&reason=...`). Empty: a plain text page. |
| `CLOVER_WEBHOOK_AUTH_CODE` | empty | Compared with the `X-Clover-Auth` header. Empty: every notification is refused. |
| `CLOVER_WEBHOOK_SETUP_MODE` | `false` | Only while verifying the webhook URL (see below). Refused in production. |
| `CLOVER_QUOTE_ENABLED` | `false` | Take tax and total from Clover's atomic checkout. |
| `CLOVER_CREATE_ORDERS_ENABLED` | `false` | Create orders in Clover. |
| `CLOVER_PRINT_ENABLED` | `false` | Ask Clover to print. |
| `CLOVER_MENU_SYNC_INTERVAL_MINUTES` | `30` | Timer-based menu refresh for mirrored menus (webhooks are the fast path). |
| `CLOVER_HTTP_TIMEOUT_MS`, `CLOVER_USER_AGENT`, `CLOVER_TOKEN_REFRESH_SKEW_SECONDS`, `CLOVER_OAUTH_ATTEMPT_TTL_MINUTES`, `CLOVER_WORKER_POLL_SECONDS` | `10000`, `Pingora/1.0`, `300`, `10`, `2.0` | Tuning. |
| `CLOVER_SANDBOX_TEST_MERCHANT_ID`, `CLOVER_SANDBOX_TEST_ACCESS_TOKEN` | empty | Sandbox only, optional: connect the test merchant with its test API token before OAuth is set up. |

### 3. Database

```bash
alembic upgrade head
```

Migration `0004` adds seven tables (`pos_connection`, `pos_oauth_attempt`,
`pos_catalog_snapshot`, `pos_menu_link`, `pos_order_link`, `pos_operation`, `pos_audit_log`) and
changes no existing table or column, so an application that is not upgraded yet keeps working
against the migrated database. `alembic downgrade 0003` drops the seven tables and with them
all Clover state (connections, menu mapping, order links, audit). It does not touch orders or
the mirrored menu rows, and it leaves the stored token secrets in the secret store: disconnect
restaurants first if those should be erased.

### 4. Webhook

1. Set `CLOVER_WEBHOOK_SETUP_MODE=true` (not possible in production) and restart.
2. In the Clover developer dashboard enter `https://<host>/v1/webhooks/clover` and send the
   verification request.
3. Read the code: `GET /v1/admin/integrations/clover/webhook-verification` (platform key),
   paste it into the dashboard, and copy the **Clover Auth Code** it then shows into
   `CLOVER_WEBHOOK_AUTH_CODE`.
4. Set `CLOVER_WEBHOOK_SETUP_MODE=false`, restart, and subscribe to Orders, Inventory and
   Apps/Merchants.

### 5. Connect a restaurant

All routes are under `/v1/restaurants/{rid}`. Connecting, configuring and disconnecting need an
**owner** key (or the platform key); reading status needs **manager**.

```bash
# 1. Start. Open authorize_url in the owner's browser within 10 minutes; it works once.
curl -X POST $BASE/integrations/clover/connect -H "Authorization: Bearer $OWNER_KEY"
#    (sandbox shortcut, platform key only:  POST $BASE/integrations/clover/connect/sandbox-token)

# 2. Read the menu from Clover (read only) and look at what was left out and why.
curl -X POST $BASE/integrations/clover/sync -H "Authorization: Bearer $OWNER_KEY"
curl $BASE/integrations/clover/menu -H "Authorization: Bearer $OWNER_KEY"

# 3. Choose the order type chat orders are filed under, and mirror the menu.
curl $BASE/integrations/clover/order-types -H "Authorization: Bearer $OWNER_KEY"
curl -X PATCH $BASE/integrations/clover/settings -H "Authorization: Bearer $OWNER_KEY" \
     -H 'content-type: application/json' -d '{"order_type_id": "<id>", "menu_mirror": true}'

# 4. Route orders to Clover and activate.
curl -X PATCH $BASE/integrations/clover/settings -H "Authorization: Bearer $OWNER_KEY" \
     -H 'content-type: application/json' -d '{"create_orders": true, "active": true}'
```

`GET $BASE/integrations/clover` shows the status, what is still missing (`missing_setup`) and the
platform flags. It never contains a token.

## API

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| GET | `/integrations/clover` | `integrations:read` | Connection status and health |
| POST | `/integrations/clover/connect` | `integrations:manage` | Start OAuth; returns the link to open |
| POST | `/integrations/clover/connect/sandbox-token` | platform | Sandbox: connect with the test token |
| PATCH | `/integrations/clover/settings` | `integrations:manage` | `order_type_id`, `menu_mirror`, `create_orders`, `auto_print`, `active` |
| GET | `/integrations/clover/order-types` | `integrations:read` | The merchant's order types, read live |
| POST | `/integrations/clover/sync` | `integrations:manage` | Read the catalog now |
| GET | `/integrations/clover/menu` | `integrations:read` | Snapshot version, issues, unlinked items |
| PUT | `/integrations/clover/menu/links` | `integrations:manage` | Declare an existing item to be a Clover item |
| POST | `/integrations/clover/disconnect` | `integrations:manage` | Erase tokens, stop routing |
| GET | `/orders/{oid}/pos` | `orders:read` | Where the order stands in Clover, with its operations |
| POST | `/orders/{oid}/pos/reconcile` | `orders:write` | Read the order from Clover again (never resends) |
| POST | `/orders/{oid}/pos/reprint` | `printing:operate` | Ask Clover to print again; needs a `reason`, audited |
| POST | `/orders/{oid}/pos/resolve` | `integrations:manage` | `attach` a Clover order found by hand, `requeue` after confirming it is not in Clover, or `dismiss` |

Not under a restaurant: `GET /v1/integrations/clover/oauth/start` and `/oauth/callback` (the
owner's browser), `GET /v1/integrations/clover/launch` (opened from inside Clover; links
nothing), `POST /v1/webhooks/clover`, `GET /v1/admin/integrations/clover/webhook-verification`.

## When an order needs a person

`action_required` on `GET /orders/{oid}/pos` is set, and the restaurant's
`staff_alert_whatsapp` numbers get "CHECK ORDER #N ... (<code>)".

| Code | Meaning | What to do |
| --- | --- | --- |
| `CREATE_OUTCOME_UNKNOWN` | The create may have happened; no order with the marker was found. | Look in Clover Orders. Found: `resolve` with `attach`. Not there: `resolve` with `requeue` and `confirm_not_in_pos: true`. |
| `MULTIPLE_PROVIDER_ORDERS` | More than one Clover order carries the marker. | Check Clover, void the extra there, `attach` the right one. |
| `PRICE_CHANGED` | Clover's total changed after the customer confirmed. Nothing was sent. | Contact the customer; a new order is a new confirmation. |
| `REJECTED`, `NOT_FOUND`, ... | Clover refused the order. Nothing was created. | Fix the cause in Clover (for example an item removed), then re-enter or `requeue`. |
| `TOTAL_MISMATCH`, `ITEMS_MISMATCH`, `MODIFIERS_MISMATCH`, `MODIFIERS_UNVERIFIED`, `CURRENCY_MISMATCH`, `UNEXPECTED_PAYMENT_STATE`, `ORDER_HIDDEN`, `ORDER_UNREADABLE` | The order in Clover is not what was confirmed, or could not be checked. Not printed. | Correct it in Clover; `reprint` once it is right, or `dismiss`. |
| `PRINT_FAILED`, `PRINT_UNCONFIRMED`, `PARTIAL_PRINT` | Clover did not report the ticket printed. Nothing is fired again automatically. | Check the printer and the ticket, then `reprint` if needed. |
| `REAUTH_REQUIRED`, `FORBIDDEN` | The authorization no longer works (app removed, permission changed). Orders wait, unsent. | The owner connects again (`connect`). |
| `CONNECTION_DISCONNECTED` | The restaurant disconnected while the order was unsettled. | Check Clover by hand. |
| `PROVIDER_ORDER_MISSING` | The linked Clover order no longer exists. | Check Clover. |

Kill switches, fastest first: `PATCH settings {"create_orders": false}` (one restaurant, next
order is standalone), `{"active": false}`, `CLOVER_CREATE_ORDERS_ENABLED=false` /
`CLOVER_PRINT_ENABLED=false` (everyone; queued operations wait, nothing is dropped),
`CLOVER_ENABLED=false`.

## What is verified, and what is not

**Verified by the test suite** (unit tests plus tests against real PostgreSQL with a fake
Clover; `tests/test_clover_*.py`, 98 tests):

- Configuration guards; HTTP error classification; a mutation is sent once; reads retry with
  backoff and `retry-after`; pagination refuses a partial list.
- OAuth: single-use expiring attempt bound to the restaurant, a browser cookie and `state`;
  replay, wrong app, wrong or unexpected merchant, expired attempt and a callback without the
  cookie are refused; the merchant is checked with the new token before it is attached; tokens
  only in the secret store and in no response or log line.
- Token refresh once for concurrent callers; recovery after a lost refresh answer; a dead
  refresh token asks for re-authorization and stops calls.
- Tenant isolation and roles; one merchant per restaurant across tenants.
- Menu read, issues, mirror, price and availability changes, a failed sync keeping the last
  good menu, manual item linking.
- Order: exact payload, create once, verify, one automatic print, confirmation by printed
  flags; lost create answer recovered by marker; never-found and duplicate markers go to a
  person; interrupted in-flight operation becomes unknown; 429 and connection errors retried;
  refusals fail with a staff alert; price change before create; holds for every mismatch;
  cancelled before send; print unknown, expired, failed, already printed, manual reprint.
- Webhook authentication, parsing, routing by merchant, unknown merchants and other apps
  ignored, URL verification only in setup mode.
- Standalone regression: a Clover order creates no Android print job; others still do.

**The fake Clover encodes assumptions.** A green test is not evidence of Clover's behaviour.

### What still needs sandbox proof

Numbers refer to the acceptance matrix in the implementation specification.

| # | Open point | What the code assumes | If the assumption is wrong |
| --- | --- | --- | --- |
| C01, C02 | Does `/oauth/v2/authorize` accept and echo `state`? | Sent; checked only if it comes back. The cookie and the single-use attempt carry the binding. | Nothing breaks. |
| C03 | Recovery endpoint behaviour after a lost refresh answer | As documented: `X-Clover-Recovery-Available`, then `/oauth/v2/recovery`. | Connection goes to `reauth_required`. |
| C04, C05 | Field names in inventory answers (`priceType`, `hidden`, `available`, `defaultCurrency`), and whether an order type restricts categories or hours | Reference field names; order-type restrictions are **not** enforced. | Items are left out with an issue, or Clover refuses an order (`REJECTED`). |
| C06 | Which field of the atomic checkout answer holds the total | `total` at the top level or under `orderCart`. | `QUOTE_UNAVAILABLE`: carts cannot be ordered while quoting is on. Fix `parse_quote`. |
| C07, C08 | Where a modifier id goes in the atomic body; one line item per unit | `modifications[].modifier.id`; no quantity field. | Clover refuses, or the read-back shows `MODIFIERS_MISMATCH` and the order is held. |
| C09 | State of an atomically created order (visible in Orders? `state` null?) | Must be non-null and `paymentState` `OPEN`. | `ORDER_HIDDEN` hold. A follow-up "open the order" update is not implemented. |
| C10 | Is `title` kept by atomic create and usable in `filter=title=...`? Filter syntax | Yes; every result's title is compared again locally. | Lost creates are never recovered automatically: `CREATE_OUTCOME_UNKNOWN`, manual `attach`. `externalReferenceId` is not in the atomic schema that was read. |
| C10 | Does `expand=lineItems` include modifications? | If not, one more read with `expand=lineItems.modifications`. | `MODIFIERS_UNVERIFIED` hold for orders with modifiers. |
| C11 | Are the order note, line notes and title visible on the ticket and in Clover's UI? | Pickup time, customer first name and notes go into `note`; no phone number. | Kitchen cannot see pickup time: do not pilot. |
| C12 to C16 | Does `print_event` reach the right printer or KDS; does Clover print on create by itself; are `printed` flags set | Order is read first and an already printed ticket is not fired again; confirmation only from flags. | `PRINT_UNCONFIRMED` after an hour, with a staff alert. |
| C20 | Payment at pickup through Clover | Payment state is displayed, never acted on. No `P` events are processed. | Nothing. |
| C21 | What Clover sends on uninstall | An `A` or `M` event triggers an authorization check. | Found at the next call instead (401 then `reauth_required`). |
| | Webhook retry and ordering | Handling is idempotent; a timer is the backup. | Nothing. |

Also not built, on purpose: a distributed rate limiter or circuit breaker (per-process
concurrency limits and `retry-after` only), per-object incremental menu sync (a webhook triggers
a full re-read), stock quantities, payments and refunds, editing or cancelling an order in
Clover after it was created, opening hidden orders, blocking menu edits of mirrored items (a
hand edit is overwritten by the next sync), an admin UI.

### Questions for Clover before a pilot

Eligibility of a WhatsApp ordering source under the current US app review; an officially
supported idempotency or correlation field for atomic create; the exact checkout and create
schemas; order state and visibility of API-created unpaid orders; whether `print_event` is
needed with Clover Online Ordering compatible devices; `state` on the authorize endpoint;
webhook retry policy; uninstall signalling and token revocation.

## Where the code is

```
app/integrations/pos/types.py           provider-neutral contract (errors, snapshot, order request)
app/integrations/pos/runtime.py         the process-wide provider (None = standalone)
app/integrations/pos/clover/config.py   host allowlist and startup guards
app/integrations/pos/clover/client.py   HTTP: classification, safe retries, pagination, limits
app/integrations/pos/clover/oauth.py    token exchange, refresh, recovery
app/integrations/pos/clover/tokens.py   single-flight refresh, secret store, re-authorization
app/integrations/pos/clover/catalog.py  Clover inventory -> MenuSnapshot
app/integrations/pos/clover/orders.py   order payload, answers, verification
app/integrations/pos/clover/webhook.py  webhook authentication and parsing
app/integrations/pos/clover/service.py  the adapter the application calls
app/models/pos.py                       the seven tables
app/services/pos_connections.py         connect, settings, disconnect, audit
app/services/pos_menu.py                snapshots and the menu mirror
app/services/pos_orders.py              routing, the cart hook, operations, reconciliation
app/worker/pos_worker.py                background loop (database polled; survives restarts)
app/api/routes/clover.py                admin API, OAuth pages, webhook
alembic/versions/0004_clover_pos_integration.py
tests/clover_support.py                 the fake Clover (synthetic data only)
tests/test_clover_unit.py, test_clover_connect.py, test_clover_orders.py
```

Hooks in existing code: `cart.quote` (POS mapping and quote), `orders.place_order_from_cart`
(one route per order: POS link or standalone print jobs), `notifications` (staff alert),
`access` (two permissions), `main` (service, worker, routes), `config` (settings).

## Rollout

1. Sandbox with `CLOVER_ENABLED` only: connect, sync, compare the mirrored menu with Clover.
2. `CLOVER_QUOTE_ENABLED`: compare quotes with Clover's register for the same cart (C06 to C08).
3. `CLOVER_CREATE_ORDERS_ENABLED` on one sandbox merchant: one order at a time, check each in
   Clover Orders (C09 to C11, C17).
4. `CLOVER_PRINT_ENABLED` with a real or emulated printer (C12 to C16).
5. Production only after Clover's app approval, with written permission from the pilot merchant,
   one merchant at a time. Never send a test order to a live merchant without that permission.
