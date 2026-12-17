"""Single-use payment journals and offline recovery of signed results.

Recovery must never start a new gateway, create a new signer, or contact a
provider. An interrupted reservation stays held for manual reconciliation.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from b2a_sdk.receipt_verifier import (
    VerificationError,
    key_set_from_document,
    verify_bundle,
)

from mini_gateway.store import COMPLETED


def new_journal(directory: Path, public_keys: dict) -> None:
    # Exclusive creation is also the writer lock. Even a crash before the
    # first database commit leaves the directory reserved.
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


def _regular_file(file: Path) -> None:
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected a private file")


def _runner_records(directory: Path) -> dict[tuple[str, str], dict]:
    records = {}
    for file in directory.glob("*.runner.json"):
        _regular_file(file)
        data = json.loads(file.read_text(encoding="utf-8"))
        (record,) = data["operations"].values()
        permit = data["permits"][record["permit_idempotency_key"]]
        wallet = record["wallet_id"]
        if file.name != f"{wallet}.runner.json" or permit["permit_id"] != record["permit_id"]:
            raise ValueError("inconsistent runner identity")
        records[(wallet, record["idempotency_key"])] = record
    return records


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
        for op in conn.execute("SELECT * FROM operations ORDER BY rowid"):
            if op["state"] != COMPLETED:
                raise ValueError("incomplete operation")
            envelope = json.loads(op["envelope"])
            body = envelope["result"] if "result" in envelope else envelope["error"]["data"]
            receipt_id = body["receipt"]["receipt_id"]
            # The explicit denial replay is sent directly by the SDK, outside
            # the three model-driven checkouts. A runner may have lost the
            # gateway reply before it could save the final receipt ID.
            if op["idempotency_key"] != "demo-denial-retry":
                record = records.pop((op["wallet_id"], op["idempotency_key"]))
                if record["permit_id"] != op["permit_id"] or record["receipt_id"] not in (None, receipt_id):
                    raise ValueError("runner and gateway disagree")
            row = conn.execute(
                "SELECT bundle FROM receipts WHERE receipt_id = ? AND wallet_id = ?",
                (receipt_id, op["wallet_id"]),
            ).fetchone()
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
                "idempotency_record_id": f"{op['wallet_id']}:{op['idempotency_key']}",
            }
            if any(claims[k] != v for k, v in expected.items()) or claims["outcome"] == "delivery_uncertain":
                raise ValueError("unconfirmed receipt")
            recovered.append({key: claims[key] for key in ("receipt_id", "outcome", "credits_charged")})
    if not recovered or records:
        raise ValueError("incomplete operation history")
    return recovered


def resume(directory: Path) -> dict:
    """Read only recorded results. Never infer that an unrecorded scene ran."""
    try:
        receipts = _receipts(directory)
    except (OSError, sqlite3.Error, AttributeError, LookupError, TypeError, ValueError, VerificationError):
        raise SystemExit(
            "Reconciliation required. Keep the original journal and check the merchant's "
            "order and capture history before another payment. No checkout was sent."
        ) from None
    return {"recovery_dir": str(directory), "receipts": receipts}
