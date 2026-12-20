"""Single-use payment journals and offline recovery of signed results.

Recovery must never start a new gateway, create a new signer, or contact a
provider. An interrupted reservation stays held for manual reconciliation.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from decimal import Decimal, DecimalException
from pathlib import Path

from b2a_sdk.receipt_verifier import (
    VerificationError,
    key_set_from_document,
    verify_bundle,
    verify_ed25519,
)
from openai_b2a import JsonFileOperationKeyStore, OperationRecord, PermitRecord
from openai_b2a.runner import operation_key_for

from mini_gateway.governance import DENIED, parse_time
from mini_gateway.signing import canonical_json, sha256_hex
from mini_gateway.store import COMPLETED
from paypal_tool import TOOL_NAME


def _sync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class JournalKeyStore(JsonFileOperationKeyStore):
    """Persist the directory entry after each atomic runner file replacement."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self._directory = path.parent

    def put_operation(self, record: OperationRecord) -> None:
        super().put_operation(record)
        _sync_directory(self._directory)

    def put_permit(self, record: PermitRecord) -> None:
        super().put_permit(record)
        _sync_directory(self._directory)


def new_journal(directory: Path, public_keys: dict) -> None:
    # Exclusive creation is also the writer lock. Even a crash before the
    # first database commit leaves the directory reserved.
    # Track the nearest existing ancestor as well. Each new directory
    # needs a durable name in its parent before checkout can start.
    directories = [directory]
    for parent in directory.parents:
        directories.append(parent)
        if parent.exists():
            break
    try:
        directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    except FileExistsError:
        raise SystemExit(
            f"Recovery directory already exists: {directory}. "
            "Stop the original process and use --resume on that directory."
        ) from None
    with (directory / "public-keys.json").open("x", encoding="utf-8") as snapshot:
        json.dump(public_keys, snapshot)
        snapshot.flush()
        os.fsync(snapshot.fileno())
    for path in directories:
        _sync_directory(path)


def _regular_file(file: Path) -> None:
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected a private file")


def _runner_records(directory: Path) -> dict[tuple[str, str], tuple[dict, dict]]:
    records = {}
    for file in directory.glob("*.runner.json"):
        _regular_file(file)
        data = json.loads(file.read_text(encoding="utf-8"))
        # Each demo wallet gets one tool call and one self-issued permit.
        ((call_id, record),) = data["operations"].items()
        ((permit_key, permit),) = data["permits"].items()
        wallet = record["wallet_id"]
        payload = permit["request_payload"]
        if (
            file.name != f"{wallet}.runner.json"
            or call_id != record["tool_call_id"]
            or operation_key_for(call_id) != record["idempotency_key"]
            or record["tool_name"] != TOOL_NAME or permit["tool_name"] != TOOL_NAME
            or permit_key != record["permit_idempotency_key"]
            or permit_key != permit["permit_idempotency_key"]
            or permit["permit_id"] != record["permit_id"]
            or payload["issuer_wallet_id"] != wallet or payload["subject_wallet_id"] != wallet
            or permit["expires_at"] != payload["expires_at"]
        ):
            raise ValueError("inconsistent runner identity")
        records[(wallet, record["idempotency_key"])] = (record, payload)
    return records


def _verify_result(envelope: dict, receipt: dict, claims: dict, bundle: dict) -> None:
    # The signature authenticates the portable payload, not either cached
    # receipt or the order and capture details returned to the caller.
    metadata = {"kid", "alg", "canonicalization", "issuer", "payload_hash"}
    signed = {k: v for k, v in claims.items() if k not in metadata}
    signed.update(signature=bundle["signature"], signature_key_id=claims["kid"])
    if receipt != signed or ("result" in envelope) == ("error" in envelope):
        raise ValueError("receipt copy mismatch")
    outcome = claims["outcome"]
    if "result" in envelope:
        result = envelope["result"]
        if outcome == "success" and result["isError"] is False:
            (item,) = result["content"]
            payment = result["structuredContent"]
            if (
                sha256_hex(item["text"]) != claims["response_hash"]
                or json.dumps(payment, sort_keys=True) != item["text"]
                or payment["status"] != "COMPLETED" or payment["capture_status"] != "COMPLETED"
            ):
                raise ValueError("unconfirmed payment details")
        elif outcome != "tool_error" or result["isError"] is not True or result["error"] != "tool_failed":
            raise ValueError("unexpected tool result")
    elif envelope["error"]["code"] != DENIED or envelope["error"]["message"] != outcome:
        raise ValueError("unexpected denial")


def _verify_permit(permit: sqlite3.Row, claims: dict, keys: dict, payload: dict | None) -> None:
    # MiniGateway signs the complete permit body, including its key ID.
    # Spend is accounted for separately, after the checkout finishes.
    body = json.loads(permit["body"])
    signature = base64.b64decode(body.pop("signature"), validate=True)
    wallet = claims["wallet_id"]
    if (
        body["key_id"] != claims["kid"]
        or not verify_ed25519(keys[claims["kid"]], signature, canonical_json(body).encode())
        or body["permit_id"] != claims["permit_id"]
        or body["subject_wallet_id"] != wallet or body["issuer_wallet_id"] != wallet
        or permit["issuer_wallet_id"] != wallet
        or Decimal(permit["spent"]) != Decimal(claims["credits_charged"])
    ):
        raise ValueError("inconsistent permit evidence")
    if payload is not None and (
        sha256_hex(payload) != permit["request_hash"]
        or Decimal(str(payload["max_credits"])) != Decimal(body["max_credits"])
        or parse_time(payload["expires_at"]) != parse_time(body["expires_at"])
        or payload["scopes"] != body["scopes"]
        or payload["allowed_tools"] != body["allowed_tools"]
        or payload["subject_key_id"] != body["subject_key_id"]
        or ("nonce" in payload and payload["nonce"] != body["nonce"])
    ):
        raise ValueError("runner request differs from signed permit")


def _check_postings(op: sqlite3.Row, claims: dict, postings: dict) -> None:
    """Consume this operation's exact debit and refund, including their signed IDs."""
    wallet, key = op["wallet_id"], op["idempotency_key"]
    authorized = Decimal(claims["credits_authorized"])
    charged = Decimal(claims["credits_charged"])
    outcome = claims["outcome"]
    if outcome in ("success", "tool_error"):
        provider_id = op["provider_operation_id"]
        if (
            authorized <= 0 or not re.fullmatch("[0-9a-f]{64}", provider_id or "")
            or sha256_hex(provider_id) != claims["provider_operation_hash"]
        ):
            raise ValueError("missing payment reservation")
        if postings.pop(op["ledger_entry_id"]) != (wallet, key, "charge", -authorized):
            raise ValueError("inconsistent charge")
        if outcome == "tool_error":
            if charged or postings.pop(claims["ledger_entry_id"]) != (wallet, key, "refund", authorized):
                raise ValueError("inconsistent refund")
        elif charged != authorized or claims["ledger_entry_id"] != op["ledger_entry_id"]:
            raise ValueError("inconsistent settlement")
    elif authorized or charged or claims["ledger_entry_id"] or op["ledger_entry_id"] or op["provider_operation_id"]:
        raise ValueError("denied operation has a reservation")


def _receipts(directory: Path) -> list[dict]:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
    ):
        raise ValueError("expected a private directory")

    db, snapshot = directory / "amw.db", directory / "public-keys.json"
    _regular_file(db)
    _regular_file(snapshot)
    keys = key_set_from_document(json.loads(snapshot.read_text(encoding="utf-8")))
    records = _runner_records(directory)
    recovered = []
    # A stopped demo uses rollback journaling. Refuse a hot journal instead
    # of trying to repair it or taking an inconsistent snapshot.
    if any(os.path.lexists(str(db) + suffix) for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("database is busy")
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("BEGIN")
        permits = {p["permit_id"]: p for p in conn.execute("SELECT * FROM permits")}
        receipts = {r["receipt_id"]: r for r in conn.execute("SELECT * FROM receipts")}
        postings = {
            r["entry_id"]: (r["wallet_id"], r["idempotency_key"], r["action"], Decimal(r["amount"]))
            for r in conn.execute("SELECT * FROM ledger WHERE action != 'provision'")
        }
        # Check every agent wallet, including a provision that was interrupted
        # before checkout and a paid wallet whose operation evidence was lost.
        wallets = {}
        for row in conn.execute(
            "SELECT w.wallet_id, w.balance, l.amount FROM wallets w LEFT JOIN ledger l "
            "ON l.wallet_id=w.wallet_id AND l.action='provision' WHERE w.kind='agent'"
        ):
            if row["wallet_id"] in wallets or row["amount"] is None:
                raise ValueError("expected one provision per agent wallet")
            wallets[row["wallet_id"]] = Decimal(row["amount"]) - Decimal(row["balance"])
        for op in conn.execute("SELECT * FROM operations ORDER BY rowid"):
            if op["state"] != COMPLETED or op["tool"] != TOOL_NAME:
                raise ValueError("incomplete operation")
            envelope = json.loads(op["envelope"])
            body = envelope["result"] if "result" in envelope else envelope["error"]["data"]
            receipt_id = body["receipt"]["receipt_id"]
            # The explicit denial replay is sent directly by the SDK, outside
            # the three model-driven checkouts. A runner may have lost the
            # gateway reply before it could save the final receipt ID.
            permit = permits.pop(op["permit_id"])
            payload = None
            if op["idempotency_key"] == "demo-denial-retry":
                if permit["idempotency_key"] != "demo-denial-permit" or "error" not in envelope:
                    raise ValueError("invalid denial replay")
            else:
                record, payload = records.pop((op["wallet_id"], op["idempotency_key"]))
                if (
                    record["permit_id"] != op["permit_id"] or record["receipt_id"] not in (None, receipt_id)
                    or record["permit_idempotency_key"] != permit["idempotency_key"]
                ):
                    raise ValueError("runner and gateway disagree")
            row = receipts.pop(receipt_id)
            if row["wallet_id"] != op["wallet_id"] or json.loads(row["receipt"]) != body["receipt"]:
                raise ValueError("inconsistent receipt record")
            bundle = json.loads(row["bundle"])
            if not verify_bundle(bundle, keys).ok:
                raise ValueError("receipt signature failed")
            claims = json.loads(bundle["signing_input"])
            expected = {
                "receipt_id": receipt_id,
                "wallet_id": op["wallet_id"],
                "permit_id": op["permit_id"],
                "tool": op["tool"],
                "request_hash": op["request_hash"],
                "credits_authorized": op["credits"],
                "idempotency_record_id": f"{op['wallet_id']}:{op['idempotency_key']}",
            }
            if any(claims[k] != v for k, v in expected.items()) or claims["outcome"] == "delivery_uncertain":
                raise ValueError("unconfirmed receipt")
            _verify_result(envelope, body["receipt"], claims, bundle)
            _verify_permit(permit, claims, keys, payload)
            _check_postings(op, claims, postings)
            charged = Decimal(claims["credits_charged"])
            if wallets.pop(op["wallet_id"]) != charged:
                raise ValueError("inconsistent wallet balance")
            recovered.append({key: claims[key] for key in ("receipt_id", "outcome", "credits_charged")})
    if not recovered or records or receipts or permits or postings or any(wallets.values()):
        raise ValueError("incomplete operation history")
    return recovered


def resume(directory: Path) -> dict:
    """Read only recorded results. Never infer that an unrecorded scene ran."""
    try:
        receipts = _receipts(directory)
    except (OSError, sqlite3.Error, AttributeError, LookupError, TypeError,
            ValueError, DecimalException, VerificationError):
        raise SystemExit(
            "Reconciliation required. Keep the original journal and check the merchant's "
            "order and capture history before another payment. No checkout was sent."
        ) from None
    return {"recovery_dir": str(directory), "receipts": receipts}
