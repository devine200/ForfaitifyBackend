"""Batch-1 audit coverage: webhook auth, status, amount (AUDIT-001/002/003)."""

from __future__ import annotations

import json

from django.test import SimpleTestCase, override_settings

from utils import payments as payment_util


@override_settings(
    FORFAITIFY_MODE="test",
    PAYMENT_PROCESSOR="dummy",
    PAYMENT_WEBHOOK_SECRET="test-secret",
    PAYMENT_DUMMY_INSTANT_SETTLE=False,
)
class DummyWebhookSecurityTests(SimpleTestCase):
    def test_empty_signature_rejected(self):
        body = b'{"data":{"tx_ref":"x","status":"successful","amount_cents":100,"currency":"NGN"}}'
        self.assertFalse(payment_util.verify_webhook_signature({}, body))

    def test_wrong_signature_rejected(self):
        body = b'{"data":{"tx_ref":"x","status":"successful","amount_cents":100,"currency":"NGN"}}'
        self.assertFalse(
            payment_util.verify_webhook_signature({"x-payment-signature": "nope"}, body)
        )

    def test_valid_signature_accepted(self):
        body, headers = payment_util.build_signed_dummy_webhook_body(
            processor_ref="dummy_dep_abc",
            amount_cents=5000,
            currency="NGN",
        )
        self.assertTrue(payment_util.verify_webhook_signature(headers, body))

    def test_signature_header_case_insensitive(self):
        # AUDIT-030: differently cased header still verifies.
        body, headers = payment_util.build_signed_dummy_webhook_body(
            processor_ref="dummy_dep_abc",
            amount_cents=5000,
            currency="NGN",
        )
        secret = headers.get("x-payment-signature") or headers.get("X-Payment-Signature")
        self.assertTrue(
            payment_util.verify_webhook_signature({"X-Payment-Signature": secret}, body)
        )

    def test_missing_status_raises(self):
        body = json.dumps({"data": {"tx_ref": "r1", "amount_cents": 100, "currency": "NGN"}}).encode()
        with self.assertRaises(ValueError):
            payment_util.parse_webhook({}, body)

    def test_missing_amount_on_success_raises(self):
        body = json.dumps(
            {"data": {"tx_ref": "r1", "status": "successful", "currency": "NGN"}}
        ).encode()
        with self.assertRaises(ValueError):
            payment_util.parse_webhook({}, body)

    def test_decimal_major_units(self):
        body = json.dumps(
            {
                "data": {
                    "tx_ref": "r1",
                    "status": "successful",
                    "amount": "12.34",
                    "currency": "NGN",
                }
            }
        ).encode()
        event = payment_util.parse_webhook({}, body)
        self.assertEqual(event.amount_cents, 1234)
        self.assertEqual(event.status, "successful")


@override_settings(
    FORFAITIFY_MODE="prod",
    PAYMENT_PROCESSOR="dummy",
    PAYMENT_WEBHOOK_SECRET="test-secret",
)
class ProdDummyVerifyTests(SimpleTestCase):
    def test_dummy_verify_fails_in_prod(self):
        body, headers = payment_util.build_signed_dummy_webhook_body(
            processor_ref="dummy_dep_abc",
            amount_cents=100,
            currency="NGN",
        )
        self.assertFalse(payment_util.verify_webhook_signature(headers, body))


@override_settings(DOCUSIGN_WEBHOOK_SECRET="")
class DocuSignVerifyTests(SimpleTestCase):
    def test_empty_secret_fails_closed(self):
        from utils import docusign

        self.assertFalse(docusign.verify_webhook_signature({}, b"{}"))

    @override_settings(DOCUSIGN_WEBHOOK_SECRET="doc-secret")
    def test_compare_digest_accepts(self):
        from utils import docusign

        self.assertTrue(
            docusign.verify_webhook_signature(
                {"x-docusign-signature-1": "doc-secret"}, b"{}"
            )
        )
