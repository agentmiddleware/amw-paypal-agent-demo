# amw-paypal-agent-demo

An OpenAI agent buys something through PayPal sandbox, and a governed gateway stands between the agent and the money.

The agent gets a permit capped at the amount the user allowed. The gateway checks that permit before the PayPal tool runs, debits the wallet at most once per idempotency key, and signs an Ed25519 receipt. Receipts verify offline with the vendored MIT verifier (`b2a_sdk.receipt_verifier`) and nothing else. If the response is lost after the receipt is stored, a retry with the same key returns the original receipt instead of dispatching again.

## What runs here, honestly

The gateway in this repo is `mini_gateway/`: a small Apache 2.0 reference gateway I wrote for this demo, about 1,000 lines of Python. It serves the HTTP contract that Agent Middleware's (AMW) MIT client SDK speaks: wallets, API keys, permits, MCP `tools/call`, signed receipts and the published key set. That is what lets the whole thing run from this repo with one plain pip install and no GitHub access.

It is **not** the production AMW core. The AMW gateway is Fair Source (FSL-1.1-ALv2), see https://github.com/agentmiddleware/agent-middleware. It is not included here, and is not needed to run anything in this repo. The mini gateway has no velocity limits, no daily limits (it accepts `daily_limit` and ignores it), no KYC, no multi node storage and no admin UI.

## PayPal AI Hackathon (AMW Preview)

This entry demonstrates governed PayPal sandbox checkout with the self-contained `mini_gateway` reference gateway. It is not production AMW core. The five scenes show a successful sandbox checkout, replay after a lost response, a budget denial, replay of the same signed denial receipt, and offline Ed25519 verification. The MCP call carries its idempotency key in `params._meta["io.agentmiddleware/idempotency_key"]`; the existing header and `mcpContext` paths remain accepted. A disagreement between supplied keys is rejected.

The vendored SDK sends the MCP metadata itself. With clients that only send the header and `mcpContext`, the demo's HTTP transport copies their key into missing `_meta` fields only when both values agree. It preserves any supplied key. Scene 4 checks both requests at the gateway boundary before printing the observed key.

Judge run without PayPal or OpenAI credentials (install dependencies before going offline):

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python demo.py --mock-paypal --mock-llm
.venv/bin/python -m pytest
```

Judge run with PayPal SANDBOX: set `PAYPAL_CLIENT_ID` and `PAYPAL_CLIENT_SECRET` from a PayPal sandbox app, and `OPENAI_API_KEY` for the OpenAI model. The optional `PAYPAL_SANDBOX_CARD_NUMBER` and `PAYPAL_SANDBOX_CARD_EXPIRY` values must come from PayPal's sandbox card generator if a buyer cannot approve the order. Keep `PAYPAL_BASE_URL` at the sandbox endpoint. Put credentials in an untracked `.env`, load it locally, then run:

```bash
set -a; . ./.env; set +a
.venv/bin/python demo.py --paypal-sandbox --openai --recovery-dir out/sandbox-run
```

The PayPal sandbox card capture path has not been verified against the remote sandbox from this repository. The offline command above is the reproducible judge path.

### What changed since Oct 1, 2026

The first commit in this repository is dated Oct 14, 2026, so there is no Oct 1 repository version to compare. Since then, this repo added the governed checkout agent and offline tests, replaced the external gateway dependency with the Apache 2.0 `mini_gateway` reference implementation and vendored MIT clients, and added signed receipt verification. This preview adds MCP `_meta` idempotency keys and stored, signed replay of budget denials. These are behaviors of this reference gateway, not claims about production AMW.

## What the demo shows

`demo.py` runs five scenes against the mini gateway, in this process.

1. **Happy path.** Permit capped at 25.00 USD, one PayPal order created and captured, one signed receipt.
2. **Lost response, then retry.** The gateway charges, PayPal captures, the gateway writes the receipt, and then the response times out before it reaches the agent. For this completed call, a retry with the same key returns the original receipt instead of dispatching again. In this run, PayPal shows one capture and the wallet shows one debit.
3. **Over budget.** The user allows 12.50 USD and the price is 25.00 USD. The gateway answers `permit_budget_exceeded` before the tool runs, so no PayPal request is sent.
4. **Retry after denial.** The MCP key is shown in `_meta`. The same denied call is retried with the same key; both attempts return the same signed receipt with no PayPal request or wallet debit.
5. **Offline receipt verification.** The receipt from scene 1 and the published key set are written to `out/`, the gateway shuts down, and the Ed25519 signature is checked from those files alone. An edited copy is rejected.

## How it fits together

* `mini_gateway/` is the gateway. For each `tools/call` it does this, in order:
  1. Resolves the idempotency key from MCP `_meta`, the header, or `mcpContext`, and rejects disagreement. For a finished key, a retry with the same key returns the original receipt instead of dispatching again. A key whose first attempt is still running gets `idempotency_in_progress`. A key whose first attempt was cut off, or was left in flight by a process that died, gets `delivery_uncertain` with a signed receipt saying so, and the charge is held for a human to look at.
  2. Checks the permit: right wallet, not expired, tool and scope allowed, and the price fits in what is left of `max_credits`. A policy denial is signed and stored under the key before any charge or dispatch. A retry replays that same denial receipt.
  3. Debits the wallet and marks the key in flight, in the same SQLite transaction as the checks.
  4. Runs the tool. A definite failure restores the wallet and permit budget. An uncertain payment holds both until reconciliation. Each outcome gets a signed receipt stored under the key.
* `paypal_client.py` does sandbox OAuth, `POST /v2/checkout/orders` and `POST /v2/checkout/orders/{id}/capture`. Every write sends a stable `PayPal-Request-Id`. The ID combines the scoped operation described below with the write step, so order creation and capture use separate IDs. Credentials come only from `PAYPAL_CLIENT_ID` and `PAYPAL_CLIENT_SECRET` and are never logged.
* `paypal_tool.py` registers `paypal_checkout` on the gateway with `ToolRegistry.register_local`, using the b2a_sdk `@mcp_tool` metadata. The merchant sets the price at registration. One credit is one US cent, so the gateway charges and caps the real order amount. The gateway injects the provider operation ID into the tool's `amw_idempotency_key` argument. Caller input cannot override it.
* `agent.py` is the LLM agent. It uses AMW's MIT OpenAI wrapper (`GovernedToolRunner`), which creates the permit with `max_credits` equal to the user's limit and derives the idempotency key from the model's `tool_call.id`. The model only chooses the item description; it can not set the price or the key.
* `gateway.py` starts the mini gateway on SQLite, generates a fresh admin key and signing key for each run, and creates wallets through the gateway's HTTP routes.
* `fakes.py` holds the offline PayPal stand in, a scripted LLM, and the transport that loses a response.
* `vendor/` holds the two MIT SDKs: `b2a_sdk` (client, models, offline receipt verifier, `b2a-verify-receipt` CLI) and `openai-agent-middleware` (`openai_b2a`).

## Setup

Python 3.11 or newer. From the repo root:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`requirements.txt` installs the two vendored SDKs from `vendor/` and this project, all editable, plus their PyPI dependencies. With `uv` it is `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt`.

Source archives include both vendored SDK sources and their licenses. Unpack the archive and run the same installation command from its root. The demo wheel alone requires the SDKs to be installed separately. CI runs the offline tests in a clean environment from the archive, then exercises the installed wheel. A separate CI job runs the same source tests against a pinned checkout of the canonical AMW SDK and OpenAI adapter, including checks on the actual MCP metadata received by the gateway.

## Run

Fully offline (no credentials needed):

```bash
.venv/bin/python demo.py --mock-paypal --mock-llm
```

With real services, fill in `.env` (copy it from `.env.example`) and load it first:

```bash
set -a; . ./.env; set +a
.venv/bin/python demo.py --paypal-sandbox --openai --recovery-dir out/sandbox-run
```

The default run stays offline even when credentials are present. Use `--paypal-sandbox` to enable PayPal sandbox orders and `--openai` to enable model requests. Each flag requires its own credentials and works independently. The original `--mock-paypal` and `--mock-llm` flags still work. Add `--json` for a machine readable summary.

Scene 5 prints the verification command for the exact files written. The JSON summary includes `bundle_path` and `keys_path`. To check each new receipt with the SDK, run

```bash
for keys in out/trust-keys-rcpt_*.json; do
    .venv/bin/b2a-verify-receipt --bundle "out/${keys#out/trust-keys-}" --keys "$keys"
done
```

Tests (always offline; a guard fails any test that opens a network connection):

```bash
.venv/bin/python -m pytest
```

Docker builds from this repo alone:

```bash
docker compose up --build demo
docker compose --profile tests run --rm tests
```

## PayPal sandbox accounts

1. Sign in at developer.paypal.com and open Apps and Credentials, Sandbox tab.
2. Create an app. Its Client ID and Secret go into `PAYPAL_CLIENT_ID` and `PAYPAL_CLIENT_SECRET`.
3. Under Sandbox accounts you get a business account (the merchant, which receives the money) and a personal account (a buyer). Check the business account balance there after a run.
4. A server side agent has no buyer to click Approve. To let the order be captured with no approval step, put a sandbox test card from the developer dashboard card generator into `PAYPAL_SANDBOX_CARD_NUMBER` and `PAYPAL_SANDBOX_CARD_EXPIRY` (format `YYYY-MM`). Without it, PayPal refuses the capture with `ORDER_NOT_APPROVED`. This card path has not been run against the live sandbox from this repository yet.

## Payment outcomes and recovery

Direct use of the network client requires `PayPalClient(sandbox=True)`. The HTTP client accepts only `https://api-m.sandbox.paypal.com` with an optional trailing slash. A test-only `https://paypal.invalid` origin requires an in-process mock transport. No live payment origin is supported.

The gateway reserves the wallet debit, permit spend and provider operation ID in one SQLite transaction. The ID binds the sandbox app, wallet, tool, input, local key, permit and price. Separate wallets may use the same local key. Replaying an admitted operation with the same wallet, permit, key and inputs returns the stored result. Changing the permit or inputs under the same wallet key is a conflict.

* **Success** requires the expected order, a single completed capture with an ID, and the agreed amount and currency. A card payment completed during order creation skips the extra capture step.
* **Definite decline** restores credits and permit spend once. The signed tool error replays under the same key.
* **Unknown delivery** can occur after a lost reply, a pending capture, or inconsistent evidence. If a card order can capture during creation and its first reply is lost, an inconclusive retry keeps the reservation. The client never sends a follow-up capture on that evidence. After an ambiguous write to the capture endpoint the client tries to read the order. If the result remains uncertain, the gateway signs `delivery_uncertain` and keeps both reservations. The demo stops and prints the journal location.

### Resume an interrupted run

Before the first checkout, the CLI reserves a private, single-use directory. Use a path that does not exist yet. Run the first command only for a new purchase. After the process has stopped, use the second command to inspect the existing run offline.

```bash
.venv/bin/python demo.py --mock-paypal --mock-llm --recovery-dir out/offline-run
.venv/bin/python demo.py --resume out/offline-run --json
```

For the sandbox example above, the recovery command is `python demo.py --resume out/sandbox-run --json`. Keep the entire directory private. It contains the SQLite journal, the runner's operation and permit records and a snapshot of the public verification keys. Private signing keys and admin credentials stay in memory. Use durable storage across restarts, including a mounted volume when running in a container.

Before checkout, the CLI writes and syncs the public key snapshot. On POSIX it also syncs the journal and every affected directory up to the first existing parent. It syncs the journal directory again after each operation or permit file replacement. A sync failure stops the run and leaves the reservation in place. A payment may already have been captured, so use `--resume` to check the recorded outcome. Sandbox payments require POSIX and storage that supports directory synchronization. Offline demos can still run on other platforms, where a sudden power loss may erase unsynced directory entries.

New payment receipts sign a digest of the reserved provider operation ID, including on definite declines. Earlier payment journals without this signed digest require manual reconciliation. Keep the original journal and check PayPal order and capture history before considering another payment. Older portable receipts can still be verified independently.

Recovery verifies the existing signed receipts and permits against the original keys. It matches each operation to its stored payment details, wallet balance and ledger entries, including refunds. The stored permit request must match the signed authorization. Each agent wallet must have one provision and at most one checkout. A provision without a checkout is allowed only when its balance remains intact. It prints the recorded outcomes even if the gateway reply was lost after committing the receipt. It never starts the gateway, requests a permit, dispatches a payment or contacts a model. Unfinished scenes do not run. A missing or inconsistent journal, an open reservation or an uncertain payment stops recovery with a nonzero exit. Keep the original files for review. Never choose a new path to retry an earlier purchase.

Without `--recovery-dir`, the CLI reserves `.amw-run` inside the output directory. A fully successful offline run moves that journal next to its receipt under `.amw-run-<receipt_id>` so another offline demonstration can start. Named, interrupted and network-enabled runs keep their original directory reserved. The JSON summary includes `recovery_dir`. Different directories have independent operation identities.

If delivery is uncertain, keep the database private and record the receipt ID. Check the sandbox merchant's order and capture history against the order reference in the stored error data, when present. Confirm the amount, currency and final capture status. If no reference exists or the evidence conflicts, leave the hold in place for manual reconciliation. The demo does not automate settlement. **Do not start another checkout to recover a payment.** Use only the offline recovery command with the original directory.

Before upgrading an existing database, stop its sole writer, save a backup and reconcile unresolved legacy transactions. Opening the file adds a nullable `operations.provider_operation_id` column. Old rows retain their original keys and stored outcomes. Startup marks interrupted rows as uncertain without sending another PayPal request.

## Limits worth knowing

* The gateway prices a tool per call from its registration, not from the call arguments. That is why the merchant fixes the price at registration and the permit cap is compared against it.
* Keep the original recovery directory until settlement is confirmed. A deleted journal cannot be recovered by generating a new one.
* A fresh private signing key lives in memory for each run. Keep each `<receipt_id>.json` with its `trust-keys-<receipt_id>.json` public key snapshot. Older runs need their original `trust-keys.json`. New runs leave that file untouched and cannot recover a lost snapshot.
* SQLite is used from one event loop with one connection. That is right for a demo running in one process and wrong for a multi process server.
* The CLI passes a separate `JsonFileOperationKeyStore` per agent wallet. Direct calls to `run_checkout_agent` must supply their own durable store if the process can restart.

## License

This repository is Apache 2.0. The separate production AMW gateway is Fair Source (FSL-1.1-ALv2).

* This project, including `mini_gateway/`, is Apache-2.0 (see `LICENSE`).
* `vendor/b2a_sdk` and `vendor/openai-agent-middleware` are AMW's MIT client SDKs, copied with their own `LICENSE` files. Copyright stays with their authors.
* The AMW gateway is not included, not fetched and not required. It is Fair Source (FSL-1.1-ALv2); see https://github.com/agentmiddleware/agent-middleware.
