"""Restart the CLI at both sides of the gateway's payment commit."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest

import demo


def no_dispatch(*args, **kwargs):
    raise AssertionError("recovery cannot start a gateway or a provider")


def read_db(root):
    with closing(sqlite3.connect((root / "amw.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(op)
            for op in db.execute(
                "SELECT o.*, p.spent, w.balance FROM operations o "
                "JOIN permits p USING (permit_id) JOIN wallets w USING (wallet_id) ORDER BY o.rowid"
            )
        ]


def test_file_store_syncs_rollback_journal_removal(tmp_path):
    from mini_gateway.store import Store

    # Each new writer must set this connection-local pragma before checkout.
    for _ in range(2):
        with closing(Store(tmp_path / "amw.db")) as store:
            assert store._conn.execute("PRAGMA synchronous").fetchone()[0] == 3  # EXTRA


async def test_resume_reuses_public_snapshot_and_operation_identity(tmp_path, monkeypatch):
    journal = tmp_path / "private journal"
    args = demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(journal)])
    summary = await demo.run(args)
    assert summary["recovery_dir"] == str(journal)
    if os.name == "posix":
        assert journal.stat().st_mode & 0o077 == 0
    assert json.loads((journal / "public-keys.json").read_text()) == json.loads(
        Path(summary["keys_path"]).read_text()
    )
    assert len(list(journal.glob("*.runner.json"))) == 3
    assert b"test-client-secret" not in (journal / "amw.db").read_bytes()
    before = read_db(journal)
    for op in before[:3]:
        records = json.loads((journal / f"{op['wallet_id']}.runner.json").read_text())
        (runner,) = records["operations"].values()
        assert runner["permit_id"] == op["permit_id"]
        assert runner["idempotency_key"] == op["idempotency_key"]
        assert records["permits"][runner["permit_idempotency_key"]]["permit_id"] == op["permit_id"]

    with pytest.raises(SystemExit, match="already exists"):
        await demo.run(args)
    monkeypatch.setattr(demo, "PayPalClient", no_dispatch)
    monkeypatch.setattr(demo, "Gateway", no_dispatch)
    monkeypatch.setattr(demo, "ScriptedLLM", no_dispatch)
    monkeypatch.setenv("CHECKOUT_PRICE_USD", "invalid")
    result = await demo.run(demo.parse_args(["--resume", str(journal)]))
    assert [r["receipt_id"] for r in result["receipts"][:2]] == [
        summary["happy_receipt_id"],
        summary["retry_receipt_id"],
    ]
    assert [r["outcome"] for r in result["receipts"]] == [
        "success",
        "success",
        "permit_budget_exceeded",
        "permit_budget_exceeded",
    ]
    assert before == read_db(journal)


# Exit without exception handling or cleanup. On the first path the provider
# captured, but no gateway receipt or runner result could be written. On the
# second path only the reply to the runner was lost.
INTERRUPT = """
import demo, os, socket, sys

def offline(*args):
    raise AssertionError("unexpected network")
socket.socket.connect = offline
where = sys.argv.pop(1)
if where == "after_capture":
    original = demo.FakePayPal._capture
    def capture(fake, order_id):
        original(fake, order_id)
        assert len(fake.captures) == 1
        os._exit(71)
    demo.FakePayPal._capture = capture
else:
    original = demo.DemoMcpTransport.handle_async_request
    async def reply(transport, request):
        result = await original(transport, request)
        if request.url.path == "/mcp/messages":
            await result.aread()
            assert result.json()["result"]["receipt"]["outcome"] == "success"
            os._exit(71)
        return result
    demo.DemoMcpTransport.handle_async_request = reply
demo.main()
"""


@pytest.mark.parametrize("where", ["after_capture", "after_commit"])
async def test_crash_after_one_capture_never_starts_a_second_checkout(tmp_path, monkeypatch, where):
    root = tmp_path / "demo"
    journal = root / ".amw-run"
    process = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", INTERRUPT, where, "--out", str(root), "--mock-paypal", "--mock-llm"],
        cwd=Path(demo.__file__).parent,
        env={k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYSTEMROOT") if k in os.environ},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert process.returncode == 71, process.stderr
    (operation,) = read_db(journal)
    assert Decimal(operation["spent"]) == 2500
    assert Decimal(operation["balance"]) == 7500
    assert operation["provider_operation_id"]
    (runner_path,) = journal.glob("*.runner.json")
    (runner,) = json.loads(runner_path.read_text())["operations"].values()
    assert runner["idempotency_key"] == operation["idempotency_key"]
    assert runner["receipt_id"] is None

    with pytest.raises(SystemExit, match="already exists"):
        await demo.run(demo.parse_args(["--out", str(root)]))
    monkeypatch.setattr(demo, "PayPalClient", no_dispatch)
    monkeypatch.setattr(demo, "Gateway", no_dispatch)
    resume = demo.parse_args(["--resume", str(journal)])
    if where == "after_capture":
        assert operation["state"] == "in_flight"
        with pytest.raises(SystemExit, match="Reconciliation required"):
            await demo.run(resume)
    else:
        assert operation["state"] == "completed"
        receipt = json.loads(operation["envelope"])["result"]["receipt"]
        result = await demo.run(resume)
        assert result["receipts"] == [
            {
                "receipt_id": receipt["receipt_id"],
                "credits_charged": receipt["credits_charged"],
                "outcome": "success",
            }
        ]
    assert read_db(journal) == [operation]
    assert list(root.rglob("*.db")) == [journal / "amw.db"]


async def test_missing_damaged_or_untrusted_journal_fails_closed(tmp_path):
    args = demo.parse_args(["--resume", str(tmp_path / "absent")])
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(args)
    assert not args.resume.exists()
    first = await demo.run(demo.parse_args(["--out", str(tmp_path)]))
    second = await demo.run(demo.parse_args(["--out", str(tmp_path)]))
    root = Path(first["recovery_dir"])
    args = demo.parse_args(["--resume", str(root)])
    assert (await demo.run(args))["receipts"][0]["receipt_id"] == first["happy_receipt_id"]
    key_path = root / "public-keys.json"
    key_path.write_bytes(Path(second["keys_path"]).read_bytes())
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(args)
    key_path.unlink()
    key_path.symlink_to(first["keys_path"])
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(args)


@pytest.mark.parametrize("flag", ["--paypal-sandbox", "--openai", "--recovery-dir=new"])
def test_resume_cannot_also_dispatch(flag):
    with pytest.raises(SystemExit) as exc:
        demo.parse_args(["--resume", "interrupted", flag])
    assert exc.value.code == 2


async def test_runner_identity_must_match_the_gateway(tmp_path):
    summary = await demo.run(demo.parse_args(["--out", str(tmp_path)]))
    root = Path(summary["recovery_dir"])
    (path, *_) = root.glob("*.runner.json")
    data = json.loads(path.read_text())
    (record,) = data["operations"].values()
    record["receipt_id"] = "different"
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(root)]))


async def test_uncertain_sandbox_order_stays_held_on_resume_and_fresh_run(tmp_path, monkeypatch, fake_paypal):
    fake_paypal.drop_capture_responses = 2
    constructor = demo.PayPalClient

    async def unavailable(*args):
        raise RuntimeError("lookup unavailable")

    def sandbox_client(*, sandbox):
        return constructor(sandbox=sandbox, transport=fake_paypal.transport())

    monkeypatch.setattr(constructor, "get_order", unavailable)
    monkeypatch.setattr(demo, "PayPalClient", sandbox_client)
    args = demo.parse_args(["--paypal-sandbox", "--out", str(tmp_path)])
    with pytest.raises(SystemExit, match="Checkout outcome unknown"):
        await demo.run(args)
    journal = tmp_path / ".amw-run"
    (op,) = read_db(journal)
    assert op["state"] == "delivery_uncertain"
    assert Decimal(op["spent"]) == 2500 and Decimal(op["balance"]) == 7500
    writes = fake_paypal.writes
    with pytest.raises(SystemExit, match="already exists"):
        await demo.run(args)
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(journal)]))
    assert fake_paypal.writes == writes
    assert len(fake_paypal.captures) == 1
    assert read_db(journal) == [op]


@pytest.mark.parametrize("change", [
    "call_id", "operation_key", "tool", "permit_subject", "permit_budget", "extra_permit",
    "receipt_copy", "envelope_outcome", "capture_status", "capture_text", "provider_id",
    "amount", "permit_row", "permit_spend", "wallet_balance", "missing_charge",
    "orphan_charge", "missing_replay", "permit_snapshot", "both_receipt_copies",
])
async def test_resume_rejects_inconsistent_evidence_even_with_valid_signatures(tmp_path, change):
    root = tmp_path / "journal"
    await demo.run(demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)]))
    op = read_db(root)[0]
    runner = root / f"{op['wallet_id']}.runner.json"
    data = json.loads(runner.read_text())
    (record,) = data["operations"].values()
    (permit,) = data["permits"].values()
    result = json.loads(op["envelope"])["result"]
    if change == "call_id":
        record["tool_call_id"] = "other"
    elif change == "operation_key":
        data["operations"] = {"other": record}
    elif change == "tool":
        record["tool_name"] = "other"
    elif change == "permit_subject":
        permit["request_payload"]["subject_wallet_id"] = "other"
    elif change == "permit_budget":
        permit["request_payload"]["max_credits"] = "9999"
    elif change == "extra_permit":
        data["permits"]["extra"] = permit
    elif change == "envelope_outcome":
        result["receipt"]["outcome"] = "delivery_uncertain"
    elif change == "capture_status":
        result["structuredContent"]["capture_status"] = "PENDING"
    elif change == "capture_text":
        result["structuredContent"]["capture_id"] = "OTHER"
        result["content"][0]["text"] = json.dumps(result["structuredContent"], sort_keys=True)
    runner.write_text(json.dumps(data))
    with closing(sqlite3.connect(root / "amw.db")) as db, db:
        wallet = (op["wallet_id"],)
        if change == "receipt_copy":
            db.execute("UPDATE receipts SET receipt='{}' WHERE wallet_id=?", wallet)
        elif change == "permit_snapshot":
            db.execute(
                "UPDATE permits SET body=json_set(body, '$.max_credits', '9999') WHERE issuer_wallet_id=?",
                wallet,
            )
        elif change == "both_receipt_copies":
            result["receipt"]["credits_charged"] = "0"
            envelope = dict(json.loads(op["envelope"]), result=result)
            db.execute("UPDATE operations SET envelope=? WHERE wallet_id=?", (json.dumps(envelope), *wallet))
            db.execute("UPDATE receipts SET receipt=? WHERE wallet_id=?", (json.dumps(result["receipt"]), *wallet))
        elif change == "provider_id":
            db.execute("UPDATE operations SET provider_operation_id=NULL WHERE wallet_id=?", wallet)
        elif change == "amount":
            db.execute("UPDATE operations SET credits='0' WHERE wallet_id=?", wallet)
        elif change == "permit_row":
            db.execute("DELETE FROM permits WHERE issuer_wallet_id=?", wallet)
        elif change == "permit_spend":
            db.execute("UPDATE permits SET spent='0' WHERE issuer_wallet_id=?", wallet)
        elif change == "wallet_balance":
            db.execute("UPDATE wallets SET balance='10000' WHERE wallet_id=?", wallet)
        elif change == "missing_charge":
            db.execute("DELETE FROM ledger WHERE action='charge' AND wallet_id=?", wallet)
        elif change == "orphan_charge":
            # A partial backup can lose an entire operation and its runner.
            runner.unlink()
            db.execute("DELETE FROM operations WHERE wallet_id=?", wallet)
            db.execute("DELETE FROM receipts WHERE wallet_id=?", wallet)
            db.execute("DELETE FROM permits WHERE issuer_wallet_id=?", wallet)
        elif change == "missing_replay":
            db.execute("DELETE FROM operations WHERE idempotency_key='demo-denial-retry'")
        elif change in ("envelope_outcome", "capture_status", "capture_text"):
            envelope = dict(json.loads(op["envelope"]), result=result)
            db.execute("UPDATE operations SET envelope=? WHERE wallet_id=?", (json.dumps(envelope), *wallet))
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(root)]))


async def test_resume_requires_a_matching_refund_for_a_definite_decline(tmp_path, monkeypatch, fake_paypal):
    fake_paypal.fail_captures_with = "INSTRUMENT_DECLINED"
    monkeypatch.setattr(demo, "FakePayPal", lambda: fake_paypal)
    root = tmp_path / "journal"
    with pytest.raises(SystemExit, match="happy path did not capture"):
        await demo.run(demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)]))
    args = demo.parse_args(["--resume", str(root)])
    (receipt,) = (await demo.run(args))["receipts"]
    assert receipt["outcome"] == "tool_error" and Decimal(receipt["credits_charged"]) == 0
    with closing(sqlite3.connect(root / "amw.db")) as db, db:
        db.execute("DELETE FROM ledger WHERE action='refund'")
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(args)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory fsync")
@pytest.mark.parametrize("failure", [False, True])
async def test_reservation_is_durable_before_gateway_start(tmp_path, monkeypatch, failure):
    root = tmp_path / "new" / "nested" / "journal"
    args = demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)])
    synced = []
    real_sync = os.fsync

    def record_sync(fd):
        for path in (root / "public-keys.json", root, root.parent, root.parent.parent, tmp_path):
            if path.exists() and os.path.samestat(path.stat(), os.fstat(fd)):
                synced.append(path)
                if failure and path == root.parent:
                    raise OSError("reservation not durable")
        real_sync(fd)

    monkeypatch.setattr(os, "fsync", record_sync)
    monkeypatch.setattr(demo.Gateway, "start", no_dispatch)
    if failure:
        with pytest.raises(OSError, match="reservation not durable"):
            await demo.run(args)
        with pytest.raises(SystemExit, match="already exists"):
            await demo.run(args)
    else:
        with pytest.raises(AssertionError, match="cannot start"):
            await demo.run(args)
        assert synced == [root / "public-keys.json", root, root.parent, root.parent.parent, tmp_path]


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory fsync")
@pytest.mark.parametrize("stage", ["operation", "permit_request", "permit", "authorized", "receipt"])
async def test_runner_sync_failure_preserves_reservation(tmp_path, monkeypatch, fake_paypal, stage):
    root = tmp_path / "journal"
    args = demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)])
    real_sync = os.fsync

    def fail_at_stage(fd):
        if os.path.samestat(root.stat(), os.fstat(fd)) and (file := next(root.glob("*.runner.json"), None)):
            data = json.loads(file.read_text())
            operation = next(iter(data["operations"].values()))
            permit = next(iter(data["permits"].values()), None)
            if operation["receipt_id"]:
                current = "receipt"
            elif operation["permit_id"]:
                current = "authorized"
            elif permit and permit["permit_id"]:
                current = "permit"
            else:
                current = "permit_request" if permit else "operation"
            if current == stage:
                raise OSError("runner record not durable")
        real_sync(fd)

    monkeypatch.setattr(demo, "FakePayPal", lambda: fake_paypal)
    monkeypatch.setattr(os, "fsync", fail_at_stage)
    with pytest.raises(OSError, match="runner record not durable"):
        await demo.run(args)
    with pytest.raises(SystemExit, match="already exists"):
        await demo.run(args)
    if stage == "receipt":
        recovered = await demo.run(demo.parse_args(["--resume", str(root)]))
        assert [r["outcome"] for r in recovered["receipts"]] == ["success"]
        assert len(fake_paypal.captures) == 1
    else:
        assert fake_paypal.writes == 0


@pytest.mark.parametrize("field", ["max_credits", "expires_at", "scopes", "allowed_tools", "subject_key_id"])
async def test_rehashed_runner_payload_must_match_signed_permit(tmp_path, field):
    from mini_gateway.signing import sha256_hex

    root = tmp_path / "journal"
    await demo.run(demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)]))
    op = read_db(root)[0]
    runner = root / f"{op['wallet_id']}.runner.json"
    data = json.loads(runner.read_text())
    (permit,) = data["permits"].values()
    payload = permit["request_payload"]
    if field == "max_credits":
        payload[field] = "9999"
    elif field == "expires_at":
        payload[field] = permit["expires_at"] = "2099-01-01T00:00:00+00:00"
    elif field == "subject_key_id":
        payload[field] = "other"
    else:
        payload[field] = []
    runner.write_text(json.dumps(data))
    with closing(sqlite3.connect(root / "amw.db")) as db, db:
        db.execute("UPDATE permits SET request_hash=? WHERE permit_id=?", (sha256_hex(payload), op["permit_id"]))
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(root)]))


@pytest.mark.parametrize("declined", [False, True])
async def test_replaced_provider_operation_requires_reconciliation(tmp_path, monkeypatch, fake_paypal, declined):
    root = tmp_path / "journal"
    args = demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)])
    if declined:
        fake_paypal.fail_captures_with = "INSTRUMENT_DECLINED"
        monkeypatch.setattr(demo, "FakePayPal", lambda: fake_paypal)
        with pytest.raises(SystemExit, match="happy path did not capture"):
            await demo.run(args)
    else:
        await demo.run(args)
    op = read_db(root)[0]
    with closing(sqlite3.connect(root / "amw.db")) as db, db:
        db.execute("UPDATE operations SET provider_operation_id=? WHERE wallet_id=?", ("a" * 64, op["wallet_id"]))
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(root)]))


async def test_missing_paid_operation_still_requires_wallet_reconciliation(tmp_path):
    root = tmp_path / "journal"
    await demo.run(demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)]))
    wallet = read_db(root)[0]["wallet_id"]
    (root / f"{wallet}.runner.json").unlink()
    with closing(sqlite3.connect(root / "amw.db")) as db, db:
        db.execute("DELETE FROM operations WHERE wallet_id=?", (wallet,))
        db.execute("DELETE FROM receipts WHERE wallet_id=?", (wallet,))
        db.execute("DELETE FROM permits WHERE issuer_wallet_id=?", (wallet,))
        db.execute("DELETE FROM ledger WHERE wallet_id=? AND action='charge'", (wallet,))
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(root)]))


async def test_interruption_after_provision_keeps_earlier_receipt_recoverable(tmp_path, monkeypatch):
    root = tmp_path / "journal"
    original = demo.Gateway.provision_agent

    async def interrupt(gateway, agent_id):
        credentials = await original(gateway, agent_id)
        if agent_id == "agent-retry":
            raise RuntimeError("stopped after provision")
        return credentials

    monkeypatch.setattr(demo.Gateway, "provision_agent", interrupt)
    with pytest.raises(RuntimeError, match="stopped after provision"):
        await demo.run(demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)]))
    result = await demo.run(demo.parse_args(["--resume", str(root)]))
    (receipt,) = result["receipts"]
    assert receipt["outcome"] == "success"


async def test_sandbox_requires_directory_sync_before_provider_setup(tmp_path, monkeypatch):
    from types import SimpleNamespace

    args = demo.parse_args(["--paypal-sandbox", "--out", str(tmp_path)])
    monkeypatch.setattr(demo, "os", SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(demo, "PayPalClient", no_dispatch)
    with pytest.raises(SystemExit, match="POSIX"):
        await demo.run(args)
    assert not list(tmp_path.iterdir())


async def test_prior_journal_without_authenticated_provider_binding_needs_reconciliation(tmp_path, monkeypatch):
    from mini_gateway.signing import Signer

    original = Signer.sign_receipt

    def sign_prior_receipt(signer, fields):
        fields = dict(fields)
        fields.pop("provider_operation_hash", None)
        return original(signer, fields)

    monkeypatch.setattr(Signer, "sign_receipt", sign_prior_receipt)
    root = tmp_path / "journal"
    summary = await demo.run(demo.parse_args(["--out", str(tmp_path), "--recovery-dir", str(root)]))
    assert summary["offline_verified"]
    with pytest.raises(SystemExit, match="Reconciliation required"):
        await demo.run(demo.parse_args(["--resume", str(root)]))
