#!/usr/bin/env python3
"""Five scenes: an LLM agent pays through PayPal behind a governed gateway.

1. Happy path: permit capped at the price, one checkout, one signed receipt.
2. Lost response: the gateway captures, the response times out, and
   a retry with the same key returns the original receipt instead of dispatching again.
3. Over budget: the permit cap is below the price. The gateway denies before the tool
   runs, so PayPal is never called.
4. Denial replay: the same key returns the same signed denial without dispatch.
5. Offline verification: the receipt from scene 1 is checked against the
   published key set from files on disk, after the gateway has shut down.

Both providers run offline by default, even when credentials are available.
Select --paypal-sandbox or --openai to enable each network client.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
from b2a_sdk.errors import PermitDeniedError
from b2a_sdk.models import PermitRequest
from b2a_sdk.receipt_verifier import key_set_from_document, verify_bundle
from openai_b2a import B2AClient, JsonFileOperationKeyStore

from agent import CheckoutOutcome, model_from_env, run_checkout_agent
from fakes import FakePayPal, LostResponseTransport, ScriptedLLM
from gateway import Gateway
from paypal_client import PayPalClient, PayPalError
from paypal_tool import TOOL_NAME, register_checkout_tool, usd_to_credits
from recovery import new_journal, resume

WIDTH = 64
MCP_KEY = "io.agentmiddleware/idempotency_key"
REQUEST = "Buy one AMW sticker pack for the team. Spend no more than ${cap}."


def say(text: str = "") -> None:
    print(text, flush=True)


def scene(title: str) -> None:
    say()
    say("=" * WIDTH)
    say(f"  {title}")
    say("=" * WIDTH)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"DEMO CHECK FAILED: {message}")


class Demo:
    def __init__(self, gateway: Gateway, paypal: PayPalClient, fake: FakePayPal | None, llm, journal: Path) -> None:
        self.journal = journal
        self.gw = gateway
        self.paypal = paypal
        self.fake = fake
        self.llm = llm
        self.lossy: LostResponseTransport | None = None

    def captures(self) -> int:
        # The fake counts captures it executed; live mode counts distinct
        # capture ids PayPal returned to this process.
        return len(self.fake.captures) if self.fake else self.paypal.distinct_captures

    async def checkout(self, agent_id: str, cap: Decimal, *, lose_response: bool = False):
        creds = await self.gw.provision_agent(agent_id)
        transport = self.gw.transport()
        if lose_response:
            transport = self.lossy = LostResponseTransport(transport)
        async with B2AClient(
            api_key=creds.api_key, base_url="http://amw", transport=DemoMcpTransport(transport)
        ) as trust:
            outcome = await run_checkout_agent(
                llm=self.llm,
                trust=trust,
                wallet_id=creds.wallet_id,
                run_id=f"{agent_id}-run",
                cap_usd=cap,
                request=REQUEST.format(cap=cap),
                key_store=JsonFileOperationKeyStore(self.journal / f"{creds.wallet_id}.runner.json"),
            )
        if outcome.status == "delivery_uncertain":
            show(outcome)
            say(f"  Keep the operation journal at {self.gw._gw.db_path}")
            raise SystemExit("Checkout outcome unknown. Do not start a new run to retry it.")
        return creds, outcome

    async def debits(self, creds) -> int:
        async with self.gw.http(creds.api_key) as client:
            ledger = (await client.get(f"/v1/billing/ledger/{creds.wallet_id}")).json()
        return sum(1 for e in ledger["entries"] if TOOL_NAME in e.get("description", ""))


def show(outcome: CheckoutOutcome) -> None:
    say(f"  agent status:      {outcome.status} after {outcome.attempts} attempt(s)")
    if outcome.receipt:
        r = outcome.receipt
        say(f"  receipt:           {r.receipt_id}  outcome={r.outcome}")
        say(f"  credits charged:   {r.credits_charged} (1 credit = 1 US cent)")
        say(f"  permit:            {r.permit_id}")
    if outcome.payment:
        p = outcome.payment
        say(f"  PayPal:            order {p['order_id']}  capture {p['capture_id']}  {p['status']}")
        say(f"  amount:            {p['amount']} {p['currency']}")
    if outcome.denial_reason:
        say(f"  reason:            {outcome.denial_reason}")


class DemoMcpTransport(httpx.AsyncBaseTransport):
    """Supply missing MCP metadata when the SDK's header and context agree."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("Idempotency-Key")
        if key and request.method == "POST" and request.url.path == "/mcp/messages":
            body = json.loads(await request.aread())
            params = body.get("params", {})
            context = params.get("mcpContext")
            meta = params.get("_meta", {})
            # Leave conflicting keys intact for the gateway to reject.
            if (
                body.get("method") == "tools/call"
                and isinstance(context, dict)
                and context.get("idempotency_key") == key
                and isinstance(meta, dict)
                and MCP_KEY not in meta
            ):
                params["_meta"] = {**meta, MCP_KEY: key}
                headers = request.headers.copy()
                headers.pop("content-length", None)
                headers.pop("transfer-encoding", None)
                request = httpx.Request(
                    request.method,
                    request.url,
                    headers=headers,
                    json=body,
                    extensions=request.extensions,
                )
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


class MetaRecordingTransport(httpx.AsyncBaseTransport):
    """Record only the MCP idempotency metadata used in the denial scene."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.keys: list[str | None] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mcp/messages":
            params = json.loads(request.content).get("params", {})
            self.keys.append(params.get("_meta", {}).get(MCP_KEY))
        return await self.inner.handle_async_request(request)


async def run(args: argparse.Namespace) -> dict:
    if getattr(args, "resume", None) is not None:
        result = resume(args.resume)
        say("Stored receipts only. No new checkout was sent.")
        for receipt in result["receipts"]:
            say(f"  {receipt['receipt_id']}  {receipt['outcome']}  credits={receipt['credits_charged']}")
        return result

    price = Decimal(os.environ.get("CHECKOUT_PRICE_USD", "25.00"))
    out_dir = Path(args.out)

    live_paypal = getattr(args, "paypal_sandbox", False)
    live_llm = getattr(args, "openai", False)
    if live_paypal and os.name != "posix":
        raise SystemExit("Sandbox payments require POSIX journal directory synchronization.")
    if live_llm and not os.environ.get("OPENAI_API_KEY", "").strip():
        raise SystemExit("--openai requires OPENAI_API_KEY")
    fake = None
    async with AsyncExitStack() as resources:
        if live_paypal:
            try:
                paypal = PayPalClient(sandbox=True)
            except PayPalError as exc:
                raise SystemExit(str(exc)) from exc
        else:
            fake = FakePayPal()
            paypal = PayPalClient(base_url="https://paypal.invalid", transport=fake.transport())
        resources.push_async_callback(paypal.aclose)
        recovery_dir = getattr(args, "recovery_dir", None)
        journal = recovery_dir or out_dir / ".amw-run"
        gw = Gateway(journal / "amw.db")
        new_journal(journal, gw._gw.signer.key_set_document())
        out_dir.mkdir(parents=True, exist_ok=True)
        say(f"  Private payment journal: {journal}")

        if live_llm:
            from openai import AsyncOpenAI

            llm = AsyncOpenAI()
            resources.push_async_callback(llm.close)
        else:
            llm = ScriptedLLM()

        scene("Setup")
        say(f"  PayPal:  {'sandbox (live)' if live_paypal else 'offline fake'}")
        say(f"  LLM:     {'OpenAI ' + model_from_env() if live_llm else 'scripted model'}")
        say(f"  Price:   {price} USD, set by the merchant at tool registration")

        await gw.start()
        resources.push_async_callback(gw.stop)
        register_checkout_tool(gw.registry, paypal, price_usd=price)
        resources.callback(gw.registry.unregister_local, TOOL_NAME)
        demo = Demo(gw, paypal, fake, llm, journal)
        summary: dict = {"paypal": "live" if live_paypal else "fake", "llm": "live" if live_llm else "scripted"}

        scene("Scene 1: happy path")
        say(f"  The user allows up to {price} USD. The permit is capped at that.")
        creds1, happy = await demo.checkout("agent-happy", price)
        show(happy)
        require(happy.status == "captured", "happy path did not capture")
        require(happy.receipt.outcome == "success", "happy path receipt is not success")
        summary["happy_receipt_id"] = happy.receipt.receipt_id
        summary["captures_after_happy"] = demo.captures()

        scene("Scene 2: response lost after capture, then retry")
        before = demo.captures()
        creds2, retried = await demo.checkout("agent-retry", price, lose_response=True)
        require(retried.status == "captured" and retried.attempts == 2, "retry did not recover")
        say("  First attempt: gateway charged, PayPal captured, receipt written,")
        say("  then the response timed out before it reached the agent.")
        say("  a retry with the same key returns the original receipt instead of dispatching again.")
        show(retried)
        lost_receipt_id = demo.lossy.lost[0]["result"]["receipt"]["receipt_id"]
        debits = await demo.debits(creds2)
        new_captures = demo.captures() - before
        say(f"  receipt in the lost response:  {lost_receipt_id}")
        say(f"  receipt returned on retry:     {retried.receipt.receipt_id}")
        say(f"  PayPal captures for this checkout: {new_captures}")
        say(f"  Wallet debits for this checkout: {debits}")
        require(lost_receipt_id == retried.receipt.receipt_id, "retry returned a different receipt")
        require(new_captures == 1, f"expected one PayPal capture, saw {new_captures}")
        require(debits == 1, "a retry produced a second wallet debit")
        summary.update(retry_receipt_id=retried.receipt.receipt_id, retry_captures=new_captures, retry_debits=debits)

        scene("Scene 3: over budget")
        cap = (price / 2).quantize(Decimal("0.01"))
        say(f"  The user allows only {cap} USD. The price is {price} USD.")
        before = demo.captures()
        writes_before = fake.writes if fake else None
        _, denied = await demo.checkout("agent-over-budget", cap)
        show(denied)
        require(denied.status == "denied", "over budget checkout was not denied")
        require(demo.captures() == before, "over budget checkout reached PayPal")
        if fake:
            require(fake.writes == writes_before, "over budget checkout sent a PayPal request")
            say("  PayPal requests sent: 0")
        summary["over_budget_reason"] = denied.denial_reason

        scene("Scene 4: Retry after denial replays the signed denial receipt")
        replay_creds = await gw.provision_agent("agent-denial-retry")
        replay_key = "demo-denial-retry"
        recorder = MetaRecordingTransport(gw.transport())
        before = demo.captures()
        writes_before = fake.writes if fake else None
        async with B2AClient(
            api_key=replay_creds.api_key, base_url="http://amw", transport=DemoMcpTransport(recorder)
        ) as trust:
            permit = await trust.create_permit(
                PermitRequest(
                    issuer_wallet_id=replay_creds.wallet_id,
                    subject_wallet_id=replay_creds.wallet_id,
                    max_credits=usd_to_credits(cap),
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                    allowed_tools=[TOOL_NAME],
                    scopes=[f"tool:{TOOL_NAME}:invoke"],
                ),
                idempotency_key="demo-denial-permit",
            )
            denied_receipts = []
            for _ in range(2):
                try:
                    await trust.invoke_tool(
                        TOOL_NAME, {"item": "AMW sticker pack"},
                        wallet_id=replay_creds.wallet_id, permit_id=permit.permit_id,
                        idempotency_key=replay_key,
                    )
                except PermitDeniedError as exc:
                    require(exc.reason == "permit_budget_exceeded", "unexpected denial reason")
                    require(bool(exc.receipt_id), "denial has no receipt")
                    denied_receipts.append(await trust.get_receipt(exc.receipt_id))
                else:
                    raise SystemExit("DEMO CHECK FAILED: denied checkout was dispatched")
            async with gw.http(replay_creds.api_key) as client:
                denial_bundle = (await client.get(
                    f"/v1/receipts/{denied_receipts[0].receipt_id}/portable"
                )).json()
                denial_keys = (await client.get("/.well-known/trust-keys.json")).json()
        denial_verified = verify_bundle(denial_bundle, key_set_from_document(denial_keys)).ok
        replay_debits = await demo.debits(replay_creds)
        require(recorder.keys == [replay_key, replay_key], "key was missing from MCP _meta")
        say(f'  params._meta["{MCP_KEY}"]: {recorder.keys[0]}')
        say(f"  denial receipt on both attempts: {denied_receipts[0].receipt_id}")
        say(f"  Ed25519 signature verified: {denial_verified}")
        say(f"  PayPal captures: {demo.captures() - before}; wallet debits: {replay_debits}")
        require(denied_receipts[0].raw == denied_receipts[1].raw, "denial receipt changed on retry")
        require(denial_verified, "denial receipt signature did not verify")
        require(demo.captures() == before and replay_debits == 0, "denied call caused a charge")
        if fake:
            require(fake.writes == writes_before, "denied retry reached PayPal")
        summary.update(
            denial_replay_receipt_id=denied_receipts[0].receipt_id,
            denial_replay_verified=denial_verified,
            denial_replay_debits=replay_debits,
        )

        scene("Scene 5: offline receipt verification")
        receipt_id = happy.receipt.receipt_id
        async with gw.http(creds1.api_key) as client:
            bundle = (await client.get(f"/v1/receipts/{receipt_id}/portable")).json()
            keys = (await client.get("/.well-known/trust-keys.json")).json()
        bundle_path = out_dir / f"{receipt_id}.json"
        # Each gateway has a new signer. Publish the matching public keys
        # before the receipt, leaving earlier runs and legacy keys untouched.
        keys_path = out_dir / f"trust-keys-{receipt_id}.json"
        with keys_path.open("x", encoding="utf-8") as snapshot:
            json.dump(keys, snapshot, indent=2)
        with bundle_path.open("x", encoding="utf-8") as receipt_file:
            json.dump(bundle, receipt_file, indent=2)

    say("  Gateway stopped. Verifying from files only:")
    say(f"    {bundle_path}")
    say(f"    {keys_path}")
    key_set = key_set_from_document(json.loads(keys_path.read_text()))
    result = verify_bundle(json.loads(bundle_path.read_text()), key_set)
    tampered = json.loads(bundle_path.read_text())
    tampered["signing_input"] = tampered["signing_input"].replace("success", "failure", 1)
    forged = verify_bundle(tampered, key_set)
    say(f"  signature verified: {result.ok} (key {result.key_id})")
    say(f"  edited copy:        {forged.status.value}")
    require(result.ok, f"receipt failed offline verification: {result.reason}")
    require(not forged.ok, "an edited receipt verified")
    say()
    say(f"  Same check with the SDK CLI: b2a-verify-receipt --bundle {bundle_path} --keys {keys_path}")
    summary.update(
        offline_verified=result.ok, edited_copy=forged.status.value,
        bundle_path=str(bundle_path), keys_path=str(keys_path),
    )
    # Allow consecutive offline demos only after every scene has passed.
    # Interrupted, explicitly named and sandbox journals stay reserved.
    if recovery_dir is None and not live_paypal and not live_llm:
        journal = journal.rename(out_dir / f".amw-run-{receipt_id}")
    say(f"  Recovery directory: {journal}")
    summary["recovery_dir"] = str(journal)
    return summary


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    paypal = parser.add_mutually_exclusive_group()
    paypal.add_argument("--paypal-sandbox", action="store_true", help="send orders to PayPal sandbox")
    paypal.add_argument("--mock-paypal", action="store_true", help="use the offline PayPal fake (default)")
    llm = parser.add_mutually_exclusive_group()
    llm.add_argument("--openai", action="store_true", help="send model requests to OpenAI")
    llm.add_argument("--mock-llm", action="store_true", help="use the scripted LLM (default)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--recovery-dir", type=Path, help="reserve a new private directory for this run")
    mode.add_argument("--resume", type=Path, help="read signed receipts from a stopped run offline")
    parser.add_argument("--out", default="out", help="where receipt files are written")
    parser.add_argument("--json", action="store_true", help="print a JSON summary at the end")
    args = parser.parse_args(argv)
    if args.resume is not None and (args.paypal_sandbox or args.openai):
        parser.error("--resume is offline and cannot be combined with provider flags")
    return args


def main() -> None:
    args = parse_args()
    summary = asyncio.run(run(args))
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
