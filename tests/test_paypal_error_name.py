"""The client retains only allowlisted PayPal failure classifications."""

import httpx
import pytest

from paypal_client import PayPalError


@pytest.mark.parametrize(
    "status,name,first_write,expected,ambiguous",
    [
        (500, "INTERNAL_SERVER_ERROR", True, "INTERNAL_SERVER_ERROR", True),
        (422, "UNPROCESSABLE_ENTITY", True, "UNPROCESSABLE_ENTITY", False),
        (422, "UNPROCESSABLE_ENTITY", False, "UNPROCESSABLE_ENTITY", True),
        (404, "RESOURCE_NOT_FOUND", False, "RESOURCE_NOT_FOUND", True),
        (500, "UNKNOWN_PROVIDER_NAME", True, None, True),
        (500, "INTERNAL_SERVER_ERROR\nprivate data", True, None, True),
        (500, ["INTERNAL_SERVER_ERROR"], True, None, True),
        (500, None, True, None, True),
    ],
)
async def test_provider_error_name_is_safe(paypal, status, name, first_write, expected, ambiguous):
    response = httpx.Response(
        status,
        json={
            "name": name,
            "message": "test-client-secret-do-not-log",
            "details": [{"issue": "INSTRUMENT_DECLINED", "description": "private data"}],
        },
    )
    with pytest.raises(PayPalError) as failure:
        paypal._check("/v2/checkout/orders", response, first_write=first_write)

    error = failure.value
    assert error.status_code == status
    assert error.name == expected
    assert error.ambiguous is ambiguous
    if expected:
        assert expected in str(error)
    for sensitive in (
        "test-client-secret-do-not-log",
        "INSTRUMENT_DECLINED",
        "private data",
        "UNKNOWN_PROVIDER_NAME",
    ):
        assert sensitive not in repr(error)
        assert sensitive not in repr(vars(error))
