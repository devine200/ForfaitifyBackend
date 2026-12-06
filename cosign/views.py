import secrets
from datetime import timedelta

from django.db import models
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from common.permissions import HasAdminCapability, HasApprovedKyb, IsAdmin, IsMerchant
from common.runtime import allow_cosign_stub
from cosign.models import AgreementTemplate, CoSigner, CosignInvite
from cosign.serializers import (
    AgreementTemplateSerializer,
    CoSignerSerializer,
    CosignInviteSerializer,
    InviteCoSignerSerializer,
)
from invoices.models import Invoice
from notifications.emit import emit, invoice_room
from notifications.keys import key
from utils import docusign


class AgreementTemplateListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("fees.manage",)
    serializer_class = AgreementTemplateSerializer
    queryset = AgreementTemplate.objects.all()

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class AgreementTemplateUpdateView(generics.UpdateAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("fees.manage",)
    serializer_class = AgreementTemplateSerializer
    queryset = AgreementTemplate.objects.all()


class InviteCoSignerView(APIView):
    permission_classes = [IsMerchant]

    def post(self, request, pk):
        from invoices.services import signatures_complete

        ser = InviteCoSignerSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.get(pk=pk, merchant=request.user.merchant_profile)
        if signatures_complete(invoice):
            return Response(
                {
                    "detail": "All parties have already signed. New invites are closed.",
                    "code": "signatures_complete",
                },
                status=400,
            )
        data = ser.validated_data
        if not data.get("email") and not data.get("name"):
            return Response({"detail": "Provide email or name."}, status=400)

        # AUDIT-011: merchant cannot invite themselves as the second party.
        invitee_email = (data.get("email") or "").strip().lower()
        if not invitee_email:
            return Response({"detail": "Invitee email is required."}, status=400)
        if invitee_email == (request.user.email or "").strip().lower():
            return Response({"detail": "Cannot invite your own email as cosigner."}, status=400)

        token = secrets.token_urlsafe(24)
        invite = CosignInvite.objects.create(
            token=token,
            invoice=invoice,
            inviter=request.user.merchant_profile,
            invitee_email=data.get("email", ""),
            invitee_name=data.get("name", ""),
            expires_at=timezone.now() + timedelta(days=14),
        )
        template = None
        if data.get("template_id"):
            template = AgreementTemplate.objects.filter(id=data["template_id"]).first()
        else:
            template = AgreementTemplate.objects.filter(is_active=True).order_by("-version").first()
        docusign_tid = (template.docusign_template_id if template else "") or ""
        if not docusign_tid.strip() and not allow_cosign_stub():
            return Response(
                {
                    "detail": "An active DocuSign template_id is required for live co-sign.",
                    "code": "template_required",
                },
                status=400,
            )

        from django.conf import settings

        return_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/cosign/complete"
        try:
            envelope = docusign.create_envelope(
                template_id=docusign_tid or None,
                signer_email=invite.invitee_email or "signer@example.com",
                signer_name=invite.invitee_name or "Co-signer",
                document_name=f"Co-sign {invoice.code}",
                return_url=return_url,
            )
        except RuntimeError as exc:
            return Response({"detail": str(exc)}, status=502)
        cosigner = CoSigner.objects.create(
            invoice=invoice,
            invite=invite,
            party_name=invite.invitee_name or invite.invitee_email or "Co-signer",
            docusign_envelope_id=envelope.envelope_id,
        )
        buyer_label = (invite.invitee_name or invite.invitee_email or "").strip()
        if buyer_label and not (invoice.buyer_name or "").strip():
            invoice.buyer_name = buyer_label
            invoice.save(update_fields=["buyer_name", "updated_at"])
        invite_href = f"/invite/co-sign/{invite.token}"
        emit(
            event_type="cosign.invite.sent",
            user=request.user,
            role_scope="merchant",
            notification={
                "category": "invoiceUpdates",
                "kind": "warn",
                "title": f"Co-sign invite sent for {invoice.code}",
                "body": f"Waiting on {invite.invitee_name or invite.invitee_email or 'co-signer'}.",
                "href": f"/merchant/invoices/{invoice.id}",
            },
            invalidate=[
                key("merchantInvoice", str(invoice.id)),
                key("merchantInvoices"),
                key("cosignRequests"),
                key("notifications"),
            ],
            room=invoice_room(invoice.id),
            email="cosign" if invite.invitee_email else False,
            email_to=invite.invitee_email or None,
            idempotency_key=f"email:cosign.invite.sent:{invite.id}",
            email_context={
                "title": f"Co-sign requested for {invoice.code}",
                "body": (
                    f"{invite.inviter.business_name or request.user.full_name} invited you "
                    f"to co-sign an invoice on Forfaitify."
                ),
                "href": invite_href,
                "invoice_code": invoice.code,
                "inviter_name": invite.inviter.business_name or request.user.full_name,
                "invitee_name": invite.invitee_name,
                "cta_label": "Review and sign",
            },
        )
        # AUDIT-011: never return invitee signing_url to the merchant — email only.
        return Response(
            {
                "invite": CosignInviteSerializer(invite).data,
                "cosigner": CoSignerSerializer(cosigner).data,
            },
            status=status.HTTP_201_CREATED,
        )


class PublicCosignInviteView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request, token):
        invite = CosignInvite.objects.select_related("invoice", "inviter").filter(token=token).first()
        if not invite:
            return Response({"detail": "Invite not found.", "code": "invite_not_found"}, status=404)
        if invite.expires_at and invite.expires_at < timezone.now() and invite.status != CosignInvite.Status.EXPIRED:
            invite.status = CosignInvite.Status.EXPIRED
            invite.save(update_fields=["status", "updated_at"])
        inv = invite.invoice
        return Response(
            {
                "invite_id": str(invite.id),
                "token": invite.token,
                "status": invite.status,
                "invitee_name": invite.invitee_name,
                "invitee_email": invite.invitee_email,
                "inviter_name": invite.inviter.business_name or invite.inviter.user.full_name,
                "expires_at": invite.expires_at,
                "invoice": {
                    "id": str(inv.id),
                    "code": inv.code,
                    "name": inv.name,
                    "loan_amount_cents": inv.loan_amount_cents,
                    "due_date": inv.due_date,
                },
            }
        )


class CosignRequestListView(generics.ListAPIView):
    permission_classes = [IsMerchant]
    serializer_class = CoSignerSerializer

    def get_queryset(self):
        return CoSigner.objects.filter(
            status=CoSigner.Status.PENDING,
            party_user=self.request.user,
        ) | CoSigner.objects.filter(
            status=CoSigner.Status.PENDING,
            invite__invitee_email__iexact=self.request.user.email,
        )


class StartSigningView(APIView):
    permission_classes = [IsMerchant, HasApprovedKyb]

    def post(self, request, pk):
        # AUDIT-038: filter first — unauthorized gets 404 (no existence leak).
        cosigner = (
            CoSigner.objects.select_related("invite", "invoice")
            .filter(pk=pk)
            .filter(
                models.Q(party_user=request.user)
                | models.Q(invite__invitee_email__iexact=request.user.email)
            )
            .first()
        )
        if cosigner is None:
            return Response({"detail": "Not found."}, status=404)
        if cosigner.invite_id and cosigner.invite.expires_at and cosigner.invite.expires_at < timezone.now():
            return Response({"detail": "Invite expired."}, status=400)
        if cosigner.status == CoSigner.Status.SIGNED:
            return Response(
                {"detail": "This party has already signed.", "code": "already_signed"},
                status=400,
            )
        from django.conf import settings

        template = AgreementTemplate.objects.filter(is_active=True).order_by("-version").first()
        docusign_tid = (template.docusign_template_id if template else "") or ""
        if not docusign_tid.strip() and not allow_cosign_stub():
            return Response(
                {
                    "detail": "An active DocuSign template_id is required for live co-sign.",
                    "code": "template_required",
                },
                status=400,
            )
        return_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/cosign/complete"
        # AUDIT-011: refuse overwrite when a prior envelope is already completed.
        if cosigner.docusign_envelope_id and not allow_cosign_stub():
            try:
                prior = docusign.retrieve_envelope(cosigner.docusign_envelope_id)
            except Exception as exc:  # noqa: BLE001
                return Response({"detail": f"DocuSign verify failed: {exc}"}, status=502)
            prior_status = str(prior.get("status") or "").strip().lower()
            if prior_status in ("completed", "signed"):
                return Response(
                    {"detail": "Envelope already completed.", "code": "already_signed"},
                    status=400,
                )
            if prior_status not in ("voided", "declined", "deleted"):
                return Response(
                    {
                        "detail": "Signing already started for this party.",
                        "code": "envelope_exists",
                        "envelope_id": cosigner.docusign_envelope_id,
                    },
                    status=409,
                )
        try:
            envelope = docusign.create_envelope(
                template_id=docusign_tid or None,
                signer_email=request.user.email,
                signer_name=request.user.full_name or request.user.email,
                document_name=f"Co-sign {cosigner.invoice.code}",
                return_url=return_url,
            )
        except RuntimeError as exc:
            return Response({"detail": str(exc)}, status=502)
        cosigner.docusign_envelope_id = envelope.envelope_id
        cosigner.party_user = request.user
        cosigner.save(update_fields=["docusign_envelope_id", "party_user", "updated_at"])
        return Response({"signing_url": envelope.signing_url, "envelope_id": envelope.envelope_id})


class CompleteStubSigningView(APIView):
    """Mark a stub DocuSign envelope as signed after the frontend return URL.

    Test-mode only (COSIGN_MODE=stub). Only the invited cosigner may complete —
    not the invoice merchant.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from common.runtime import allow_cosign_stub

        if not allow_cosign_stub():
            return Response(
                {"detail": "Stub cosign completion is disabled in this runtime mode."},
                status=404,
            )
        envelope_id = (request.data.get("envelope_id") or "").strip()
        if not envelope_id.startswith("stub-env-"):
            return Response({"detail": "Only stub envelopes can be completed this way."}, status=400)
        cosigner = (
            CoSigner.objects.select_related("invite", "invoice", "invoice__merchant")
            .filter(docusign_envelope_id=envelope_id)
            .first()
        )
        if not cosigner:
            return Response({"detail": "Envelope not found."}, status=404)
        # Cosigner only: party_user or invitee email — never the merchant alone.
        allowed = cosigner.party_user_id == request.user.id or (
            cosigner.invite_id
            and cosigner.invite.invitee_email
            and cosigner.invite.invitee_email.lower() == (request.user.email or "").lower()
        )
        if not allowed:
            return Response(
                {
                    "detail": "Only the invited cosigner can complete stub signing.",
                    "code": "cosigner_only",
                },
                status=403,
            )
        if cosigner.status == CoSigner.Status.SIGNED:
            return Response(
                {
                    "ok": True,
                    "invoice_id": str(cosigner.invoice_id),
                    "cosigner_id": str(cosigner.id),
                    "status": cosigner.status,
                    "already_signed": True,
                }
            )
        cosigner.status = CoSigner.Status.SIGNED
        cosigner.signed_at = timezone.now()
        cosigner.party_user = request.user
        cosigner.save(update_fields=["status", "signed_at", "party_user", "updated_at"])
        if cosigner.invite_id:
            cosigner.invite.status = CosignInvite.Status.ACCEPTED
            cosigner.invite.save(update_fields=["status", "updated_at"])
        return Response(
            {
                "ok": True,
                "invoice_id": str(cosigner.invoice_id),
                "cosigner_id": str(cosigner.id),
                "status": cosigner.status,
            }
        )


class DocuSignWebhookView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from django.db import IntegrityError, transaction

        from cosign.models import DocuSignWebhookDelivery

        body = request.body
        headers = {k: v for k, v in request.headers.items()}
        if not docusign.verify_webhook_signature(headers, body):
            return Response({"detail": "Invalid signature."}, status=401)
        try:
            event = docusign.parse_webhook(headers, body)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        if not event.envelope_id:
            return Response({"detail": "envelopeId is required."}, status=400)

        try:
            with transaction.atomic():
                DocuSignWebhookDelivery.objects.create(
                    event_id=(event.event_id or f"{event.envelope_id}:{event.status}")[:128],
                    envelope_id=event.envelope_id[:128],
                )
                cosigner = (
                    CoSigner.objects.select_for_update(of=("self",))
                    .select_related("invite", "invoice", "invoice__merchant")
                    .filter(docusign_envelope_id=event.envelope_id)
                    .exclude(docusign_envelope_id="")
                    .first()
                )
                if not cosigner:
                    return Response({"ok": True})
                # Terminal guard: do not flip SIGNED/REJECTED on retries.
                if cosigner.status in (CoSigner.Status.SIGNED, CoSigner.Status.REJECTED):
                    return Response({"ok": True, "duplicate": True})
                if event.status == "signed":
                    # AUDIT-011: invitee slot must be linked to a non-owner party_user.
                    if cosigner.invite_id and (
                        not cosigner.party_user_id
                        or cosigner.party_user_id == cosigner.invoice.merchant.user_id
                    ):
                        return Response(
                            {"ok": False, "detail": "signer not linked"},
                            status=409,
                        )
                    if (
                        cosigner.invite_id
                        and cosigner.invite.expires_at
                        and cosigner.invite.expires_at < timezone.now()
                    ):
                        return Response({"ok": False, "detail": "invite expired"}, status=409)
                    # AUDIT-011: verify envelope at DocuSign before marking SIGNED.
                    try:
                        verified = docusign.retrieve_envelope(event.envelope_id)
                    except Exception as exc:  # noqa: BLE001
                        return Response(
                            {"detail": f"DocuSign verify failed: {exc}"},
                            status=502,
                        )
                    v_status = str(verified.get("status") or "").strip().lower()
                    if v_status not in ("completed", "signed"):
                        return Response({"ok": True, "detail": "not_completed_on_verify"})
                    cosigner.status = CoSigner.Status.SIGNED
                    cosigner.signed_at = timezone.now()
                elif event.status == "rejected":
                    cosigner.status = CoSigner.Status.REJECTED
                else:
                    return Response({"ok": True})
                cosigner.save(update_fields=["status", "signed_at", "updated_at"])
                if cosigner.invite_id:
                    cosigner.invite.status = (
                        CosignInvite.Status.ACCEPTED
                        if event.status == "signed"
                        else CosignInvite.Status.PENDING
                    )
                    cosigner.invite.save(update_fields=["status", "updated_at"])
        except IntegrityError:
            return Response({"ok": True, "duplicate": True})

        merchant_user = cosigner.invoice.merchant.user
        emit(
            event_type="cosign.status.changed",
            user=merchant_user,
            role_scope="merchant",
            notification={
                "category": "invoiceUpdates",
                "kind": "send" if event.status == "signed" else "alert",
                "title": f"Co-sign {event.status} · {cosigner.invoice.code}",
                "body": f"{cosigner.party_name} {event.status} the agreement.",
                "urgent": event.status == "rejected",
                "href": f"/merchant/invoices/{cosigner.invoice_id}",
            },
            invalidate=[
                key("merchantInvoice", str(cosigner.invoice_id)),
                key("merchantInvoices"),
                key("cosignRequests"),
                key("notifications"),
            ],
            room=invoice_room(cosigner.invoice_id),
            email="cosign",
            idempotency_key=f"email:cosign.status.changed:{cosigner.id}:{event.status}",
            email_context={
                "invoice_code": cosigner.invoice.code,
                "inviter_name": cosigner.party_name,
                "status": event.status,
            },
        )
        return Response({"ok": True})
