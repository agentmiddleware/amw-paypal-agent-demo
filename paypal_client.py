"""Minimal PayPal Orders v2 client for the sandbox.

Credentials come only from the environment (PAYPAL_CLIENT_ID and
PAYPAL_CLIENT_SECRET). They are never logged, never put in exception text and
never shown by repr().

Every write carries a PayPal-Request-Id derived from the AMW idempotency key,
so a retry of the same governed action reaches PayPal with the same request
id and PayPal returns the original result instead of acting again.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from decimal import Decimal
from typing import Any

import httpx

SANDBOX_BASE_URL = "https://api-m.sandbox.paypal.com"


class PayPalError(Exception):
    """A PayPal call failed. Carries status and PayPal's error name only."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class PayPalWriteUncertain(PayPalError):
    """PayPal may have acted on a write whose result could not be established."""


def paypal_request_id(amw_idempotency_key: str, operation: str, *, wallet_id: str | None = None) -> str:
    """Derive a stable ID for a PayPal operation under an AMW key.

    Governed calls include the gateway-authorized wallet in the ID.
    """
    key = amw_idempotency_key.strip()
    if not key:
        raise ValueError("amw_idempotency_key must not be blank")
    # Preserve request IDs for direct client callers that do not supply a wallet.
    material = f"{operation}:{key}"
    if wallet_id is not None:
        material = json.dumps([operation, wallet_id, key], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


class PayPalClient:
    """Sandbox OAuth, create order, capture order.

    ``transport`` exists so tests can route calls to an in-process fake.
    Network timeouts on a write are retried with the same PayPal-Request-Id.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
        max_attempts: int = 2,
    ) -> None:
        client_id = os.environ.get("PAYPAL_CLIENT_ID", "").strip()
        client_secret = os.environ.get("PAYPAL_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise PayPalError("PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET must be set")
        if os.environ.get("PAYPAL_SANDBOX_CARD_NUMBER", "").strip() and not os.environ.get(
            "PAYPAL_SANDBOX_CARD_EXPIRY", ""
        ).strip():
            raise PayPalError("PAYPAL_SANDBOX_CARD_EXPIRY must be set with the card number")
        base_url = base_url or os.environ.get("PAYPAL_BASE_URL", SANDBOX_BASE_URL)
        host = httpx.URL(base_url).host
        # Credentials only ever go to PayPal over https (tests pass a transport).
        if transport is None and not (
            httpx.URL(base_url).scheme == "https" and (host == "paypal.com" or host.endswith(".paypal.com"))
        ):
            raise PayPalError("PAYPAL_BASE_URL must be an https paypal.com host")
        self._auth = (client_id, client_secret)
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
        )
        self._max_attempts = max_attempts
        self._token: str | None = None
        self._token_expires_at = 0.0
        # Evidence for the demo: every capture id PayPal returned, and how
        # many capture HTTP requests this process sent.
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
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("expected OAuth object")
            token = body.get("access_token")
            if not isinstance(token, str) or not token.strip():
                raise ValueError("missing OAuth access token")
            expires_in = int(body.get("expires_in", 0))
            # Refresh a minute early so a token never expires mid-request.
            expires_at = time.monotonic() + max(expires_in - 60, 0)
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise PayPalError("Malformed PayPal OAuth response") from None
        self._token = token
        self._token_expires_at = expires_at
        return token

    async def _post(
        self, path: str, *, request_id: str, json: dict[str, Any], is_capture: bool = False
    ) -> dict[str, Any]:
        token = await self._access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "PayPal-Request-Id": request_id,
            "Prefer": "return=representation",
        }
        response_lost = False
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._http.post(path, headers=headers, json=json)
                break
            except httpx.RequestError:
                response_lost = True
                # Same PayPal-Request-Id on the retry, so PayPal replays.
                if attempt == self._max_attempts:
                    raise PayPalWriteUncertain("PayPal write response unavailable") from None
        return self._check(
            path, response, is_write=True, allow_unapproved_rejection=is_capture and not response_lost
        )

    async def get_order(self, order_id: str) -> dict[str, Any]:
        token = await self._access_token()
        path = f"/v2/checkout/orders/{order_id}"
        response = await self._http.get(path, headers={"Authorization": f"Bearer {token}"})
        return self._check(path, response)

    @staticmethod
    def _check(
        path: str,
        response: httpx.Response,
        *,
        is_write: bool = False,
        allow_unapproved_rejection: bool = False,
    ) -> dict[str, Any]:
        try:
            body = response.json()
        except (ValueError, RecursionError):
            body = None
        if response.status_code not in (200, 201):
            name = body.get("name", "") if isinstance(body, dict) else ""
            details = body.get("details") if isinstance(body, dict) else None
            if isinstance(details, list) and any(
                isinstance(detail, dict) and detail.get("issue") == "ORDER_ALREADY_CAPTURED"
                for detail in details
            ):
                raise PayPalWriteUncertain("PayPal reports the order was already captured")
            # A first capture explicitly rejected for lack of approval is safe to refund.
            if is_write and not (
                allow_unapproved_rejection
                and response.status_code == 422
                and name == "UNPROCESSABLE_ENTITY"
                and isinstance(details, list)
                and len(details) == 1
                and isinstance(details[0], dict)
                and details[0].get("issue") == "ORDER_NOT_APPROVED"
            ):
                raise PayPalWriteUncertain("PayPal write outcome unavailable")
            raise PayPalError(
                f"PayPal {path} failed: {name or 'error'}", status_code=response.status_code
            )
        if not isinstance(body, dict):
            error = PayPalWriteUncertain if is_write else PayPalError
            raise error("Malformed PayPal order response")
        return body

    async def create_order(
        self,
        *,
        amount: Decimal,
        currency: str,
        description: str,
        amw_idempotency_key: str,
        wallet_id: str | None = None,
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
        card_number = os.environ.get("PAYPAL_SANDBOX_CARD_NUMBER", "").strip()
        if card_number:
            body["payment_source"] = {
                "card": {
                    "number": card_number,
                    "expiry": os.environ.get("PAYPAL_SANDBOX_CARD_EXPIRY", "").strip(),
                }
            }
        try:
            order = await self._post(
                "/v2/checkout/orders",
                request_id=paypal_request_id(amw_idempotency_key, "create", wallet_id=wallet_id),
                json=body,
            )
        except PayPalWriteUncertain as exc:
            if card_number:
                raise
            # A create without a payment source cannot capture funds.
            raise PayPalError(str(exc)) from None
        order_id = order.get("id")
        if not isinstance(order_id, str) or not order_id.strip() or order.get("status") not in (
            "CREATED", "APPROVED", "SAVED", "PAYER_ACTION_REQUIRED", "COMPLETED", "VOIDED"
        ):
            error = PayPalWriteUncertain if card_number else PayPalError
            raise error("PayPal create returned an unusable order")
        capture_id = first_capture_id(order)
        if capture_id:  # PayPal completed the capture in the create call
            self.capture_ids.append(capture_id)
        return order

    async def capture_order(
        self, order_id: str, *, amw_idempotency_key: str, wallet_id: str | None = None
    ) -> dict[str, Any]:
        self.capture_requests += 1
        result = await self._post(
            f"/v2/checkout/orders/{order_id}/capture",
            request_id=paypal_request_id(amw_idempotency_key, "capture", wallet_id=wallet_id),
            json={},
            is_capture=True,
        )
        capture_id = first_capture_id(result)
        if capture_id:
            self.capture_ids.append(capture_id)
        return result

    @property
    def distinct_captures(self) -> int:
        return len(set(self.capture_ids))


def first_capture_id(order: dict[str, Any]) -> str | None:
    try:
        capture_id = order["purchase_units"][0]["payments"]["captures"][0]["id"]
        return capture_id if isinstance(capture_id, str) and capture_id.strip() else None
    except (KeyError, IndexError, TypeError):
        return None
