"""Reconcile signed OneKhusa events against pre-registered sandbox orders."""
import json
import re
import sqlite3
from contextlib import closing
from decimal import Decimal

SCHEMA = """
CREATE TABLE IF NOT EXISTS sandbox_orders (
    reference TEXT PRIMARY KEY,
    tan TEXT NOT NULL UNIQUE,
    amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid', 'reversed')),
    provider_reference TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS sandbox_payment_events (
    provider_reference TEXT NOT NULL,
    event TEXT NOT NULL,
    order_reference TEXT NOT NULL REFERENCES sandbox_orders(reference),
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (provider_reference, event)
);
"""
STATES = {"payrequest.success": ("S", "paid"), "payrequest.reversed": ("R", "reversed")}


def register_order(db_path, reference, tan, amount_minor):
    """Register one MWK payment attempt after OneKhusa issues its TAN."""
    if not re.fullmatch(r"[A-Za-z0-9]{5,25}", reference):
        raise ValueError("Invalid IBROWS reference")
    if not re.fullmatch(r"1[0-9]+", tan):
        raise ValueError("Invalid OneKhusa TAN")
    if type(amount_minor) is not int or not 0 < amount_minor < 10**15:
        raise ValueError("Invalid amount in tambala")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT INTO sandbox_orders(reference, tan, amount_minor) VALUES (?, ?, ?)",
            (reference, tan, amount_minor),
        )


def reconcile(db_path, event, raw_body):
    """Apply a verified callback once, preserving reversals on late success."""
    status_code, target = STATES[event]
    try:
        payload = json.loads(raw_body, parse_float=Decimal)
    except (ValueError, UnicodeDecodeError):
        return "invalid_payload"
    if not isinstance(payload, dict) or payload.get("transactionStatusCode") != status_code:
        return "invalid_payload"
    metadata = payload.get("metaData")
    if not isinstance(metadata, dict):
        return "invalid_payload"

    reference = metadata.get("referenceNumber")
    tan = metadata.get("timedAccountNumber")
    provider_reference = payload.get("transactionReferenceNumber")
    amount = payload.get("transactionAmount")
    currency = payload.get("currencyCode", "MWK")  # DTP callback examples omit currency.
    if not all(isinstance(value, str) for value in (reference, tan, provider_reference)):
        return "invalid_payload"
    if not re.fullmatch(r"[A-Za-z0-9]{5,25}", reference) or not re.fullmatch(r"1[0-9]+", tan):
        return "invalid_payload"
    if not re.fullmatch(r"[A-Za-z0-9]{1,64}", provider_reference) or currency != "MWK":
        return "invalid_payload"
    if type(amount) not in (int, Decimal) or not Decimal(amount).is_finite():
        return "invalid_payload"
    if not 0 < amount < 10**13:
        return "invalid_payload"
    exact_amount = Decimal(amount)
    if exact_amount != exact_amount.quantize(Decimal("0.01")):
        return "invalid_payload"
    minor = int(exact_amount * 100)

    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        order = db.execute(
            "SELECT tan, amount_minor, status, provider_reference FROM sandbox_orders WHERE reference = ?",
            (reference,),
        ).fetchone()
        if order is None:
            return "unknown_order"
        expected_tan, expected_amount, status, previous_reference = order
        if expected_tan != tan or expected_amount != minor:
            return "order_mismatch"
        if previous_reference is not None and previous_reference != provider_reference:
            return "transaction_conflict"
        owner = db.execute(
            "SELECT reference FROM sandbox_orders WHERE provider_reference = ?", (provider_reference,),
        ).fetchone()
        if owner is not None and owner[0] != reference:
            return "transaction_conflict"
        saved = db.execute(
            "INSERT OR IGNORE INTO sandbox_payment_events(provider_reference, event, order_reference) "
            "VALUES (?, ?, ?)",
            (provider_reference, event, reference),
        )
        if not saved.rowcount:
            return "duplicate"
        if status == "reversed":
            return "late_success"
        db.execute(
            "UPDATE sandbox_orders SET status = ?, provider_reference = ? WHERE reference = ?",
            (target, provider_reference, reference),
        )
        return target
