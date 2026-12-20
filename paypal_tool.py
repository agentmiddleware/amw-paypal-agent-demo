"""Registers ``paypal_checkout`` as a governed tool on the mini gateway.

The b2a_sdk ``@mcp_tool`` decorator carries the tool metadata, and
``ToolRegistry.register_local`` makes it executable. Every tool on the mini
gateway needs a permit; there is no unpermitted path.

Pricing convention for this demo: 1 credit = 1 US cent. The checkout price is
fixed by the merchant at registration, so the gateway charges the order amount
and checks it against the permit before the tool body runs. The LLM never
chooses the price.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from b2a_sdk.decorators import mcp_tool

from mini_gateway import DeliveryUncertain, ToolRegistry
from paypal_client import PayPalClient, PayPalError, completed_capture_id

TOOL_NAME = "paypal_checkout"
TOOL_DESCRIPTION = "Create and capture one PayPal sandbox order for the listed item."


def usd_to_credits(amount_usd: Decimal) -> Decimal:
    return (Decimal(amount_usd) * 100).quantize(Decimal("1"))


def build_checkout_tool(paypal: PayPalClient, *, price_usd: Decimal, currency: str = "USD"):
    """Return the decorated tool handler bound to one PayPal client and price."""

    if not price_usd.is_finite() or price_usd <= 0 or price_usd != price_usd.quantize(Decimal("0.01")):
        raise ValueError("checkout price must be a positive whole number of cents")

    @mcp_tool(
        service_id=TOOL_NAME,
        name="PayPal Checkout",
        description=TOOL_DESCRIPTION,
        category="agent_comms",
        credits_per_unit=float(usd_to_credits(price_usd)),
        unit_name="checkout",
    )
    async def paypal_checkout(item: str, amw_idempotency_key: str) -> dict[str, Any]:
        if not isinstance(item, str):
            raise TypeError("item must be a string")
        order_id = None
        try:
            order = await paypal.create_order(
                amount=price_usd,
                currency=currency,
                description=item,
                amw_idempotency_key=amw_idempotency_key,
            )
            order_id = _identifier(order.get("id"))
            if order.get("status") == "COMPLETED":
                captured = order  # A card payment may finish during creation.
            else:
                unit = _purchase_unit(order, order_id, price_usd, currency)
                if order.get("status") not in ("CREATED", "APPROVED") or unit.get("payments"):
                    raise DeliveryUncertain(provider_reference=order_id)
                captured = await _capture_or_lookup(paypal, order_id, amw_idempotency_key)
            unit = _purchase_unit(captured, order_id, price_usd, currency)
            captures = unit.get("payments", {}).get("captures")
            if not isinstance(captures, list) or len(captures) != 1:
                raise DeliveryUncertain(provider_reference=order_id)
            capture = captures[0]
            related = capture.get("supplementary_data", {}).get("related_ids", {})
            if related.get("order_id", order_id) != order_id:
                raise DeliveryUncertain(provider_reference=order_id)
            amount = capture["amount"]
            _check_amount(amount, price_usd, currency)
            if capture.get("status") == "DECLINED":
                _identifier(capture.get("id"))
                raise PayPalError("PayPal declined the capture")
            capture_id = _identifier(completed_capture_id(captured))
            return {
                "order_id": order_id,
                "capture_id": capture_id,
                "capture_status": capture["status"],
                "status": captured["status"],
                "amount": amount["value"],
                "currency": amount["currency_code"],
                "item": item,
            }
        except PayPalError as exc:
            if not exc.ambiguous:
                raise  # Refused before dispatch or explicitly declined.
            raise DeliveryUncertain(provider_reference=order_id or exc.order_id) from exc
        except DeliveryUncertain:
            raise
        except Exception as exc:
            # A malformed representation or an unexpected client failure
            # after a possible write is not evidence of a rejected payment.
            raise DeliveryUncertain(provider_reference=order_id) from exc

    return paypal_checkout


async def _capture_or_lookup(paypal: PayPalClient, order_id: str, key: str) -> dict:
    try:
        return await paypal.capture_order(order_id, amw_idempotency_key=key)
    except PayPalError as exc:
        if not exc.ambiguous:
            raise
    # A failed GET, even a definite OAuth refusal, says nothing about the
    # preceding write. Never refund it.
    try:
        return await paypal.get_order(order_id)
    except Exception as exc:
        raise DeliveryUncertain(provider_reference=order_id) from exc


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("missing or malformed PayPal identifier")
    return value


def _check_amount(amount: dict, price: Decimal, currency: str) -> None:
    value = amount.get("value")
    if (
        amount.get("currency_code") != currency
        or not isinstance(value, str)
        or not re.fullmatch(r"[0-9]+(?:[.][0-9]{1,2})?", value)
        or Decimal(value) != price
    ):
        raise ValueError("unexpected PayPal amount")


def _purchase_unit(order: dict, order_id: str, price: Decimal, currency: str) -> dict:
    units = order.get("purchase_units")
    if order.get("id") != order_id or not isinstance(units, list) or len(units) != 1:
        raise ValueError("unexpected PayPal order")
    unit = units[0]
    # Before capture we need the order total. A completed order can omit
    # it, but the caller always verifies the actual capture amount.
    if order.get("status") != "COMPLETED" or "amount" in unit:
        _check_amount(unit["amount"], price, currency)
    return unit


def register_checkout_tool(registry: ToolRegistry, paypal: PayPalClient, *, price_usd: Decimal) -> dict:
    """Register the tool on a mini gateway ``ToolRegistry``."""
    handler = build_checkout_tool(paypal, price_usd=price_usd)
    meta = handler._b2a_mcp_metadata
    return registry.register_local(
        service_id=meta["service_id"],
        name=meta["name"],
        description=meta["description"],
        category=meta["category"],
        func=handler,
        credits_per_unit=meta["credits_per_unit"],
        unit_name=meta["unit_name"],
        # Only the gateway can inject the scoped provider operation ID.
        idempotency_key_arg="amw_idempotency_key",
        provider_scope=paypal.merchant_scope,
    )
