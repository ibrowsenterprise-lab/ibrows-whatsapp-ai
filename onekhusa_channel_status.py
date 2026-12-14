"""Read sandbox OneKhusa order status from authenticated IBROWS entry points."""
import os
import re
import secrets

import requests

STATUS_URL = "https://ibrows-onekhusa-sandbox.onrender.com/sandbox/customer-payment-status"
LINK_URL = "https://ibrows-onekhusa-sandbox.onrender.com/sandbox/whatsapp-link"
LINK_COMMAND = re.compile(r"sandbox link ([A-Za-z0-9_-]{32})", re.IGNORECASE)
WEBSITE_OWNER_SESSION_KEY = "onekhusa_sandbox_checkout_owner"
STATUS_MESSAGES = {
    "pending": "Your sandbox payment is pending.",
    "expired": "Your sandbox payment number expired. Contact IBROWS to check the order before paying.",
    "paid": "Your sandbox payment was received.",
    "reversed": "Your sandbox payment was reversed.",
}


class StatusUnavailable(RuntimeError):
    """The sandbox status service could not provide a trustworthy result."""


def website_checkout_owner(session):
    """Call when registering a website order and bind the returned owner to it."""
    owner = session.get(WEBSITE_OWNER_SESSION_KEY)
    if owner is None:
        owner = secrets.token_urlsafe(24)
        session[WEBSITE_OWNER_SESSION_KEY] = owner
    return owner


def sandbox_status_enabled():
    return bool(os.environ.get("ONEKHUSA_SANDBOX_CHANNEL_STATUS_TOKEN"))


def lookup_sandbox_status(reference, channel, identity):
    token = os.environ.get("ONEKHUSA_SANDBOX_CHANNEL_STATUS_TOKEN")
    if not token:
        raise StatusUnavailable()
    try:
        response = requests.post(
            STATUS_URL,
            headers={"Authorization": f"Bearer {token}"},
            json={"reference": reference, "channel": channel, "identity": identity},
            timeout=(3, 8),
            allow_redirects=False,
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise StatusUnavailable()
        payload = response.json()
    except (requests.RequestException, ValueError):
        raise StatusUnavailable() from None

    if not isinstance(payload, dict):
        raise StatusUnavailable()
    status = payload.get("status")
    if (payload.get("sandbox") is not True or payload.get("reference") != reference
            or not isinstance(status, str) or status not in STATUS_MESSAGES):
        raise StatusUnavailable()
    return status


def sandbox_whatsapp_status_reply(customer_number, message):
    """Use the sender extracted from the signed Meta webhook, never message text."""
    normalized = " ".join(message.split())
    link = LINK_COMMAND.fullmatch(normalized)
    if link and sandbox_status_enabled():
        return redeem_sandbox_whatsapp_link(customer_number, link.group(1))
    command = re.fullmatch(r"sandbox payment status ([A-Za-z0-9]{5,25})", normalized, re.IGNORECASE)
    if not command or not sandbox_status_enabled():
        return None
    reference = command.group(1).upper()
    try:
        status = lookup_sandbox_status(reference, "whatsapp", customer_number)
    except StatusUnavailable:
        return "The sandbox payment status is temporarily unavailable. Please try again."
    if status is None:
        return "I couldn’t find that sandbox order for this WhatsApp number."
    return f"{STATUS_MESSAGES[status]} Order {reference}."


def register_sandbox_website_status(app):
    from flask import jsonify, session

    @app.get("/sandbox/checkout/payment-status/<reference>")
    def sandbox_website_status(reference):
        headers = {"Cache-Control": "no-store"}
        if not sandbox_status_enabled() or not re.fullmatch(r"[A-Za-z0-9]{5,25}", reference):
            return "", 404, headers
        owner = session.get(WEBSITE_OWNER_SESSION_KEY)
        if not owner:
            return "", 404, headers
        try:
            status = lookup_sandbox_status(reference, "website", owner)
        except StatusUnavailable:
            return "", 503, headers
        if status is None:
            return "", 404, headers
        return jsonify(reference=reference, status=status, sandbox=True), 200, headers


def sandbox_whatsapp_history_text(message):
    return "Sandbox WhatsApp link requested" if LINK_COMMAND.fullmatch(" ".join(message.split())) else message


def redeem_sandbox_whatsapp_link(verified_sender, code):
    token = os.environ.get("ONEKHUSA_SANDBOX_CHANNEL_STATUS_TOKEN")
    try:
        response = requests.post(
            LINK_URL,
            headers={"Authorization": f"Bearer {token}"},
            json={"code": code, "identity": verified_sender},
            timeout=(3, 8),
            allow_redirects=False,
        )
        if response.status_code in (400, 404):
            return "That sandbox link code is invalid or expired. Request a new code in your checkout."
        if response.status_code == 200:
            payload = response.json()
            reference = payload.get("reference") if isinstance(payload, dict) else None
            if isinstance(reference, str) and re.fullmatch(r"[A-Za-z0-9]{5,25}", reference):
                return f"Sandbox order {reference} is linked. Send sandbox payment status {reference} to check it."
    except (requests.RequestException, ValueError):
        pass
    return "The sandbox order could not be linked right now. Please try again."
