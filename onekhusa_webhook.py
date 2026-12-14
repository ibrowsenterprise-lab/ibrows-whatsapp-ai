"""Sandbox-only collector for verifying OneKhusa Request to Pay callbacks.

Run with gunicorn onekhusa_webhook:app. Configure the sandbox merchant number
and both event-specific webhook secrets as environment variables. This receiver
records verification in application logs. Set ONEKHUSA_SANDBOX_LEDGER_PATH
for a pre-initialized SQLite fixture, or set ONEKHUSA_SANDBOX_DATABASE_URL
for the dedicated sandbox PostgreSQL database.
"""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from datetime import datetime

from onekhusa_sandbox_ledger import LedgerUnavailable, get_order_status, get_owned_order_status, get_owned_paid_receipt, initialize_ledger, issue_whatsapp_link, reconcile, redeem_whatsapp_link, register_order

from flask import Flask, jsonify, make_response, render_template, request, redirect, session, url_for

app = Flask(__name__)
app.config.update(
    MAX_CONTENT_LENGTH=64 * 1024,
    SESSION_COOKIE_NAME="ibrows_onekhusa_sandbox",
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
app.secret_key = os.environ.get("ONEKHUSA_SANDBOX_CHECKOUT_SESSION_SECRET")
CHECKOUT_REFERENCE_KEY = "onekhusa_sandbox_checkout_reference"
CV_CHECKOUT_AMOUNT_MINOR = 500000
EVENT_SECRETS = {
    "payrequest.success": "ONEKHUSA_SUCCESS_WEBHOOK_SECRET",
    "payrequest.reversed": "ONEKHUSA_REVERSED_WEBHOOK_SECRET",
}


SANDBOX_DATABASE_URL = os.environ.get("ONEKHUSA_SANDBOX_DATABASE_URL")
if SANDBOX_DATABASE_URL:
    initialize_ledger(SANDBOX_DATABASE_URL)


@app.post("/webhooks/onekhusa")
def receive_onekhusa_webhook():
    event = request.headers.get("X-OneKhusa-Webhook-Event")
    secret_name = EVENT_SECRETS.get(event)
    if not secret_name:
        return "", 400

    merchant = os.environ.get("ONEKHUSA_MERCHANT_ACCOUNT_NUMBER")
    secret = os.environ.get(secret_name)
    if not merchant or not secret:
        return "", 503
    callback_merchant = request.headers.get("X-OneKhusa-Merchant-Account-Number")
    if callback_merchant != merchant:
        app.logger.warning("OneKhusa sandbox %s rejected: merchant header %s", event,
                           "mismatch" if callback_merchant else "missing")
        return "", 401

    signature = request.headers.get("X-OneKhusa-Webhook-Signature", "")
    if not re.fullmatch(r"[0-9a-fA-F]{128}", signature):
        app.logger.warning("OneKhusa sandbox %s rejected: signature %s (length %d)",
                           event, "format invalid" if signature else "missing", len(signature))
        return "", 401
    body = request.get_data()
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        app.logger.warning("OneKhusa sandbox %s rejected: signature digest mismatch", event)
        return "", 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not payload:
        return "", 400

    ledger_path = SANDBOX_DATABASE_URL or os.environ.get("ONEKHUSA_SANDBOX_LEDGER_PATH")
    if ledger_path:
        try:
            result = reconcile(ledger_path, event, body)
        except (sqlite3.Error, LedgerUnavailable):
            app.logger.error("OneKhusa sandbox ledger unavailable")
            return "", 503
        app.logger.warning("OneKhusa sandbox reconciliation: %s", result)
        if result == "invalid_payload":
            return "", 400
        if result in {"unknown_order", "order_mismatch", "transaction_conflict"}:
            return "", 409

    app.logger.warning("Verified OneKhusa sandbox callback: %s", event)
    return "", 204


def sandbox_backend_token(variable):
    token = os.environ.get(variable)
    if not token:
        return None, ("", 503)
    supplied = request.headers.get("Authorization", "")
    if not hmac.compare_digest(supplied.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
        return None, ("", 401, {"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
    return token, None


def sandbox_status_response(reference, lookup, *lookup_args):
    if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9]{5,25}", reference):
        return "", 400
    ledger_path = SANDBOX_DATABASE_URL or os.environ.get("ONEKHUSA_SANDBOX_LEDGER_PATH")
    if not ledger_path:
        return "", 503
    try:
        status = lookup(ledger_path, reference, *lookup_args)
    except ValueError:
        return "", 400
    except (sqlite3.Error, LedgerUnavailable):
        app.logger.error("OneKhusa sandbox status ledger unavailable")
        return "", 503
    if status is None:
        return "", 404, {"Cache-Control": "no-store"}

    response = jsonify(reference=reference, status=status, sandbox=True)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/sandbox/payment-status/<reference>")
def sandbox_payment_status(reference):
    """Read status for authorized sandbox diagnostics."""
    _, error = sandbox_backend_token("ONEKHUSA_SANDBOX_STATUS_TOKEN")
    if error:
        return error
    return sandbox_status_response(reference, get_order_status)


@app.post("/sandbox/customer-payment-status")
def sandbox_customer_payment_status():
    """Accept only identities asserted by a trusted, authenticated backend."""
    _, error = sandbox_backend_token("ONEKHUSA_SANDBOX_STATUS_TOKEN")
    if error:
        return error
    owner_secret = os.environ.get("ONEKHUSA_SANDBOX_OWNER_SECRET")
    if not owner_secret:
        return "", 503
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("channel") not in ("website", "whatsapp"):
        return "", 400
    return sandbox_status_response(data.get("reference"), get_owned_order_status,
                                   data["channel"], data.get("identity"), owner_secret)


@app.get("/sandbox/payment-preview")
def sandbox_payment_preview():
    """Show only the fixed synthetic order, through both ownership checks."""
    owner_secret = os.environ.get("ONEKHUSA_SANDBOX_OWNER_SECRET")
    if not owner_secret or not SANDBOX_DATABASE_URL:
        return "Sandbox preview unavailable.", 503

    reference = "IBROWSPERSIST20261214"
    try:
        website = get_owned_order_status(SANDBOX_DATABASE_URL, reference, "website",
                                         "ibrows_synthetic_web_owner", owner_secret)
        whatsapp = get_owned_order_status(SANDBOX_DATABASE_URL, reference, "whatsapp",
                                          "15550100009", owner_secret)
    except (sqlite3.Error, LedgerUnavailable):
        return "Sandbox preview unavailable.", 503
    if website is None or whatsapp is None:
        return "Sandbox preview order unavailable.", 404

    messages = {
        "pending": "Your MWK 5,000 test payment is pending.",
        "expired": "The timed number for your MWK 5,000 test payment expired.",
        "paid": "Your MWK 5,000 test payment was received. Thank you.",
        "reversed": "Your MWK 5,000 test payment was reversed.",
    }
    response = make_response(render_template(
        "onekhusa_payment_preview.html", reference=reference,
        website_status=website.capitalize(), whatsapp_message=messages[whatsapp],
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/sandbox/orders")
def sandbox_register_order():
    """Register an issued sandbox TAN and its authenticated channel owners."""
    _, error = sandbox_backend_token("ONEKHUSA_SANDBOX_ORDER_TOKEN")
    if error:
        return error
    owner_secret = os.environ.get("ONEKHUSA_SANDBOX_OWNER_SECRET")
    if not SANDBOX_DATABASE_URL or not owner_secret:
        return "", 503
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("currency") != "MWK":
        return "", 400
    owners = data.get("owners", {})
    reference = data.get("reference")
    if not isinstance(owners, dict) or not owners.keys() <= {"website", "whatsapp"}:
        return "", 400
    website_checkout = data.get("websiteCheckout", False)
    if type(website_checkout) is not bool:
        return "", 400
    if website_checkout:
        if ("website" in owners or not isinstance(reference, str)
                or not re.fullmatch(r"CV[A-F0-9]{22}", reference)
                or data.get("amountMinor") != CV_CHECKOUT_AMOUNT_MINOR):
            return "", 400
        owners = {**owners, "website": checkout_website_owner(reference, owner_secret)}
    if not owners:
        return "", 400

    expires_at = None
    expiry_value = data.get("expiresAt")
    if expiry_value is not None:
        if not isinstance(expiry_value, str) or "T" not in expiry_value:
            return "", 400
        try:
            expiry = datetime.fromisoformat(expiry_value.replace("Z", "+00:00"))
            if expiry.utcoffset() is None:
                return "", 400
            expires_at = int(expiry.timestamp())
        except (ValueError, OverflowError, OSError):
            return "", 400
    try:
        outcome = register_order(SANDBOX_DATABASE_URL, data.get("reference"),
                                 data.get("timedAccountNumber"), data.get("amountMinor"),
                                 owners=owners, owner_secret=owner_secret, expires_at=expires_at)
    except ValueError:
        return "", 400
    except (sqlite3.Error, LedgerUnavailable):
        app.logger.error("OneKhusa sandbox order registration unavailable")
        return "", 503
    if outcome == "conflict":
        return "", 409
    response = jsonify(reference=data["reference"], registration=outcome, sandbox=True)
    response.headers["Cache-Control"] = "no-store"
    return response, 201 if outcome == "created" else 200


def checkout_website_owner(reference, secret):
    """Identify the same sandbox checkout in the signed session and registration."""
    return hmac.new(secret.encode(), f"checkout-owner:{reference}".encode(),
                    hashlib.sha256).hexdigest()


@app.route("/sandbox/checkout", methods=["GET", "POST"])
def sandbox_checkout():
    owner_secret = os.environ.get("ONEKHUSA_SANDBOX_OWNER_SECRET")
    if not SANDBOX_DATABASE_URL or not owner_secret or not app.secret_key:
        return "Sandbox checkout unavailable.", 503

    reference = session.get(CHECKOUT_REFERENCE_KEY)
    link_code = None
    if request.method == "POST":
        expected = session.get("onekhusa_sandbox_checkout_csrf", "")
        supplied = request.form.get("csrf", "")
        if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
            return "", 403
        if request.form.get("action") == "link":
            if reference is None:
                return "", 404
            try:
                link_code = issue_whatsapp_link(
                    SANDBOX_DATABASE_URL, reference, checkout_website_owner(reference, owner_secret), owner_secret,
                )
            except (sqlite3.Error, LedgerUnavailable):
                return "Sandbox checkout unavailable.", 503
            if link_code is None:
                return "This order is unavailable for linking or already linked.", 409
        else:
            if reference is None:
                session[CHECKOUT_REFERENCE_KEY] = f"CV{secrets.token_hex(11).upper()}"
            return redirect(url_for("sandbox_checkout"), code=303)

    csrf = session.get("onekhusa_sandbox_checkout_csrf")
    if csrf is None:
        csrf = secrets.token_urlsafe(24)
        session["onekhusa_sandbox_checkout_csrf"] = csrf
    status = None
    if reference is not None:
        try:
            status = get_owned_order_status(SANDBOX_DATABASE_URL, reference, "website",
                                            checkout_website_owner(reference, owner_secret),
                                            owner_secret)
        except (sqlite3.Error, LedgerUnavailable):
            return "Sandbox checkout unavailable.", 503
    response = make_response(render_template(
        "onekhusa_checkout.html", reference=reference, status=status, csrf=csrf, link_code=link_code,
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/sandbox/whatsapp-link")
def sandbox_redeem_whatsapp_link():
    _, error = sandbox_backend_token("ONEKHUSA_SANDBOX_STATUS_TOKEN")
    if error:
        return error
    owner_secret = os.environ.get("ONEKHUSA_SANDBOX_OWNER_SECRET")
    if not SANDBOX_DATABASE_URL or not owner_secret:
        return "", 503
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return "", 400
    try:
        reference = redeem_whatsapp_link(
            SANDBOX_DATABASE_URL, data.get("code"), data.get("identity"), owner_secret,
        )
    except ValueError:
        return "", 400
    except (sqlite3.Error, LedgerUnavailable):
        return "", 503
    if reference is None:
        return "", 404, {"Cache-Control": "no-store"}
    return jsonify(reference=reference, sandbox=True), 200, {"Cache-Control": "no-store"}


@app.get("/sandbox/checkout/receipt")
def sandbox_checkout_receipt():
    owner_secret = os.environ.get("ONEKHUSA_SANDBOX_OWNER_SECRET")
    if not SANDBOX_DATABASE_URL or not owner_secret or not app.secret_key:
        return "Sandbox receipt unavailable.", 503
    reference = session.get(CHECKOUT_REFERENCE_KEY)
    if not reference:
        return "Sandbox receipt unavailable.", 404, {"Cache-Control": "no-store"}
    try:
        receipt = get_owned_paid_receipt(SANDBOX_DATABASE_URL, reference,
                                         checkout_website_owner(reference, owner_secret), owner_secret)
    except (sqlite3.Error, LedgerUnavailable):
        return "Sandbox receipt unavailable.", 503
    if receipt is None:
        return "Sandbox receipt unavailable.", 404, {"Cache-Control": "no-store"}

    minor, payment_reference, _ = receipt
    kwacha, tambala = divmod(minor, 100)
    response = make_response(render_template(
        "onekhusa_receipt.html", reference=reference, payment_reference=payment_reference,
        amount=f"MWK {kwacha:,}.{tambala:02d}",
    ))
    response.headers["Cache-Control"] = "no-store"
    return response
