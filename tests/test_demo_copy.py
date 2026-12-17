"""Check the offline demo's replay output and the requests behind it."""

import json
import os
from pathlib import Path

import httpx
import pytest
from b2a_sdk.receipt_verifier import key_set_from_document, verify_bundle

from demo import DemoMcpTransport, parse_args, run
from paypal_client import PayPalClient


async def test_offline_demo_prints_retry_wording(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CHECKOUT_PRICE_USD", "25.00")

    summary = await run(parse_args(["--mock-paypal", "--mock-llm", "--out", str(tmp_path)]))

    output = capsys.readouterr().out
    assert "a retry with the same key returns the original receipt instead of dispatching again." in output
    assert 'params._meta["io.agentmiddleware/idempotency_key"]: demo-denial-retry' in output
    assert "Retry after denial replays the signed denial receipt" in output
    assert "scripted model" in output
    assert summary["retry_captures"] == 1
    assert summary["retry_debits"] == 1
    assert summary["denial_replay_verified"] is True
    assert summary["denial_replay_debits"] == 0


async def test_each_receipt_keeps_its_public_key_snapshot(tmp_path):
    args = parse_args(["--out", str(tmp_path)])
    first = await run(args)
    # Simulate an output directory that also holds a legacy snapshot.
    legacy = tmp_path / "trust-keys.json"
    first_keys = Path(first["keys_path"]).read_bytes()
    legacy.write_bytes(first_keys)
    second = await run(args)
    assert legacy.read_bytes() == first_keys
    assert first["keys_path"] != second["keys_path"]
    assert first["bundle_path"] != second["bundle_path"]
    for run_result, other in [(first, second), (second, first)]:
        bundle = json.loads(Path(run_result["bundle_path"]).read_bytes())
        assert bundle["receipt_id"] == run_result["happy_receipt_id"]
        keys = key_set_from_document(json.loads(Path(run_result["keys_path"]).read_bytes()))
        other_keys = key_set_from_document(json.loads(Path(other["keys_path"]).read_bytes()))
        assert verify_bundle(bundle, keys).ok
        assert not verify_bundle(bundle, other_keys).ok


async def test_credentials_do_not_enable_network_or_change_in_offline_demo(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setenv("PAYPAL_BASE_URL", "https://api-m.paypal.com")
    monkeypatch.setenv("PAYPAL_SANDBOX_CARD_NUMBER", "unused")
    monkeypatch.delenv("PAYPAL_SANDBOX_CARD_EXPIRY", raising=False)
    summary = await run(parse_args(["--out", str(tmp_path)]))
    assert (summary["paypal"], summary["llm"]) == ("fake", "scripted")
    assert os.environ["PAYPAL_CLIENT_ID"] == "test-client-id"
    assert os.environ["PAYPAL_CLIENT_SECRET"] == "test-client-secret-do-not-log"


async def test_sandbox_flag_enables_only_paypal(tmp_path, monkeypatch, fake_paypal):
    def sandbox_client(*, sandbox):
        return PayPalClient(sandbox=sandbox, transport=fake_paypal.transport())

    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setattr("demo.PayPalClient", sandbox_client)
    summary = await run(parse_args(["--paypal-sandbox", "--out", str(tmp_path)]))
    assert (summary["paypal"], summary["llm"]) == ("live", "scripted")
    assert len(fake_paypal.captures) == 2


async def test_explicit_network_mode_requires_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("PAYPAL_CLIENT_SECRET")
    for flag, error in [("--paypal-sandbox", "PAYPAL_CLIENT_SECRET"), ("--openai", "OPENAI_API_KEY")]:
        with pytest.raises(SystemExit, match=error):
            await run(parse_args([flag, "--out", str(tmp_path)]))


@pytest.mark.parametrize("options", [["--paypal-sandbox", "--mock-paypal"], ["--openai", "--mock-llm"], ["--paypal"], ["--op"]])
def test_conflicting_or_abbreviated_network_flags_rejected(options):
    with pytest.raises(SystemExit) as error:
        parse_args(options)
    assert error.value.code == 2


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
