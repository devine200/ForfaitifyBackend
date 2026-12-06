"""AUDIT-021: PSP tx_ref must bind idempotency key + payload material."""

from __future__ import annotations

from django.test import SimpleTestCase

from utils.payments import _deterministic_ref


class DeterministicRefPayloadTests(SimpleTestCase):
    def test_same_payload_stable(self):
        a = _deterministic_ref(
            "fw_dep",
            idempotency_key="k1",
            user_id="u1",
            amount_cents=1000,
            kind="deposit",
        )
        b = _deterministic_ref(
            "fw_dep",
            idempotency_key="k1",
            user_id="u1",
            amount_cents=1000,
            kind="deposit",
        )
        self.assertEqual(a, b)

    def test_amount_change_changes_ref(self):
        a = _deterministic_ref(
            "fw_dep",
            idempotency_key="k1",
            user_id="u1",
            amount_cents=1000,
            kind="deposit",
        )
        b = _deterministic_ref(
            "fw_dep",
            idempotency_key="k1",
            user_id="u1",
            amount_cents=2000,
            kind="deposit",
        )
        self.assertNotEqual(a, b)

    def test_user_change_changes_ref(self):
        a = _deterministic_ref(
            "fw_dep",
            idempotency_key="k1",
            user_id="u1",
            amount_cents=1000,
            kind="deposit",
        )
        b = _deterministic_ref(
            "fw_dep",
            idempotency_key="k1",
            user_id="u2",
            amount_cents=1000,
            kind="deposit",
        )
        self.assertNotEqual(a, b)
