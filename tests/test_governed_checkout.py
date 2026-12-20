"""The agent, the in-process mini gateway, and a fake PayPal, end to end."""

from __future__ import annotations

import json
from contextlib import aclosing
from decimal import Decimal

import httpx
import pytest
from b2a_sdk.errors import DeliveryUncertainError
from b2a_sdk.receipt_verifier import key_set_from_document, verify_bundle
from openai_b2a import B2AClient

from agent import run_checkout_agent
from fakes import LostResponseTransport, ScriptedLLM
from gateway import Gateway
from mini_gateway.signing import sha256_hex
from paypal_client import PayPalClient, paypal_request_id
from paypal_tool import TOOL_NAME, register_checkout_tool

from .conftest import PRICE
from .test_mini_gateway import permit, sdk


async def _checkout(gateway, *, agent_id, cap, llm=None, transport=None, creds=None, wallet_id=None):
    creds = creds or await gateway.provision_agent(agent_id)
    async with B2AClient(
        api_key=creds.api_key, base_url="http://amw", transport=transport or gateway.transport()
    ) as trust:
        outcome = await run_checkout_agent(
            llm=llm or ScriptedLLM(),
            trust=trust,
            wallet_id=wallet_id or creds.wallet_id,
            run_id=f"{agent_id}-run",
            cap_usd=cap,
            request=f"Buy stickers, up to {cap} USD.",
            model="test-model",
        )
    return creds, outcome


async def _tool_debits(gateway, creds) -> int:
    async with gateway.http(creds.api_key) as client:
        entries = (await client.get(f"/v1/billing/ledger/{creds.wallet_id}")).json()["entries"]
    return sum(1 for e in entries if TOOL_NAME in e.get("description", ""))


async def _balance(gateway, creds) -> Decimal:
    async with gateway.http(creds.api_key) as client:
        wallet = (await client.get(f"/v1/billing/wallets/{creds.wallet_id}")).json()
    return Decimal(str(wallet["balance"]))


async def test_happy_path_charges_the_price_and_captures_once(live_gateway, fake_paypal):
    creds, outcome = await _checkout(live_gateway, agent_id="happy", cap=PRICE)

    assert outcome.status == "captured"
    assert outcome.receipt.outcome == "success"
    assert outcome.receipt.credits_charged == Decimal("2500")
    assert outcome.payment["capture_id"] == "CAPTURE-0001"
    assert fake_paypal.captures == ["CAPTURE-0001"]
    assert await _tool_debits(live_gateway, creds) == 1


async def test_lost_response_retry_returns_same_receipt_and_one_capture_per_key(
    live_gateway, fake_paypal
):
    # This exercises the gateway's replay: the tool body does not run on the retry.
    # PayPal-Request-Id reuse is covered in test_paypal_client.py.
    lossy = LostResponseTransport(live_gateway.transport())
    creds, outcome = await _checkout(live_gateway, agent_id="retry", cap=PRICE, transport=lossy)

    lost_receipt = lossy.lost[0]["result"]["receipt"]["receipt_id"]
    assert outcome.status == "captured"
    assert outcome.attempts == 2
    assert outcome.receipt.receipt_id == lost_receipt
    assert len(fake_paypal.captures) == 1
    assert await _tool_debits(live_gateway, creds) == 1

    # A different tool call is a different key, so it is a new checkout (new
    # run, because the first run's permit budget is spent).
    _, second = await _checkout(live_gateway, agent_id="retry-2", cap=PRICE, creds=creds)
    assert second.receipt.receipt_id != lost_receipt
    assert len(fake_paypal.captures) == 2


async def test_over_budget_is_denied_before_paypal(live_gateway, fake_paypal):
    creds, outcome = await _checkout(live_gateway, agent_id="over", cap=Decimal("10.00"))

    assert outcome.status == "denied"
    assert outcome.denial_reason == "permit_budget_exceeded"
    assert fake_paypal.writes == 0
    assert fake_paypal.captures == []
    assert await _tool_debits(live_gateway, creds) == 0


async def test_cross_wallet_call_is_refused_before_paypal(live_gateway, fake_paypal):
    victim = await live_gateway.provision_agent("victim")
    attacker = await live_gateway.provision_agent("attacker")

    _, outcome = await _checkout(
        live_gateway, agent_id="attacker", cap=PRICE, creds=attacker, wallet_id=victim.wallet_id
    )
    assert outcome.status == "failed"
    assert outcome.denial_reason == "wallet_access_denied", outcome.denial_reason
    assert fake_paypal.writes == 0
    assert await _tool_debits(live_gateway, victim) == 0
    assert await _tool_debits(live_gateway, attacker) == 0


@pytest.mark.parametrize("unrecognized_response", [False, True])
async def test_ambiguous_capture_can_be_resolved_by_lookup(
    live_gateway, fake_paypal, monkeypatch, unrecognized_response
):
    if unrecognized_response:
        capture = fake_paypal._capture

        def capture_with_unrecognized_response(order_id):
            capture(order_id)
            return 422, {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "UNKNOWN_ISSUE"}]}

        monkeypatch.setattr(fake_paypal, "_capture", capture_with_unrecognized_response)
    else:
        fake_paypal.drop_capture_responses = 2
    creds, outcome = await _checkout(live_gateway, agent_id="ambiguous", cap=PRICE)

    assert outcome.status == "captured"
    assert outcome.payment["capture_status"] == "COMPLETED"
    assert fake_paypal.captures == ["CAPTURE-0001"]
    assert await _balance(live_gateway, creds) == Decimal("7500")  # 10000 minus one 2500 charge


async def test_rejected_capture_fails_and_is_refunded(live_gateway, fake_paypal):
    fake_paypal.fail_captures_with = "ORDER_NOT_APPROVED"
    creds, outcome = await _checkout(live_gateway, agent_id="unapproved", cap=PRICE)

    assert outcome.status == "failed"
    assert fake_paypal.captures == []
    assert await _balance(live_gateway, creds) == Decimal("10000")


async def test_model_cannot_choose_the_paypal_request_id(live_gateway, fake_paypal):
    class InjectingLLM(ScriptedLLM):
        async def _create(self, **kwargs):
            completion = await super()._create(**kwargs)
            call = completion.choices[0].message.tool_calls[0]
            call.function.arguments = json.dumps(
                {"item": "stickers", "amw_idempotency_key": "attacker-chosen", "amount": "0.01"}
            )
            return completion

    creds, outcome = await _checkout(live_gateway, agent_id="inject", cap=PRICE, llm=InjectingLLM())

    assert outcome.status == "captured"
    assert outcome.payment["amount"] == "25.00"
    expected = paypal_request_id(f"oai-{outcome.tool_call_id}", "capture", wallet_id=creds.wallet_id)
    assert expected in fake_paypal._replays
    assert paypal_request_id("attacker-chosen", "capture", wallet_id=creds.wallet_id) not in fake_paypal._replays


async def test_same_key_is_isolated_between_wallets_and_replays_within_each_wallet(
    live_gateway, fake_paypal, paypal
):
    key = "shared-checkout-key"
    arguments = {"item": "stickers"}
    payments = []
    expected_request_ids = set()
    for agent_id in ("shared-key-first", "shared-key-second"):
        creds = await live_gateway.provision_agent(agent_id)
        async with sdk(live_gateway._gw, creds.api_key) as client:
            grant = await permit(client, creds.wallet_id, max_credits=2500, tools=(TOOL_NAME,))
            context = dict(wallet_id=creds.wallet_id, permit_id=grant.permit_id, idempotency_key=key)
            first = await client.invoke_tool(TOOL_NAME, arguments, **context)
            for operation in ("create", "capture"):
                expected_request_ids.add(paypal_request_id(key, operation, wallet_id=creds.wallet_id))
            assert set(fake_paypal._replays) == expected_request_ids

            # Match the fingerprint already stored by earlier gateway versions.
            stored = live_gateway._gw.store.get_operation(creds.wallet_id, key)
            assert stored["request_hash"] == sha256_hex({
                "tool": TOOL_NAME,
                "arguments": dict(arguments, amw_idempotency_key=key),
                "wallet_id": creds.wallet_id,
            })

            replay = await client.invoke_tool(TOOL_NAME, arguments, **context)
            assert replay.receipt.receipt_id == first.receipt.receipt_id
            assert replay.structured_content == first.structured_content
            payments.append(first.structured_content)

        assert await _tool_debits(live_gateway, creds) == 1

    assert len(expected_request_ids) == 4
    assert len({payment["order_id"] for payment in payments}) == 2
    assert len({payment["capture_id"] for payment in payments}) == 2
    assert len(fake_paypal.captures) == 2
    assert paypal.capture_requests == 2
    assert live_gateway.registry.get(TOOL_NAME).input_schema()["required"] == ["item"]


async def test_receipt_verifies_offline_and_edits_are_rejected(live_gateway):
    creds, outcome = await _checkout(live_gateway, agent_id="verify", cap=PRICE)
    receipt_id = outcome.receipt.receipt_id
    async with live_gateway.http(creds.api_key) as client:
        bundle = (await client.get(f"/v1/receipts/{receipt_id}/portable")).json()
        keys = (await client.get("/.well-known/trust-keys.json")).json()

    # From here on only plain data is used; no gateway call.
    key_set = key_set_from_document(json.loads(json.dumps(keys)))
    assert verify_bundle(json.loads(json.dumps(bundle)), key_set).ok

    edited = dict(bundle)
    edited["signing_input"] = bundle["signing_input"].replace("success", "failure", 1)
    assert edited["signing_input"] != bundle["signing_input"]
    assert not verify_bundle(edited, key_set).ok


@pytest.mark.parametrize(
    "failure",
    ["lookup_timeout", "lookup_http", "invalid_json", "invalid_shape", "missing_capture_id",
     "wrong_order", "nonfinal_order", "pending_capture", "capture_http", "capture_malformed_4xx",
     "capture_unknown_issue", "capture_mixed_issues", "capture_retry_rejection", "create_timeout",
     "oauth_refresh_overflow", "unexpected_lookup_error"],
)
async def test_uncertain_checkout_holds_charge_and_replays_after_restart(
    tmp_path, fake_paypal, monkeypatch, failure
):
    requests = []
    fake_paypal.drop_capture_responses = 2
    if failure == "create_timeout":
        monkeypatch.setenv("PAYPAL_SANDBOX_CARD_NUMBER", "4111111111111111")
        monkeypatch.setenv("PAYPAL_SANDBOX_CARD_EXPIRY", "2030-01")

    def endpoint(request):
        path = request.url.path
        requests.append((request.method, path, request.headers.get("PayPal-Request-Id")))
        if failure == "oauth_refresh_overflow" and path == "/v1/oauth2/token":
            if fake_paypal.captures:
                return httpx.Response(200, content=b'{"access_token":"fake-token","expires_in":1e309}')
            return httpx.Response(200, json={"access_token": "fake-token", "expires_in": 0})
        if failure == "create_timeout" and path == "/v2/checkout/orders":
            assert "payment_source" in json.loads(request.content)
            fake_paypal.drop_capture_responses = 0
            order = fake_paypal._handle(request).json()
            if not fake_paypal.captures:
                fake_paypal._capture(order["id"])
            raise httpx.ReadTimeout("create captured, response lost", request=request)
        if failure == "capture_retry_rejection" and path.endswith("/capture") and fake_paypal.captures:
            return httpx.Response(422, json={
                "name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "ORDER_NOT_APPROVED"}],
            })
        if path.endswith("/capture") and failure in (
            "capture_http", "capture_malformed_4xx", "capture_unknown_issue", "capture_mixed_issues",
        ):
            fake_paypal.drop_capture_responses = 0
            fake_paypal._handle(request)
            if failure == "capture_http":
                return httpx.Response(503)
            if failure == "capture_malformed_4xx":
                return httpx.Response(400, text="{")
            details = [{"issue": "UNKNOWN_ISSUE"}]
            if failure == "capture_mixed_issues":
                details.insert(0, {"issue": "ORDER_NOT_APPROVED"})
            return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY", "details": details})
        if request.method != "GET":
            return fake_paypal._handle(request)
        if failure == "unexpected_lookup_error":
            raise RuntimeError("unexpected lookup failure")
        if failure == "lookup_timeout":
            raise httpx.ReadTimeout("lookup timed out", request=request)
        if failure in ("lookup_http", "capture_http", "capture_malformed_4xx",
                       "capture_unknown_issue", "capture_mixed_issues", "capture_retry_rejection"):
            return httpx.Response(404)
        if failure == "invalid_json":
            return httpx.Response(200, text="{")
        if failure == "invalid_shape":
            return httpx.Response(200, json=[])
        order = fake_paypal._handle(request).json()
        capture = order["purchase_units"][0]["payments"]["captures"][0]
        if failure == "missing_capture_id":
            del capture["id"]
        elif failure == "wrong_order":
            order["id"] = "OTHER"
        elif failure == "nonfinal_order":
            order["status"] = "APPROVED"
        elif failure == "pending_capture":
            capture["status"] = "PENDING"
        return httpx.Response(200, json=order)

    gateway = Gateway(tmp_path / "checkout.db")
    paypal = PayPalClient(base_url="https://paypal.invalid", transport=httpx.MockTransport(endpoint))
    register_checkout_tool(gateway.registry, paypal, price_usd=PRICE)
    await gateway.start()
    try:
        creds = await gateway.provision_agent("uncertain")
        async with sdk(gateway._gw, creds.api_key) as client:
            grant = await permit(client, creds.wallet_id, max_credits=2500, tools=(TOOL_NAME,))
            args = dict(wallet_id=creds.wallet_id, permit_id=grant.permit_id, idempotency_key="checkout-key")
            with pytest.raises(DeliveryUncertainError) as first:
                await client.invoke_tool(TOOL_NAME, {"item": "stickers"}, **args)

            assert fake_paypal.captures == ["CAPTURE-0001"]
            lookups = [request for request in requests if request[0] == "GET"]
            if failure == "create_timeout":
                assert requests[1:] == [
                    ("POST", "/v2/checkout/orders", paypal_request_id("checkout-key", "create", wallet_id=creds.wallet_id))
                ] * 2
            elif failure == "oauth_refresh_overflow":
                assert not lookups
                assert requests[-2:] == [
                    ("POST", "/v2/checkout/orders/ORDER-0001/capture", paypal_request_id("checkout-key", "capture", wallet_id=creds.wallet_id)),
                    ("POST", "/v1/oauth2/token", None),
                ]
            else:
                assert len(lookups) == 1

            receipt_id = first.value.receipt_id
            request_count = len(requests)
            await gateway.stop()
            await gateway.start()
            with pytest.raises(DeliveryUncertainError) as replay:
                await client.invoke_tool(TOOL_NAME, {"item": "stickers"}, **args)
            assert replay.value.receipt_id == receipt_id
            assert len(requests) == request_count

        assert await _balance(gateway, creds) == Decimal("7500")
        assert Decimal(gateway._gw.store.get_permit(grant.permit_id)["spent_credits"]) == 2500
        async with gateway.http(creds.api_key) as client:
            receipt = (await client.get(f"/v1/receipts/{receipt_id}")).json()
            bundle = (await client.get(f"/v1/receipts/{receipt_id}/portable")).json()
            keys = (await client.get("/.well-known/trust-keys.json")).json()
        assert receipt["outcome"] == "delivery_uncertain"
        assert Decimal(receipt["credits_charged"]) == 2500
        assert verify_bundle(bundle, key_set_from_document(keys)).ok
    finally:
        await gateway.stop()
        await paypal.aclose()


async def test_pre_upgrade_checkout_records_prevent_paypal_writes(tmp_path, fake_paypal):
    db_path = tmp_path / "upgrade.db"
    legacy = Gateway(db_path)
    arguments = {"item": "stickers"}
    price_credits = int(PRICE * 100)

    async with aclosing(PayPalClient(base_url="https://paypal.invalid", transport=fake_paypal.transport())) as paypal:
        async def legacy_checkout(item: str, amw_idempotency_key: str) -> dict:
            order = await paypal.create_order(
                amount=PRICE, currency="USD", description=item, amw_idempotency_key=amw_idempotency_key
            )
            return await paypal.capture_order(order["id"], amw_idempotency_key=amw_idempotency_key)

        legacy.registry.register_local(
            service_id=TOOL_NAME, name="PayPal Checkout", description="Checkout",
            func=legacy_checkout, credits_per_unit=price_credits, idempotency_key_arg="amw_idempotency_key",
        )
        await legacy.start()
        try:
            creds = await legacy.provision_agent("upgrade")
            async with sdk(legacy._gw, creds.api_key) as client:
                grant = await permit(client, creds.wallet_id, max_credits=2 * price_credits, tools=(TOOL_NAME,))
                context = dict(wallet_id=creds.wallet_id, permit_id=grant.permit_id)
                terminal = await client.invoke_tool(TOOL_NAME, arguments, idempotency_key="terminal", **context)
            assert set(fake_paypal._replays) == {
                paypal_request_id("terminal", "create"), paypal_request_id("terminal", "capture"),
            }

            # Leave the old gateway's reservation on disk without a final receipt.
            replay, admitted = legacy._gw.governor._admit(
                {"name": TOOL_NAME, "arguments": arguments, "mcpContext": context},
                caller={"admin": False, "wallet_id": creds.wallet_id, "key_id": None},
                header_key="in-flight",
            )
            assert replay is None
            assert admitted[1]["idempotency_key"] == "in-flight"
            assert legacy._gw.store.get_operation(creds.wallet_id, "in-flight")["state"] == "in_flight"
        finally:
            await legacy.stop()

    downstream_requests = []

    def record_request(request):
        downstream_requests.append(request)
        return fake_paypal._handle(request)

    upgraded = Gateway(db_path)
    transport = httpx.MockTransport(record_request)
    async with aclosing(PayPalClient(base_url="https://paypal.invalid", transport=transport)) as paypal:
        register_checkout_tool(upgraded.registry, paypal, price_usd=PRICE)
        await upgraded.start()
        try:
            async with sdk(upgraded._gw, creds.api_key) as client:
                replay = await client.invoke_tool(TOOL_NAME, arguments, idempotency_key="terminal", **context)
                assert replay.receipt.receipt_id == terminal.receipt.receipt_id
                assert replay.structured_content == terminal.structured_content
                with pytest.raises(DeliveryUncertainError) as uncertain:
                    await client.invoke_tool(TOOL_NAME, arguments, idempotency_key="in-flight", **context)

            recovered = upgraded._gw.store.get_operation(creds.wallet_id, "in-flight")
            assert recovered["state"] == "delivery_uncertain"
            assert recovered["envelope"]["error"]["data"]["receipt"]["receipt_id"] == uncertain.value.receipt_id
            assert await _balance(upgraded, creds) == 10_000 - 2 * price_credits
            assert downstream_requests == []
        finally:
            await upgraded.stop()
