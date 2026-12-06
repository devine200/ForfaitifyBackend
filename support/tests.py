"""AUDIT-037: admin support mutations require support.manage."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from admin_ops.models import AdminMembership, AdminRole, ROLE_CAPABILITIES, ROLE_META
from support.models import SupportTicket

User = get_user_model()


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, DEBUG=True)
class SupportCapabilityTests(TestCase):
    def setUp(self):
        for slug, caps in ROLE_CAPABILITIES.items():
            name, description = ROLE_META[slug]
            AdminRole.objects.update_or_create(
                slug=slug,
                defaults={"name": name, "description": description, "capabilities": caps},
            )
        self.requester = User.objects.create_user(
            email="merchant@example.com",
            password="password12",
            is_active=True,
            email_verified=True,
        )
        self.ticket = SupportTicket.objects.create(
            requester=self.requester,
            role_scope="merchant",
            title="Help",
            topic="other",
            code="TK-TEST1",
        )
        self.admin = User.objects.create_user(
            email="admin@example.com",
            password="password12",
            is_active=True,
            is_admin=True,
            is_staff=True,
            email_verified=True,
        )
        # Compliance role has no support.manage.
        role = AdminRole.objects.get(slug="compliance")
        AdminMembership.objects.create(user=self.admin, role=role)
        self.client = APIClient()

    def test_admin_without_support_manage_cannot_reply(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post(
            f"/api/v1/support/tickets/{self.ticket.id}/messages",
            {"body": "hello"},
            format="json",
        )
        self.assertEqual(res.status_code, 403)

    def test_admin_without_support_manage_cannot_close(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post(
            f"/api/v1/support/tickets/{self.ticket.id}/close",
            {},
            format="json",
        )
        self.assertEqual(res.status_code, 403)

    def test_requester_can_reply(self):
        self.client.force_authenticate(self.requester)
        res = self.client.post(
            f"/api/v1/support/tickets/{self.ticket.id}/messages",
            {"body": "still broken"},
            format="json",
        )
        self.assertEqual(res.status_code, 201)
