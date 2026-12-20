"""Minimal PayPal Orders v2 client for the sandbox.

Sandbox credentials come only from the environment (PAYPAL_CLIENT_ID and
PAYPAL_CLIENT_SECRET). They are never logged, never put in exception text and
never shown by repr().

Every write carries a PayPal-Request-Id derived from the scoped AMW operation,
so a retry of the same governed action reaches PayPal with the same request
id and PayPal returns the original result instead of acting again.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from decimal import Decimal
from typing import Any

import httpx

SANDBOX_BASE_URL = "https://api-m.sandbox.paypal.com"

# Provider fields can contain arbitrary text. Only these Orders API names
# are safe to expose to callers or include in an exception message.
_SAFE_ERROR_NAMES = frozenset({
    "AUTHENTICATION_FAILURE",
    "INTERNAL_SERVER_ERROR",
    "INVALID_REQUEST",
    "NOT_AUTHORIZED",
    "RATE_LIMIT_REACHED",
    "RESOURCE_NOT_FOUND",
    "SERVICE_UNAVAILABLE",
    "UNPROCESSABLE_ENTITY",
})


class PayPalError(Exception):
    """A PayPal call failed. Never include credentials or response bodies."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        ambiguous: bool = False,
        name: object = None,
        order_id: object = None,
    ) -> None:
        self.name = name if isinstance(name, str) and name in _SAFE_ERROR_NAMES else None
        super().__init__(f"{message} ({self.name})" if self.name else message)
        self.status_code = status_code
        # Keep a bounded reconciliation reference out of the exception text.
        self.order_id = (
            order_id if isinstance(order_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", order_id) else None
        )
        # True when we cannot rule out a completed side effect.
        self.ambiguous = ambiguous


def paypal_request_id(amw_idempotency_key: str, operation: str) -> str:
    """PayPal-Request-Id for one PayPal write made under one AMW operation.

    A SHA-256 hash of the injected operation ID. The operation name is mixed in
    because create-order and capture are different PayPal calls: reusing one
    request id for both could make PayPal answer the capture with the cached
    create-order response.
    """
    key = amw_idempotency_key.strip()
    if not key:
        raise ValueError("amw_idempotency_key must not be blank")
    return hashlib.sha256(f"{operation}:{key}".encode()).hexdigest()


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate PayPal response field")
    return result


class PayPalClient:
    """Sandbox OAuth, create order, capture order.

    Network calls require an explicit ``sandbox=True``. The offline demo
    uses a mock transport and never loads sandbox credentials.
    Network timeouts on a write are retried with the same PayPal-Request-Id.
    """

    def __init__(
        self,
        *,
        sandbox: bool = False,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        max_attempts: int = 2,
    ) -> None:
        if base_url is None:
            base_url = os.environ.get("PAYPAL_BASE_URL", SANDBOX_BASE_URL)
        offline = isinstance(transport, httpx.MockTransport) and base_url == "https://paypal.invalid"
        if offline and not sandbox:
            client_id, client_secret = "offline-placeholder-id", "offline-placeholder-secret"
            self._card_number = self._card_expiry = ""
        else:
            if base_url not in (SANDBOX_BASE_URL, SANDBOX_BASE_URL + "/"):
                raise PayPalError(f"PAYPAL_BASE_URL must be the sandbox origin {SANDBOX_BASE_URL}")
            if sandbox is not True:
                raise PayPalError("PayPal network access requires sandbox=True")
            client_id = os.environ.get("PAYPAL_CLIENT_ID", "").strip()
            client_secret = os.environ.get("PAYPAL_CLIENT_SECRET", "").strip()
            if not client_id or not client_secret:
                raise PayPalError("PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET must be set")
            self._card_number = os.environ.get("PAYPAL_SANDBOX_CARD_NUMBER", "").strip()
            self._card_expiry = os.environ.get("PAYPAL_SANDBOX_CARD_EXPIRY", "").strip()
            if self._card_number and not self._card_expiry:
                raise PayPalError("PAYPAL_SANDBOX_CARD_EXPIRY must be set with the card number")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        # The sandbox app identifies the configured merchant. Never persist
        # credentials in the operation table.
        self.merchant_scope = "paypal:" + hashlib.sha256(client_id.encode()).hexdigest()
        self._auth = (client_id, client_secret)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
        )
        self._max_attempts = max_attempts
        self._token: str | None = None
        self._token_expires_at = 0.0
        # Evidence for the demo, including completed captures found by GET.
        self.capture_ids: list[str] = []
        self.capture_requests = 0

    def __repr__(self) -> str:
        return f"PayPalClient(base_url={str(self._http.base_url)!r})"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token
        response = await self._http.post(
            "/v1/oauth2/token",
            auth=self._auth,
            data={"grant_type": "client_credentials"},
        )
        if response.status_code != 200:
            raise PayPalError("PayPal OAuth failed", status_code=response.status_code)
        try:
            body = response.json(object_pairs_hook=_unique_fields)
            if not isinstance(body, dict):
                raise ValueError("expected an OAuth object")
            token = body.get("access_token")
            if not isinstance(token, str) or not token.strip():
                raise ValueError("missing access token")
            # Refresh a minute early so a token never expires mid-request.
            expires_at = time.monotonic() + max(int(body.get("expires_in", 0)) - 60, 0)
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise PayPalError("Malformed PayPal OAuth response") from None
        self._token, self._token_expires_at = token, expires_at
        return token

    async def _post(self, path: str, *, request_id: str, json: dict[str, Any]) -> dict[str, Any]:
        # OAuth is always resolved before this write, outside the retry loop.
        try:
            token = await self._access_token()
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise PayPalError("PayPal OAuth failed before dispatch") from exc
        headers = {
            "Authorization": f"Bearer {token}",
            "PayPal-Request-Id": request_id,
            "Prefer": "return=representation",
        }
        for attempt in range(1, self._max_attempts + 1):
            try:
                if path.endswith("/capture"):
                    self.capture_requests += 1
                response = await self._http.post(path, headers=headers, json=json)
                break
            except httpx.TransportError:
                # Same PayPal-Request-Id on the retry, so PayPal replays.
                if attempt == self._max_attempts:
                    raise PayPalError(f"PayPal unreachable on {path}", ambiguous=True) from None
        # A refusal on a retry cannot rule out a previous successful write.
        result = self._check(path, response, first_write=attempt == 1)
        if attempt > 1 and not completed_capture_id(result):
            if path.endswith("/capture"):
                raise PayPalError("Inconclusive PayPal capture retry", ambiguous=True)
            # An order with a card can capture during creation. After a lost
            # reply, neither a decline nor a stale CREATED state rules that out.
            if "payment_source" in json:
                raise PayPalError(
                    "Inconclusive PayPal card order retry", ambiguous=True, order_id=result.get("id")
                )
        return result

    async def get_order(self, order_id: str) -> dict[str, Any]:
        token = await self._access_token()
        path = f"/v2/checkout/orders/{order_id}"
        response = await self._http.get(path, headers={"Authorization": f"Bearer {token}"})
        return self._check(path, response)

    def _check(self, path: str, response: httpx.Response, *, first_write: bool = False) -> dict[str, Any]:
        try:
            body = response.json(object_pairs_hook=_unique_fields)
        except ValueError:
            body = None
        if response.status_code not in (200, 201) or not isinstance(body, dict):
            # Only an explicit rejection on the original request proves no
            # capture. A conflict, timeout or invalid body is inconclusive.
            details = body.get("details") if isinstance(body, dict) else None
            declined = (
                first_write
                and response.status_code == 422
                and isinstance(body, dict)
                and body.get("name") == "UNPROCESSABLE_ENTITY"
                and isinstance(details, list)
                and len(details) == 1
                and isinstance(details[0], dict)
                and details[0].get("issue") in ("ORDER_NOT_APPROVED", "INSTRUMENT_DECLINED", "CARD_DECLINED")
            )
            raise PayPalError(
                "PayPal request failed",
                status_code=response.status_code,
                ambiguous=not declined,
                name=body.get("name") if isinstance(body, dict) else None,
            )
        capture_id = completed_capture_id(body)
        if capture_id:
            self.capture_ids.append(capture_id)
        return body

    async def create_order(
        self,
        *,
        amount: Decimal,
        currency: str,
        description: str,
        amw_idempotency_key: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "description": description[:127],
                    "amount": {"currency_code": currency, "value": f"{amount:.2f}"},
                }
            ],
        }
        # A server-side agent has no buyer to approve the order in a browser.
        # With a sandbox test card as the payment source PayPal can process
        # the order without that approval step. Not verified against the live
        # sandbox; see README.
        if self._card_number:
            body["payment_source"] = {
                "card": {
                    "number": self._card_number,
                    "expiry": self._card_expiry,
                }
            }
        return await self._post(
            "/v2/checkout/orders",
            request_id=paypal_request_id(amw_idempotency_key, "create"),
            json=body,
        )

    async def capture_order(self, order_id: str, *, amw_idempotency_key: str) -> dict[str, Any]:
        return await self._post(
            f"/v2/checkout/orders/{order_id}/capture",
            request_id=paypal_request_id(amw_idempotency_key, "capture"),
            json={},
        )

    @property
    def distinct_captures(self) -> int:
        return len(set(self.capture_ids))


def completed_capture_id(order: dict[str, Any]) -> str | None:
    try:
        capture = order["purchase_units"][0]["payments"]["captures"][0]
        if order["status"] == "COMPLETED" and capture["status"] == "COMPLETED":
            value = capture["id"]
            if isinstance(value, str) and value.strip():
                return value
    except (KeyError, IndexError, TypeError):
        pass
    return None
