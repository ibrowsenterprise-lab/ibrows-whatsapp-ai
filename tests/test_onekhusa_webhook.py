import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from onekhusa_sandbox_ledger import register_order
from onekhusa_webhook import app


class OneKhusaWebhookTest(unittest.TestCase):
    def test_signed_callbacks_reconcile_a_sandbox_order(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "orders.sqlite3"
            register_order(ledger, "ORDER0001", "10000001", 500000)
            settings = {
                "ONEKHUSA_SANDBOX_LEDGER_PATH": str(ledger),
                "ONEKHUSA_MERCHANT_ACCOUNT_NUMBER": "12345678",
                "ONEKHUSA_SUCCESS_WEBHOOK_SECRET": "fixture-success",
                "ONEKHUSA_REVERSED_WEBHOOK_SECRET": "fixture-reversal",
            }

            def deliver(event="success", secret="fixture-success", amount=5000):
                body = json.dumps({
                    "transactionReferenceNumber": "TESTTX1",
                    "transactionAmount": amount,
                    "transactionStatusCode": "S" if event == "success" else "R",
                    "metaData": {"referenceNumber": "ORDER0001", "timedAccountNumber": "10000001"},
                }).encode()
                return client.post("/webhooks/onekhusa", data=body, content_type="application/json",
                                   headers={
                                       "X-OneKhusa-Webhook-Event": f"payrequest.{event}",
                                       "X-OneKhusa-Merchant-Account-Number": "12345678",
                                       "X-OneKhusa-Webhook-Signature": hmac.new(
                                           secret.encode(), body, hashlib.sha512,
                                       ).hexdigest(),
                                   }).status_code

            with patch.dict(os.environ, settings), app.test_client() as client, closing(sqlite3.connect(ledger)) as db:
                self.assertEqual(deliver(secret="wrong"), 401)
                self.assertEqual(deliver(amount=4999), 409)
                self.assertEqual(db.execute("SELECT status FROM sandbox_orders").fetchone(), ("pending",))
                self.assertEqual(deliver(), 204)
                self.assertEqual(deliver(), 204)
                self.assertEqual(db.execute("SELECT status FROM sandbox_orders").fetchone(), ("paid",))
                self.assertEqual(deliver("reversed"), 401)
                self.assertEqual(deliver("reversed", "fixture-reversal"), 204)
                self.assertEqual(deliver(), 204)
                self.assertEqual(db.execute("SELECT status FROM sandbox_orders").fetchone(), ("reversed",))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sandbox_payment_events").fetchone(), (2,))


if __name__ == "__main__":
    unittest.main()
