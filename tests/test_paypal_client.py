from __future__ import annotations

import hashlib
from decimal import Decimal

import httpx
import pytest

from fakes import FakePayPal
from paypal_client import PayPalClient, PayPalError, paypal_request_id


def test_request_id_is_a_stable_hash_of_the_amw_key():
    key = "oai-call_abc123"
    assert paypal_request_id(key, "capture") == hashlib.sha256(b"capture:" + key.encode()).hexdigest()
    assert paypal_request_id(key, "capture") == paypal_request_id(key, "capture")
    assert paypal_request_id(key, "create") != paypal_request_id(key, "capture")
    assert paypal_request_id("oai-call_other", "capture") != paypal_request_id(key, "capture")


def test_blank_key_is_refused():
    with pytest.raises(ValueError):
        paypal_request_id("  ", "capture")


def test_network_requires_explicit_opt_in():
    with pytest.raises(PayPalError, match="sandbox=True"):
        PayPalClient()


def test_missing_credentials_refused(monkeypatch):
    monkeypatch.delenv("PAYPAL_CLIENT_SECRET")
    with pytest.raises(PayPalError):
        PayPalClient(sandbox=True)


@pytest.mark.parametrize(
    "url",
    [
        "http://api-m.sandbox.paypal.com", "https://paypal.com.attacker.example", "https://example.com",
        "https://api-m.paypal.com", "https://paypal.com", "https://sandbox.paypal.com",
        "https://api-m.sandbox.paypal.com:8443", "https://user@api-m.sandbox.paypal.com",
        "https://api-m.sandbox.paypal.com/path", "https://api-m.sandbox.paypal.com?query=1",
        "https://api-m.sandbox.paypal.com#fragment", "https://paypal.invalid", "",
    ],
)
def test_wrong_origin_refused_before_oauth(monkeypatch, url):
    monkeypatch.setenv("PAYPAL_BASE_URL", url)
    with pytest.raises(PayPalError, match="sandbox origin"):
        PayPalClient(sandbox=True)


@pytest.mark.parametrize("url", [None, "https://api-m.sandbox.paypal.com/"])
async def test_sandbox_host_accepted(url):
    client = PayPalClient(sandbox=True, base_url=url)
    assert client._http.base_url == httpx.URL(url or "https://api-m.sandbox.paypal.com")
    await client.aclose()


async def test_only_offline_mock_transport_allows_fake_origin():
    transport = httpx.AsyncHTTPTransport()
    try:
        with pytest.raises(PayPalError, match="sandbox origin"):
            PayPalClient(base_url="https://paypal.invalid", transport=transport)
        with pytest.raises(PayPalError, match="sandbox origin"):
            PayPalClient(base_url="https://api-m.paypal.com", transport=FakePayPal().transport())
    finally:
        await transport.aclose()


def test_card_number_without_expiry_refused(monkeypatch):
    monkeypatch.setenv("PAYPAL_SANDBOX_CARD_NUMBER", "4111111111111111")
    monkeypatch.delenv("PAYPAL_SANDBOX_CARD_EXPIRY", raising=False)
    with pytest.raises(PayPalError, match="EXPIRY"):
        PayPalClient(sandbox=True)


async def test_secret_not_exposed_in_repr_or_errors():
    fake = FakePayPal()
    client = PayPalClient(sandbox=True, transport=fake.transport())
    assert "test-client-secret-do-not-log" not in repr(client)
    with pytest.raises(PayPalError) as excinfo:
        await client.capture_order("ORDER-missing", amw_idempotency_key="oai-call_x")
    assert "test-client-secret-do-not-log" not in str(excinfo.value)
    await client.aclose()


async def test_capture_timeout_retry_reuses_request_id_and_captures_once():
    fake = FakePayPal()
    client = PayPalClient(base_url="https://paypal.invalid", transport=fake.transport())
    key = "oai-call_timeout"
    order = await client.create_order(
        amount=Decimal("25.00"), currency="USD", description="stickers", amw_idempotency_key=key
    )
    fake.drop_capture_responses = 1

    captured = await client.capture_order(order["id"], amw_idempotency_key=key)

    assert captured["status"] == "COMPLETED"
    assert fake.captures == ["CAPTURE-0001"]
    assert client.distinct_captures == 1
    await client.aclose()


@pytest.mark.parametrize(
    "payload",
    [b"{", b"[]", b'{"expires_in":3600}', b'{"access_token":"fake-token","expires_in":1e309}'],
)
async def test_malformed_oauth_is_a_typed_error_and_leaves_token_unset(payload):
    import httpx

    def endpoint(request):
        assert request.url.path == "/v1/oauth2/token"
        return httpx.Response(200, content=payload)

    client = PayPalClient(base_url="https://paypal.invalid", transport=httpx.MockTransport(endpoint))
    try:
        with pytest.raises(PayPalError, match="Malformed PayPal OAuth response"):
            await client.capture_order("ORDER-0001", amw_idempotency_key="oauth-test")
        assert client._token is None
    finally:
        await client.aclose()
