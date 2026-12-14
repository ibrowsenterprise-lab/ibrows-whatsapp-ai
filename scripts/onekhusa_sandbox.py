"""Test IBROWS collections against OneKhusa's sandbox.

Set ONEKHUSA_API_KEY, ONEKHUSA_API_SECRET, ONEKHUSA_ORGANISATION_ID,
ONEKHUSA_MERCHANT_ACCOUNT_NUMBER and ONEKHUSA_CAPTURED_BY in the environment.
CAPTURED_BY is the registered sandbox merchant user's email.

Create a MWK 5,000 CV and cover letter payment request:
    python scripts/onekhusa_sandbox.py IBROWSCV00001

Simulate paying the returned TAN using a connector from your sandbox:
    python scripts/onekhusa_sandbox.py IBROWSCV00001 --tan 11005533 --connector-id 212188

Simulate reversing a completed sandbox payment using its OneKhusa reference:
    python scripts/onekhusa_sandbox.py --reverse T261214EGAYXVQ

Use a new reference for each new test order. Reuse the same arguments if
retrying an interrupted call. The simulator response does not verify webhook
delivery or update any IBROWS order.
"""
import argparse
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE_URL = "https://api.onekhusa.com/sandbox/v1"
TEST_AMOUNT = 5000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post(path, payload, token=None, idempotency_key=None):
    headers = {"Content-Type": "application/json", "Accept-Language": "en"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    request = Request(
        BASE_URL + path, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            result = json.load(response)
    except HTTPError as error:
        hint = ""
        if path == "/account/getAccessToken":
            try:
                details = json.loads(error.read(16384))
                if isinstance(details, dict):
                    code = details.get("errorCode")
                    if isinstance(code, str) and re.fullmatch(r"[A-Z][0-9]{3}", code):
                        hint += f" Provider code: {code}."
                    errors = details.get("errors", [])
                    if isinstance(errors, (dict, list)):
                        issues = re.sub(r"[^a-z]", "", " ".join(str(item).lower() for item in errors))
                        labels = ("apiKey", "apiSecret", "organisationId", "organizationId", "merchantAccountNumber")
                        fields = [name for name in labels if name.lower() in issues]
                        if fields:
                            hint += " Validation fields: " + ", ".join(fields) + "."
            except (ValueError, OSError):
                pass
        raise SystemExit(f"OneKhusa returned HTTP {error.code} for {path}.{hint}") from None
    except (URLError, TimeoutError, ValueError):
        raise SystemExit(f"Could not read the OneKhusa response for {path}.") from None
    if not isinstance(result, dict):
        raise SystemExit(f"Unexpected OneKhusa response for {path}.")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reference", nargs="?")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--reverse", metavar="TRANSACTION_REFERENCE")
    operation.add_argument("--auth-only", action="store_true")
    parser.add_argument("--tan")
    parser.add_argument("--connector-id", type=int)
    args = parser.parse_args()
    if args.auth_only:
        if args.reference or args.tan is not None or args.connector_id is not None:
            parser.error("--auth-only does not take payment arguments")
    elif args.reverse is not None:
        if args.reference or args.tan is not None or args.connector_id is not None:
            parser.error("--reverse cannot be combined with a request reference, TAN or connector ID")
        if not re.fullmatch(r"[A-Za-z0-9]{5,64}", args.reverse):
            parser.error("--reverse requires a OneKhusa transaction reference")
    elif not re.fullmatch(r"[A-Za-z0-9]{5,25}", args.reference or ""):
        parser.error("reference must contain 5–25 ASCII letters or digits")
    if args.tan is not None or args.connector_id is not None:
        if not re.fullmatch(r"1[0-9]+", args.tan or "") or not args.connector_id or args.connector_id < 0:
            parser.error("simulation requires both a valid TAN and a positive connector ID")

    fields = ("API_KEY", "API_SECRET", "ORGANISATION_ID", "MERCHANT_ACCOUNT_NUMBER", "CAPTURED_BY")
    settings = {field: os.environ.get(f"ONEKHUSA_{field}", "").strip() for field in fields}
    missing = [f"ONEKHUSA_{field}" for field in fields if not settings[field]]
    if missing:
        parser.error("set these sandbox environment variables: " + ", ".join(missing))
    merchant = settings["MERCHANT_ACCOUNT_NUMBER"]
    if not re.fullmatch(r"[1-9][0-9]{7}", merchant):
        parser.error("merchant account number must contain eight digits")

    auth = post("/account/getAccessToken", {
        "apiKey": settings["API_KEY"],
        "apiSecret": settings["API_SECRET"],
        "organisationId": settings["ORGANISATION_ID"],
        "merchantAccountNumber": int(merchant),
    })
    token = auth.get("accessToken")
    if not isinstance(token, str) or not token:
        raise SystemExit("OneKhusa did not return an access token.")

    if args.auth_only:
        print("OneKhusa sandbox token request succeeded.")
        return

    if args.reverse is not None:
        post("/collections/reverse/simulate", {
            "merchantAccountNumber": int(merchant),
            "capturedBy": settings["CAPTURED_BY"],
            "transactionReferenceNumber": args.reverse,
        }, token, f"reverse-{args.reverse}")
        print(json.dumps({"sandbox": True, "status": "reversal_request_returned",
                          "providerReference": args.reverse}))
        return

    payment = {
        "merchantAccountNumber": int(merchant),
        "transactionAmount": TEST_AMOUNT,
        "capturedBy": settings["CAPTURED_BY"],
    }
    if args.tan:
        payment.update(timedAccountNumber=args.tan, connectorId=args.connector_id, currencyCode="MWK")
        result = post("/collections/requestToPay/addFakeTransaction", payment, token, f"simulate-{args.tan}")
        transaction = result.get("transaction")
        if not isinstance(transaction, dict) or transaction.get("transactionStatusCode") != "S":
            raise SystemExit("OneKhusa did not report a successful simulated payment.")
        print(json.dumps({
            "sandbox": True,
            "status": "simulated_payment_succeeded",
            "providerReference": transaction.get("transactionReferenceNumber"),
        }))
    else:
        payment.update(referenceNumber=args.reference, transactionDescription="IBROWS CV and cover letter sandbox order")
        result = post("/collections/requestToPay/initiate", payment, token, f"initiate-{args.reference}")
        tan = result.get("timedAccountNumber")
        if not isinstance(tan, str) or not re.fullmatch(r"1[0-9]+", tan):
            raise SystemExit("OneKhusa did not return a valid timed account number.")
        print(json.dumps({
            "sandbox": True,
            "reference": args.reference,
            "amountMWK": TEST_AMOUNT,
            "timedAccountNumber": tan,
            "expiresAt": result.get("expiryDate"),
        }))


if __name__ == "__main__":
    main()
