"""Reconcile signed OneKhusa events against pre-registered sandbox orders."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from decimal import Decimal

SCHEMA = """
CREATE TABLE IF NOT EXISTS sandbox_orders (
    reference TEXT PRIMARY KEY,
    tan TEXT NOT NULL UNIQUE,
    amount_minor BIGINT NOT NULL CHECK (amount_minor > 0),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid', 'reversed')),
    provider_reference TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS sandbox_order_access (
    order_reference TEXT NOT NULL REFERENCES sandbox_orders(reference),
    channel TEXT NOT NULL CHECK (channel IN ('website', 'whatsapp')),
    owner_digest TEXT NOT NULL,
    PRIMARY KEY (order_reference, channel)
);
CREATE TABLE IF NOT EXISTS sandbox_whatsapp_links (
    order_reference TEXT PRIMARY KEY REFERENCES sandbox_orders(reference),
    code_digest TEXT NOT NULL UNIQUE,
    expires_at BIGINT NOT NULL,
    redeemed_owner TEXT
);
CREATE TABLE IF NOT EXISTS sandbox_order_expiries (
    order_reference TEXT PRIMARY KEY REFERENCES sandbox_orders(reference),
    expires_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_payment_events (
    provider_reference TEXT NOT NULL,
    event TEXT NOT NULL,
    order_reference TEXT NOT NULL REFERENCES sandbox_orders(reference),
    received_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (provider_reference, event)
);
"""
class LedgerUnavailable(RuntimeError):
    """The configured PostgreSQL ledger cannot be reached or used."""


STATES = {"payrequest.success": ("S", "paid"), "payrequest.reversed": ("R", "reversed")}


@contextmanager
def ledger_connection(location):
    if str(location).startswith(("postgresql://", "postgres://")):
        try:
            import psycopg
        except ImportError as error:
            raise LedgerUnavailable("Install the PostgreSQL driver") from error
        try:
            with psycopg.connect(location, connect_timeout=5) as db:
                # Serialize sandbox events, including cross-order transaction conflicts.
                db.execute("SELECT pg_advisory_xact_lock(581602144)")
                yield lambda sql, values=(): db.execute(sql.replace("?", "%s"), values)
        except psycopg.Error as error:
            raise LedgerUnavailable("PostgreSQL ledger operation failed") from error
        return

    with closing(sqlite3.connect(location)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        yield db.execute


def initialize_ledger(location):
    with ledger_connection(location) as execute:
        for statement in SCHEMA.strip().split(";"):
            if statement.strip():
                execute(statement)


def presented_payment_status(result):
    if result is None:
        return None
    status, expires_at = result
    if status == "pending" and expires_at is not None and expires_at <= time.time():
        return "expired"
    return status


def get_order_status(location, reference):
    with ledger_connection(location) as execute:
        result = execute(
            "SELECT orders.status, expiry.expires_at FROM sandbox_orders AS orders "
            "LEFT JOIN sandbox_order_expiries AS expiry ON expiry.order_reference = orders.reference "
            "WHERE orders.reference = ?", (reference,),
        ).fetchone()
        return presented_payment_status(result)


def owner_digest(channel, identity, secret):
    """Derive a claim from an identity already authenticated by its backend."""
    if not isinstance(identity, str):
        raise ValueError("Invalid sandbox owner")
    if channel == "whatsapp":
        identity = identity.removeprefix("+")
        if not re.fullmatch(r"[1-9][0-9]{7,14}", identity):
            raise ValueError("Invalid WhatsApp sender")
    elif channel != "website" or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", identity):
        raise ValueError("Invalid website session owner")
    return hmac.new(secret.encode(), f"{channel}:{identity}".encode(), hashlib.sha256).hexdigest()


def bind_order_owner(location, reference, channel, identity, secret):
    """Bind an authenticated sandbox owner at order creation, with no reassignment."""
    digest = owner_digest(channel, identity, secret)
    with ledger_connection(location) as execute:
        execute(
            "INSERT INTO sandbox_order_access(order_reference, channel, owner_digest) VALUES (?, ?, ?) "
            "ON CONFLICT (order_reference, channel) DO NOTHING",
            (reference, channel, digest),
        )
        binding = execute(
            "SELECT owner_digest FROM sandbox_order_access WHERE order_reference = ? AND channel = ?",
            (reference, channel),
        ).fetchone()
        if binding is None or not hmac.compare_digest(binding[0], digest):
            raise ValueError("Sandbox order already bound to another owner")


def get_owned_order_status(location, reference, channel, identity, secret):
    digest = owner_digest(channel, identity, secret)
    with ledger_connection(location) as execute:
        result = execute(
            "SELECT orders.status, expiry.expires_at FROM sandbox_orders AS orders "
            "LEFT JOIN sandbox_order_expiries AS expiry ON expiry.order_reference = orders.reference "
            "JOIN sandbox_order_access AS access ON access.order_reference = orders.reference "
            "WHERE orders.reference = ? AND access.channel = ? AND access.owner_digest = ?",
            (reference, channel, digest),
        ).fetchone()
        return presented_payment_status(result)


def register_order(db_path, reference, tan, amount_minor, *, owners=None, owner_secret=None, expires_at=None):
    """Register one MWK payment attempt after OneKhusa issues its TAN."""
    if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9]{5,25}", reference):
        raise ValueError("Invalid IBROWS reference")
    if not isinstance(tan, str) or not re.fullmatch(r"1[0-9]+", tan):
        raise ValueError("Invalid OneKhusa TAN")
    if type(amount_minor) is not int or not 0 < amount_minor < 10**15:
        raise ValueError("Invalid amount in tambala")
    if expires_at is not None and (type(expires_at) is not int or not 0 < expires_at <= 253402300799):
        raise ValueError("Invalid sandbox expiry timestamp")
    if owners and not owner_secret:
        raise ValueError("Missing sandbox ownership secret")
    bindings = {channel: owner_digest(channel, identity, owner_secret)
                for channel, identity in (owners or {}).items()}
    initialize_ledger(db_path)
    with ledger_connection(db_path) as execute:
        created = execute(
            "INSERT INTO sandbox_orders(reference, tan, amount_minor) VALUES (?, ?, ?) "
            "ON CONFLICT DO NOTHING",
            (reference, tan, amount_minor),
        ).rowcount == 1
        if not created:
            existing = execute(
                "SELECT orders.tan, orders.amount_minor, expiry.expires_at FROM sandbox_orders AS orders "
                "LEFT JOIN sandbox_order_expiries AS expiry ON expiry.order_reference = orders.reference "
                "WHERE orders.reference = ?", (reference,),
            ).fetchone()
            existing_bindings = dict(execute(
                "SELECT channel, owner_digest FROM sandbox_order_access WHERE order_reference = ?",
                (reference,),
            ).fetchall())
            if existing != (tan, amount_minor, expires_at) or existing_bindings != bindings:
                return "conflict"
            return "existing"

        if expires_at is not None:
            execute("INSERT INTO sandbox_order_expiries(order_reference, expires_at) VALUES (?, ?)",
                    (reference, expires_at))
        for channel, digest in bindings.items():
            execute(
                "INSERT INTO sandbox_order_access(order_reference, channel, owner_digest) VALUES (?, ?, ?)",
                (reference, channel, digest),
            )
        return "created"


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

    with ledger_connection(db_path) as execute:
        order = execute(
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
        owner = execute(
            "SELECT reference FROM sandbox_orders WHERE provider_reference = ?", (provider_reference,),
        ).fetchone()
        if owner is not None and owner[0] != reference:
            return "transaction_conflict"
        saved = execute(
            "INSERT INTO sandbox_payment_events(provider_reference, event, order_reference) "
            "VALUES (?, ?, ?) ON CONFLICT (provider_reference, event) DO NOTHING",
            (provider_reference, event, reference),
        )
        if not saved.rowcount:
            return "duplicate"
        if status == "reversed":
            return "late_success"
        execute(
            "UPDATE sandbox_orders SET status = ?, provider_reference = ? WHERE reference = ?",
            (target, provider_reference, reference),
        )
        return target


def issue_whatsapp_link(location, reference, website_identity, secret):
    website = owner_digest("website", website_identity, secret)
    code = secrets.token_urlsafe(24)
    digest = hashlib.sha256(code.encode()).hexdigest()
    with ledger_connection(location) as execute:
        owner = execute(
            "SELECT owner_digest FROM sandbox_order_access WHERE order_reference = ? AND channel = 'website'",
            (reference,),
        ).fetchone()
        if owner is None or not hmac.compare_digest(owner[0], website):
            return None
        already_linked = execute(
            "SELECT 1 FROM sandbox_order_access WHERE order_reference = ? AND channel = 'whatsapp'",
            (reference,),
        ).fetchone()
        if already_linked:
            return None
        execute(
            "INSERT INTO sandbox_whatsapp_links(order_reference, code_digest, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT (order_reference) DO UPDATE SET code_digest = excluded.code_digest, "
            "expires_at = excluded.expires_at, redeemed_owner = NULL",
            (reference, digest, int(time.time()) + 600),
        )
        return code


def redeem_whatsapp_link(location, code, verified_sender, secret):
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", code):
        raise ValueError("Invalid sandbox link code")
    owner = owner_digest("whatsapp", verified_sender, secret)
    digest = hashlib.sha256(code.encode()).hexdigest()
    with ledger_connection(location) as execute:
        link = execute(
            "SELECT order_reference, expires_at, redeemed_owner FROM sandbox_whatsapp_links WHERE code_digest = ?",
            (digest,),
        ).fetchone()
        if link is None or link[1] <= int(time.time()):
            return None
        reference, _, redeemed_owner = link
        if redeemed_owner:
            return reference if hmac.compare_digest(redeemed_owner, owner) else None

        inserted = execute(
            "INSERT INTO sandbox_order_access(order_reference, channel, owner_digest) "
            "VALUES (?, 'whatsapp', ?) ON CONFLICT (order_reference, channel) DO NOTHING",
            (reference, owner),
        )
        if not inserted.rowcount:
            return None
        execute("UPDATE sandbox_whatsapp_links SET redeemed_owner = ? WHERE code_digest = ?",
                (owner, digest))
        return reference


def get_owned_paid_receipt(location, reference, website_identity, secret):
    digest = owner_digest("website", website_identity, secret)
    with ledger_connection(location) as execute:
        row = execute(
            "SELECT orders.amount_minor, orders.provider_reference, events.received_at "
            "FROM sandbox_orders AS orders "
            "JOIN sandbox_order_access AS access ON access.order_reference = orders.reference "
            "JOIN sandbox_payment_events AS events ON events.order_reference = orders.reference "
            "AND events.provider_reference = orders.provider_reference AND events.event = 'payrequest.success' "
            "WHERE orders.reference = ? AND access.channel = 'website' AND access.owner_digest = ? "
            "AND orders.status = 'paid'",
            (reference, digest),
        ).fetchone()
    return row
