"""Offline checkout boundary tests with real mini-gateway receipts and debits."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx
import pytest
from b2a_sdk.errors import APIError, DeliveryUncertainError, IdempotencyConflictError
from b2a_sdk.receipt_verifier import key_set_from_document, verify_bundle

from gateway import Gateway
from paypal_client import PayPalClient, PayPalError, paypal_request_id
from paypal_tool import TOOL_NAME, register_checkout_tool

from .conftest import PRICE
from .test_governed_checkout import _balance, _checkout
from .test_mini_gateway import permit, sdk


async def _prepare(gw, actor, key="purchase", item="stickers"):
    creds = await gw.provision_agent(actor)
    async with sdk(gw._gw, creds.api_key) as client:
        grant = await permit(client, creds.wallet_id, max_credits=2500, tools=[TOOL_NAME])
    return creds, {
        "wallet_id": creds.wallet_id,
        "permit_id": grant.permit_id,
        "idempotency_key": key,
        "arguments": {"item": item},
    }


async def _invoke(gw, creds, args):
    async with sdk(gw._gw, creds.api_key) as client:
        return await client.invoke_tool(TOOL_NAME, **args)


async def test_local_key_is_scoped_to_wallet_and_operation(live_gateway, fake_paypal):
    gw = live_gateway
    provider_ids = set()
    for item in ("stickers", "badges"):
        creds, args = await _prepare(gw, item, item=item)
        first = await _invoke(gw, creds, args)
        op = gw._gw.store.get_operation(creds.wallet_id, "purchase")
        provider_ids.add(op["provider_operation_id"])
        for action in ("create", "capture"):
            assert paypal_request_id(op["provider_operation_id"], action) in fake_paypal._replays
        order = fake_paypal.orders[first.structured_content["order_id"]]
        assert order["purchase_units"][0]["description"] == item
        assert (await _invoke(gw, creds, args)).receipt == first.receipt
        with pytest.raises(IdempotencyConflictError):
            await _invoke(gw, creds, dict(args, arguments={"item": "other"}))
        assert await _balance(gw, creds) == 7500
    assert len(provider_ids) == len(fake_paypal.captures) == 2
    assert fake_paypal.writes == 4


async def test_merchant_namespace_uses_client_id_not_secret(monkeypatch, fake_paypal):
    async def scope():
        client = PayPalClient(sandbox=True, transport=fake_paypal.transport())
        await client.aclose()
        return client.merchant_scope

    first = await scope()
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "rotated")
    assert first == await scope()
    monkeypatch.setenv("PAYPAL_CLIENT_ID", "second-sandbox-app")
    assert first != await scope()


async def test_old_operations_replay_or_recover_without_new_provider_ids(tmp_path, paypal, fake_paypal):
    gw = Gateway(tmp_path / "old.db")
    await gw.start()
    register_checkout_tool(gw.registry, paypal, price_usd=PRICE)
    tool = gw.registry.get(TOOL_NAME)
    # Exercise the old key derivation and schema with a genuine stored checkout.
    scope = tool.provider_scope
    tool.provider_scope = None
    creds, args = await _prepare(gw, "old")
    first = await _invoke(gw, creds, args)
    assert paypal_request_id("purchase", "capture") in fake_paypal._replays
    pending, other = await _prepare(gw, "cut")
    gw._gw.governor._admit(
        {"name": TOOL_NAME, "arguments": other["arguments"], "mcpContext": other},
        caller={"admin": False, "wallet_id": pending.wallet_id},
        header_key=None,
    )
    gw._gw.store._conn.execute("ALTER TABLE operations DROP COLUMN provider_operation_id")
    await gw.stop()
    tool.provider_scope = scope
    await gw.start()
    try:
        assert (await _invoke(gw, creds, args)).receipt == first.receipt
        with pytest.raises(DeliveryUncertainError):
            await _invoke(gw, pending, other)
        for actor in (creds, pending):
            assert gw._gw.store.get_operation(actor.wallet_id, "purchase")["provider_operation_id"] is None
        assert fake_paypal.writes == 2
    finally:
        await gw.stop()


@pytest.mark.parametrize("failure", ["timeout", "oauth", "status", "malformed"])
@pytest.mark.parametrize("reply", ["lost", "unknown_issue", "mixed_issues", "malformed_4xx"])
async def test_lost_capture_with_inconclusive_lookup_is_signed_and_replayed(
    live_gateway, fake_paypal, paypal, monkeypatch, failure, reply
):
    gw = live_gateway
    if reply == "lost":
        fake_paypal.drop_capture_responses = 2
    else:
        original_post = paypal._http.post

        async def unrecognized(path, **kwargs):
            response = await original_post(path, **kwargs)
            if not path.endswith("/capture"):
                return response
            if reply == "malformed_4xx":
                return httpx.Response(400, content=b"{")
            details = [{"issue": "UNKNOWN_ISSUE"}]
            if reply == "mixed_issues":
                details.insert(0, {"issue": "ORDER_NOT_APPROVED"})
            return httpx.Response(422, json={"name": "UNPROCESSABLE_ENTITY", "details": details})

        monkeypatch.setattr(paypal._http, "post", unrecognized)
    original = paypal.get_order

    async def inconclusive(order_id):
        if failure == "timeout":
            raise httpx.ReadTimeout("lost status response")
        if failure == "oauth":
            raise PayPalError("OAuth failed", status_code=401)
        result = await original(order_id)
        if failure == "status":
            return dict(result, status="APPROVED")
        return {"id": order_id}

    monkeypatch.setattr(paypal, "get_order", inconclusive)
    creds, args = await _prepare(gw, "uncertain")
    with pytest.raises(DeliveryUncertainError) as first:
        await _invoke(gw, creds, args)
    store = gw._gw.store
    op = store.get_operation(creds.wallet_id, "purchase")
    receipt, bundle = store.get_receipt(first.value.receipt_id)
    assert op["state"] == receipt["outcome"] == "delivery_uncertain"
    assert op["envelope"]["error"]["data"]["provider_reference"] in fake_paypal.orders
    assert Decimal(receipt["credits_charged"]) == 2500
    assert verify_bundle(bundle, key_set_from_document(gw._gw.signer.key_set_document())).ok
    assert len(fake_paypal.captures) == 1
    writes = fake_paypal.writes
    monkeypatch.setattr(paypal, "get_order", original)
    await gw.stop()
    await gw.start()
    with pytest.raises(DeliveryUncertainError) as retry:
        await _invoke(gw, creds, args)
    assert retry.value.receipt_id == first.value.receipt_id
    assert fake_paypal.writes == writes
    assert await _balance(gw, creds) == 7500
    store = gw._gw.store
    assert Decimal(store.get_permit(args["permit_id"])["spent_credits"]) == 2500
    assert [e["action"] for e in store.ledger(creds.wallet_id)] == ["provision", "charge"]


@pytest.mark.parametrize(
    "mode",
    [
        "amount",
        "currency",
        "missing_id",
        "blank_id",
        "pending",
        "wrong_order",
        "wrong_capture_order",
        "missing_order",
        "duplicate",
        "order_amount",
        "missing_amount",
        "invalid_amount",
        "no_amounts",
        "excess_precision",
        "null_unit_amount",
    ],
)
async def test_unverified_capture_never_becomes_signed_success(live_gateway, fake_paypal, monkeypatch, mode):
    original = fake_paypal._capture

    def change(order_id):
        status, order = original(order_id)
        unit = order["purchase_units"][0]
        captures = unit["payments"]["captures"]
        capture = captures[0]
        if mode == "amount":
            capture["amount"] = dict(capture["amount"], value="12.50")
        elif mode == "currency":
            capture["amount"] = dict(capture["amount"], currency_code="EUR")
        elif mode == "missing_id":
            del capture["id"]
        elif mode == "blank_id":
            capture["id"] = " "
        elif mode == "pending":
            capture["status"] = "PENDING"
        elif mode == "wrong_order":
            order["id"] += "-other"
        elif mode == "wrong_capture_order":
            capture["supplementary_data"] = {"related_ids": {"order_id": order_id + "-other"}}
        elif mode == "missing_order":
            del order["id"]
        elif mode == "duplicate":
            captures.append(capture)
        elif mode == "order_amount":
            unit["amount"] = dict(unit["amount"], value="1.00")
        elif mode == "missing_amount":
            del capture["amount"]
        elif mode == "invalid_amount":
            capture["amount"] = dict(capture["amount"], value="NaN")
        elif mode == "no_amounts":
            del unit["amount"], capture["amount"]
        elif mode == "excess_precision":
            del unit["amount"]
            capture["amount"] = dict(capture["amount"], value="25.000")
        elif mode == "null_unit_amount":
            unit["amount"] = None
        return status, order

    monkeypatch.setattr(fake_paypal, "_capture", change)
    creds, result = await _checkout(live_gateway, agent_id="validate", cap=PRICE)
    assert result.status == result.receipt.outcome == "delivery_uncertain"
    assert result.payment is None
    assert result.attempts == len(fake_paypal.captures) == 1
    assert await _balance(live_gateway, creds) == 7500


@pytest.mark.parametrize("source", ["create", "capture", "lookup"])
async def test_completed_capture_without_unit_total(live_gateway, fake_paypal, paypal, monkeypatch, source):
    original_capture = fake_paypal._capture

    def capture(order_id):
        status, order = original_capture(order_id)
        del order["purchase_units"][0]["amount"]
        return status, order

    monkeypatch.setattr(fake_paypal, "_capture", capture)
    if source == "create":
        original_create = fake_paypal._create

        def create(body):
            _, order = original_create(body)
            return capture(order["id"])

        monkeypatch.setattr(fake_paypal, "_create", create)
    elif source == "lookup":
        fake_paypal.drop_capture_responses = 2

    creds, outcome = await _checkout(live_gateway, agent_id="verified-total", cap=PRICE)
    assert outcome.status == "captured"
    assert outcome.payment["amount"] == "25.00"
    assert outcome.payment["currency"] == "USD"
    assert fake_paypal.captures == [outcome.payment["capture_id"]]
    assert paypal.capture_requests == {"create": 0, "capture": 1, "lookup": 2}[source]
    assert await _balance(live_gateway, creds) == 7500


async def test_missing_total_before_capture_stops_dispatch(live_gateway, fake_paypal, paypal, monkeypatch):
    original_create = fake_paypal._create

    def create(body):
        status, order = original_create(body)
        del order["purchase_units"][0]["amount"]
        return status, order

    monkeypatch.setattr(fake_paypal, "_create", create)
    _, outcome = await _checkout(live_gateway, agent_id="missing-total", cap=PRICE)
    assert outcome.status == "delivery_uncertain"
    assert paypal.capture_requests == 0
    assert not fake_paypal.captures


@pytest.mark.parametrize("mode", ["lost", "completed", "amount"])
async def test_create_can_capture_in_one_step(live_gateway, fake_paypal, paypal, monkeypatch, mode):
    original = fake_paypal._create

    def create(body):
        _, order = original(body)
        status, result = fake_paypal._capture(order["id"])
        if mode == "amount":
            capture = result["purchase_units"][0]["payments"]["captures"][0]
            capture["amount"] = dict(capture["amount"], value="15.00")
        return status, result

    monkeypatch.setattr(fake_paypal, "_create", create)
    if mode == "lost":
        original_post = paypal._http.post

        async def lost(*args, **kwargs):
            response = await original_post(*args, **kwargs)
            if args[0] == "/v2/checkout/orders":
                raise httpx.ReadTimeout("lost create response")
            return response

        monkeypatch.setattr(paypal._http, "post", lost)
    creds, outcome = await _checkout(live_gateway, agent_id="one-step", cap=PRICE)
    assert len(fake_paypal.captures) == 1
    assert paypal.capture_requests == 0
    assert await _balance(live_gateway, creds) == 7500
    assert outcome.status == ("captured" if mode == "completed" else "delivery_uncertain")


@pytest.mark.parametrize("reply", ["declined", "created", "malformed", "completed"])
async def test_card_create_retry_after_lost_capture(live_gateway, fake_paypal, paypal, monkeypatch, reply):
    original_create = fake_paypal._create
    original_post = paypal._http.post
    monkeypatch.setattr(paypal, "_card_number", "offline-placeholder")
    monkeypatch.setattr(paypal, "_card_expiry", "offline-placeholder")
    requests = []

    def create(body):
        assert "card" in body["payment_source"]
        _, order = original_create(body)
        return fake_paypal._capture(order["id"])

    async def post(path, **kwargs):
        response = await original_post(path, **kwargs)
        if path != "/v2/checkout/orders":
            return response
        requests.append(kwargs["headers"]["PayPal-Request-Id"])
        if len(requests) == 1:
            raise httpx.ReadTimeout("lost card payment reply")
        order = response.json()
        unit = order["purchase_units"][0]
        if reply == "declined":
            unit["payments"]["captures"][0]["status"] = "DECLINED"
        elif reply in ("created", "malformed"):
            if reply == "malformed":
                order["id"] = "invalid order reference"
            order["status"] = "CREATED"
            del unit["payments"]
        return httpx.Response(200, json=order)

    monkeypatch.setattr(fake_paypal, "_create", create)
    monkeypatch.setattr(paypal._http, "post", post)
    creds, args = await _prepare(live_gateway, "card-retry")
    if reply == "completed":
        result = await _invoke(live_gateway, creds, args)
        assert result.receipt.outcome == "success"
    else:
        with pytest.raises(DeliveryUncertainError) as first:
            await _invoke(live_gateway, creds, args)
        with pytest.raises(DeliveryUncertainError) as replay:
            await _invoke(live_gateway, creds, args)
        assert first.value.receipt_id == replay.value.receipt_id
        store = live_gateway._gw.store
        assert Decimal(store.get_permit(args["permit_id"])["spent_credits"]) == 2500
        op = store.get_operation(creds.wallet_id, "purchase")
        data = op["envelope"]["error"]["data"]
        if reply == "malformed":
            assert "provider_reference" not in data
        else:
            assert data["provider_reference"] in fake_paypal.orders
    assert len(requests) == 2 and requests[0] == requests[1]
    assert len(fake_paypal.captures) == 1
    assert paypal.capture_requests == 0
    assert await _balance(live_gateway, creds) == 7500


async def test_restart_during_capture_cannot_sign_a_second_outcome(live_gateway, fake_paypal, paypal, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    original = paypal.capture_order

    async def blocked(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await asyncio.wait_for(release.wait(), 5)
        return result

    monkeypatch.setattr(paypal, "capture_order", blocked)
    creds, args = await _prepare(live_gateway, "in-progress")
    task = asyncio.create_task(_invoke(live_gateway, creds, args))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        await live_gateway.start()
        with pytest.raises(IdempotencyConflictError, match="idempotency_in_progress"):
            await _invoke(live_gateway, creds, args)
    finally:
        release.set()
        first = await task
    assert first.receipt.outcome == "success"
    assert (await _invoke(live_gateway, creds, args)).receipt == first.receipt
    assert len(fake_paypal.captures) == 1


@pytest.mark.parametrize(
    "mode", ["server_error", "retry_declined", "retry_conflict", "bad_json", "duplicate_fields"]
)
async def test_ambiguous_http_reply_requires_readback(live_gateway, paypal, fake_paypal, monkeypatch, mode):
    original = paypal._http.post
    attempts = 0

    async def post(path, **kwargs):
        nonlocal attempts
        if not path.endswith("/capture"):
            return await original(path, **kwargs)
        attempts += 1
        if attempts == 1:
            await original(path, **kwargs)
        if mode == "server_error":
            return httpx.Response(500, json={"name": "INTERNAL_SERVER_ERROR"})
        if mode == "bad_json":
            return httpx.Response(200, content=b"")
        if mode == "duplicate_fields":
            return httpx.Response(200, content=b'{"status":"DECLINED","status":"COMPLETED"}')
        if attempts == 1:
            raise httpx.ReadTimeout("lost initial reply")
        if mode == "retry_conflict":
            from copy import deepcopy

            order = deepcopy(next(iter(fake_paypal.orders.values())))
            order["purchase_units"][0]["payments"]["captures"][0]["status"] = "DECLINED"
            return httpx.Response(200, json=order)
        return httpx.Response(
            422,
            json={
                "name": "UNPROCESSABLE_ENTITY",
                "details": [{"issue": "ORDER_NOT_APPROVED"}],
            },
        )

    monkeypatch.setattr(paypal._http, "post", post)
    creds, outcome = await _checkout(live_gateway, agent_id="recover-http", cap=PRICE)
    assert outcome.status == "captured"
    assert outcome.payment["capture_id"] == fake_paypal.captures[0]
    assert len(fake_paypal.captures) == paypal.distinct_captures == 1
    assert await _balance(live_gateway, creds) == 7500


async def test_decline_refunds_once_and_restores_permit(live_gateway, fake_paypal):
    fake_paypal.fail_captures_with = "INSTRUMENT_DECLINED"
    creds, args = await _prepare(live_gateway, "decline")
    receipts = []
    for _ in range(2):
        with pytest.raises(APIError, match="tool_failed") as failure:
            await _invoke(live_gateway, creds, args)
        receipt = failure.value.payload["result"]["receipt"]
        assert receipt["outcome"] == "tool_error"
        assert Decimal(receipt["credits_charged"]) == 0
        receipts.append(receipt)
    assert receipts[0] == receipts[1]
    store = live_gateway._gw.store
    assert [e["action"] for e in store.ledger(creds.wallet_id)] == ["provision", "charge", "refund"]
    assert Decimal(store.get_permit(args["permit_id"])["spent_credits"]) == 0
    assert fake_paypal.writes == 2
    assert not fake_paypal.captures


async def test_failed_recovery_does_not_announce_started(tmp_path, monkeypatch):
    from mini_gateway.governance import Governor

    gw = Gateway(tmp_path / "failed-start.db")

    def fail(self):
        raise RuntimeError("recovery interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Governor, "recover", fail)
        with pytest.raises(RuntimeError, match="recovery interrupted"):
            await gw.start()
    assert gw._gw.store is None
    assert gw._gw.governor is None
    await gw.start()
    await gw.stop()
