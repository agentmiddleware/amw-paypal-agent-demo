"""Check the offline demo's replay output and the requests behind it."""

import json
from argparse import Namespace

import httpx
import pytest

from demo import DemoMcpTransport, run


async def test_offline_demo_prints_retry_wording(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CHECKOUT_PRICE_USD", "25.00")

    summary = await run(Namespace(mock_paypal=True, mock_llm=True, out=str(tmp_path)))

    output = capsys.readouterr().out
    assert "a retry with the same key returns the original receipt instead of dispatching again." in output
    assert 'params._meta["io.agentmiddleware/idempotency_key"]: demo-denial-retry' in output
    assert "Retry after denial replays the signed denial receipt" in output
    assert "scripted model" in output
    assert summary["retry_captures"] == 1
    assert summary["retry_debits"] == 1
    assert summary["denial_replay_verified"] is True
    assert summary["denial_replay_debits"] == 0


META_KEY = "io.agentmiddleware/idempotency_key"


@pytest.mark.parametrize(
    "method, header, context_key, supplied, expected",
    [
        ("tools/call", "retry", "retry", None, {META_KEY: "retry"}),
        ("tools/call", "retry", "retry", {"keep": True}, {"keep": True, META_KEY: "retry"}),
        (
            "tools/call", "retry", "retry",
            {META_KEY: "other"}, {META_KEY: "other"},
        ),
        ("tools/call", "retry", "different", {}, {}),
        ("tools/call", None, "retry", {}, {}),
        ("tools/call", "retry", None, {}, {}),
        ("tools/list", "retry", "retry", {}, {}),
    ],
)
async def test_gateway_receives_the_actual_mcp_metadata(
    method, header, context_key, supplied, expected
):
    received = []

    async def capture(request):
        received.append(request)
        return httpx.Response(200)

    params = {"name": "paypal_checkout", "arguments": {"item": "stickers"}}
    if context_key:
        params["mcpContext"] = {"idempotency_key": context_key}
    if supplied is not None:
        params["_meta"] = supplied
    transport = DemoMcpTransport(httpx.MockTransport(capture))
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post(
            "http://amw/mcp/messages",
            headers={"Idempotency-Key": header} if header else {},
            json={"method": method, "params": params},
        )
    (request,) = received
    assert request.headers.get("Idempotency-Key") == header
    assert int(request.headers["Content-Length"]) == len(request.content)
    assert json.loads(request.content) == {
        "method": method,
        "params": {**params, "_meta": expected},
    }
