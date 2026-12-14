"""Sandbox-only collector for verifying OneKhusa Request to Pay callbacks.

Run with gunicorn onekhusa_webhook:app. Configure the sandbox merchant number
and both event-specific webhook secrets as environment variables. This receiver
records verification in application logs. Set ONEKHUSA_SANDBOX_LEDGER_PATH
for a pre-initialized SQLite fixture, or set ONEKHUSA_SANDBOX_DATABASE_URL\nfor the dedicated sandbox PostgreSQL database.
"""
import hashlib
import hmac
import os
import re
import sqlite3

from onekhusa_sandbox_ledger import LedgerUnavailable, initialize_ledger, reconcile

from flask import Flask, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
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
