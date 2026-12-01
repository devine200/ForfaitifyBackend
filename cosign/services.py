"""Cosign invite helpers."""

from __future__ import annotations

from django.db.models import Q
from django.utils import timezone

from cosign.models import CoSigner, CosignInvite


def attach_user_to_pending_cosigners(*, user, invite_token: str | None = None) -> int:
    """
    Link a newly registered merchant to pending CoSigner rows from their invite.

    Matches by invite token (preferred when registering from the invite link)
    and/or invitee email. Sets party_user and syncs invitee_email so list APIs
    keep working.
    """
    if not getattr(user, "has_merchant", False):
        return 0

    token = (invite_token or "").strip()
    email = (user.email or "").strip().lower()
    if not token and not email:
        return 0

    filters = Q()
    if token:
        filters |= Q(invite__token=token)
    if email:
        filters |= Q(invite__invitee_email__iexact=email)

    rows = list(
        CoSigner.objects.filter(status=CoSigner.Status.PENDING)
        .filter(filters)
        .filter(Q(party_user__isnull=True) | Q(party_user=user))
        .select_related("invite")
    )
    if not rows:
        return 0

    attached = 0
    now = timezone.now()
    for cosigner in rows:
        invite = cosigner.invite
        if invite and invite.expires_at and invite.expires_at < now:
            if invite.status != CosignInvite.Status.EXPIRED:
                invite.status = CosignInvite.Status.EXPIRED
                invite.save(update_fields=["status", "updated_at"])
            # Still allow attach when the user came with the invite token —
            # they started onboarding before expiry.
            if not token or invite.token != token:
                continue

        update_fields = ["updated_at"]
        if cosigner.party_user_id != user.id:
            cosigner.party_user = user
            update_fields.append("party_user")
        if not cosigner.party_name and (user.full_name or email):
            cosigner.party_name = user.full_name or email
            update_fields.append("party_name")
        cosigner.save(update_fields=update_fields)
        attached += 1

        if invite and email and (invite.invitee_email or "").lower() != email:
            invite.invitee_email = email
            invite.save(update_fields=["invitee_email", "updated_at"])

    return attached
