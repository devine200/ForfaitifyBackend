from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.auth_cookies import (
    clear_refresh_cookie,
    read_refresh_token,
    require_cookie_csrf,
    set_refresh_cookie,
)
from accounts.models import EmailOtp, NotificationPreference, UserSession
from accounts.otp import OtpError, issue_otp, verify_otp
from accounts.serializers import (
    EmailOtpSerializer,
    EmailSerializer,
    LoginSerializer,
    MeSerializer,
    NotificationPreferenceSerializer,
    ProfileUpdateSerializer,
    RegisterSerializer,
    ResetPasswordSerializer,
    UserSessionSerializer,
    ensure_profile,
    is_at_least_18,
    issue_tokens_for,
)
User = get_user_model()

INVALID_LOGIN = "Invalid email or password."


def _otp_error(exc: OtpError, status_code=400):
    return Response({"detail": str(exc), "code": exc.code}, status=status_code)


def _auth_token_response(user, *, status_code=200):
    """Issue tokens, set HttpOnly refresh cookie; access (+ user) only in JSON (AUDIT-017)."""
    payload = issue_tokens_for(user)
    body = {
        "access": payload["access"],
        "user": payload["user"],
    }
    response = Response(body, status=status_code)
    set_refresh_cookie(response, payload["refresh"])
    return response


def _attach_cosign_invite(user, invite_token: str | None = None) -> None:
    """Best-effort: link invite-link signups to the pending invoice cosigner row."""
    try:
        from cosign.services import attach_user_to_pending_cosigners

        attach_user_to_pending_cosigners(user=user, invite_token=invite_token)
    except Exception:
        # Registration must not fail if cosign attachment has an issue.
        pass


class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = RegisterSerializer(data=request.data)
        if not ser.is_valid():
            dob_errors = ser.errors.get("date_of_birth")
            if dob_errors:
                return Response({"detail": str(dob_errors[0]), "code": "underage"}, status=400)
            return Response(ser.errors, status=400)
        data = ser.validated_data
        email = data["email"].strip().lower()

        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                "full_name": data["full_name"],
                "country": data["country"],
                "phone": data["phone"],
                "date_of_birth": data["date_of_birth"],
                "is_active": False,
                "email_verified": False,
            },
        )
        role = data["role"]
        if not created:
            if user.email_verified:
                already = (role == "merchant" and user.has_merchant) or (
                    role == "investor" and user.has_investor
                )
                if already:
                    label = "merchant" if role == "merchant" else "investor"
                    return Response(
                        {
                            "detail": f"This email already has {label} access. Sign in instead.",
                            "code": "exists",
                        },
                        status=400,
                    )
                if not user.check_password(data["password"]):
                    return Response(
                        {
                            "detail": "Enter the password for this account to add the other role.",
                            "code": "password",
                        },
                        status=400,
                    )
                # The date in this form is already 18+. Replace a missing or underage
                # saved date so an earlier signup does not block every later attempt.
                if not user.date_of_birth or not is_at_least_18(user.date_of_birth):
                    user.date_of_birth = data["date_of_birth"]
                    user.save(update_fields=["date_of_birth", "updated_at"])
                if role == "investor":
                    try:
                        issue_otp(email, EmailOtp.Purpose.SIGNUP)
                    except OtpError as exc:
                        return _otp_error(exc)
                    return Response(
                        {
                            "detail": "Verification code sent.",
                            "code": "otp_required",
                            "email": email,
                        },
                        status=status.HTTP_201_CREATED,
                    )
                ensure_profile(user, role, business_name=data.get("business_name"))
                _attach_cosign_invite(user, data.get("cosign_invite_token"))
                return Response(
                    {
                        "detail": "Merchant access was added to your account. Sign in to continue.",
                        "code": "role_added",
                        "email": email,
                    }
                )
            user.full_name = data["full_name"]
            user.country = data["country"]
            user.phone = data["phone"]
            user.date_of_birth = data["date_of_birth"]
            user.is_active = False
            user.save()

        ensure_profile(user, role, business_name=data.get("business_name"))
        user.set_password(data["password"])
        user.save(update_fields=["password"])
        _attach_cosign_invite(user, data.get("cosign_invite_token"))

        try:
            issue_otp(email, EmailOtp.Purpose.SIGNUP)
        except OtpError as exc:
            return _otp_error(exc)

        return Response(
            {"detail": "Verification code sent.", "email": email},
            status=status.HTTP_201_CREATED,
        )


class VerifyEmailView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = EmailOtpSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].strip().lower()
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return Response({"detail": "Invalid or expired code.", "code": "otp_invalid"}, status=400)
        try:
            verify_otp(email, EmailOtp.Purpose.SIGNUP, ser.validated_data["otp"], consume=True)
        except OtpError as exc:
            return _otp_error(exc)

        if not user.email_verified or not user.is_active:
            user.is_active = True
            user.email_verified = True
            user.save(update_fields=["is_active", "email_verified", "updated_at"])
        _attach_cosign_invite(user, ser.validated_data.get("cosign_invite_token"))
        return _auth_token_response(user)


class ResendOtpView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = EmailSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].strip().lower()
        user = User.objects.filter(email=email).first()
        pending_investor = user is not None and user.email_verified and not user.has_investor
        if user is None or (user.email_verified and not pending_investor):
            return Response({"detail": "If an unverified account exists, a new code was sent."})
        try:
            issue_otp(email, EmailOtp.Purpose.SIGNUP)
        except OtpError as exc:
            return _otp_error(exc)
        return Response({"detail": "Verification code sent."})


class LoginView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = LoginSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].strip().lower()
        role = ser.validated_data["role"]
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return Response({"detail": INVALID_LOGIN, "code": "auth_error"}, status=400)

        password = ser.validated_data["password"]
        if not user.check_password(password):
            return Response({"detail": INVALID_LOGIN, "code": "auth_error"}, status=400)

        if user.account_status == "suspended":
            return Response({"detail": "Account suspended.", "code": "inactive"}, status=403)

        if not user.email_verified:
            return Response(
                {
                    "detail": "Verify your email to finish creating this account.",
                    "code": "email_unverified",
                },
                status=403,
            )

        if role == "admin" and not user.is_admin:
            return Response({"detail": "Not an admin account.", "code": "role"}, status=403)
        if role == "merchant" and not user.has_merchant:
            return Response(
                {
                    "detail": "This account does not have merchant access yet. Create a merchant account with the same email to add it.",
                    "code": "role",
                },
                status=403,
            )
        if role == "investor" and not user.has_investor:
            return Response(
                {
                    "detail": "This account does not have investor access yet. Create an investor account with the same email to add it.",
                    "code": "role",
                },
                status=403,
            )

        if not user.is_active:
            return Response({"detail": "Account inactive.", "code": "inactive"}, status=403)

        UserSession.objects.create(
            user=user,
            device_label=request.META.get("HTTP_USER_AGENT", "")[:255],
            ip=request.META.get("REMOTE_ADDR"),
        )
        return _auth_token_response(user)


class LogoutView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        # AUDIT-036: Origin allowlist + double-submit CSRF for cookie logout.
        from django.conf import settings

        from common.runtime import is_prod

        origin = (request.headers.get("Origin") or "").strip()
        allowed = set(getattr(settings, "CORS_ALLOWED_ORIGINS", []) or [])
        front = (getattr(settings, "FRONTEND_BASE_URL", "") or "").rstrip("/")
        if front:
            allowed.add(front)
        if is_prod() and not origin:
            return Response(
                {"detail": "Origin required.", "code": "origin_required"},
                status=403,
            )
        if origin and allowed and origin.rstrip("/") not in {o.rstrip("/") for o in allowed}:
            return Response({"detail": "Origin not allowed.", "code": "origin_denied"}, status=403)
        csrf_fail = require_cookie_csrf(request)
        if csrf_fail is not None:
            return csrf_fail
        refresh = read_refresh_token(request)
        if refresh:
            try:
                token = RefreshToken(refresh)
                token.blacklist()
            except Exception:
                pass
        response = Response({"detail": "Logged out."})
        clear_refresh_cookie(response)
        return response


class InvestorAgreementView(APIView):
    """Record acceptance, then open the investor profile."""

    def post(self, request):
        if request.data.get("accepted") is not True:
            return Response(
                {"detail": "Accept the investor agreement to continue.", "code": "agreement"},
                status=400,
            )
        if request.user.date_of_birth and not is_at_least_18(request.user.date_of_birth):
            return Response(
                {"detail": "You must be at least 18 years old.", "code": "underage"},
                status=400,
            )
        ensure_profile(request.user, "investor")
        user = User.objects.get(pk=request.user.pk)
        profile = user.investor_profile
        if profile.agreement_accepted_at is None:
            profile.agreement_accepted_at = timezone.now()
            profile.save(update_fields=["agreement_accepted_at", "updated_at"])
        return Response(MeSerializer(user).data)


class AddAccountRoleView(APIView):
    """Attach the other marketplace role to the signed-in account."""

    def post(self, request):
        role = str(request.data.get("role") or "").lower()
        if role not in ("merchant", "investor"):
            return Response({"detail": "role must be merchant or investor."}, status=400)
        user = User.objects.get(pk=request.user.pk)
        submitted = request.data.get("date_of_birth")
        if submitted:
            born = RegisterSerializer().fields["date_of_birth"].to_internal_value(submitted)
            if not is_at_least_18(born):
                return Response(
                    {"detail": "You must be at least 18 years old.", "code": "underage"},
                    status=400,
                )
            user.date_of_birth = born
            user.save(update_fields=["date_of_birth", "updated_at"])
        elif user.date_of_birth and not is_at_least_18(user.date_of_birth):
            return Response(
                {
                    "detail": "Add a date of birth showing you are at least 18 years old.",
                    "code": "underage",
                },
                status=400,
            )
        ensure_profile(user, role)
        user = User.objects.get(pk=user.pk)
        return Response(MeSerializer(user).data)


class ContinueVerificationView(APIView):
    """Send a signup OTP after a correct password on an unverified account."""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = LoginSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].strip().lower()
        user = User.objects.filter(email=email).first()
        if user is None or not user.check_password(ser.validated_data["password"]):
            return Response({"detail": INVALID_LOGIN, "code": "auth_error"}, status=400)
        if user.email_verified:
            return Response({"detail": "Email is already verified.", "code": "verified"}, status=400)
        try:
            issue_otp(email, EmailOtp.Purpose.SIGNUP)
        except OtpError as exc:
            return _otp_error(exc)
        return Response({"detail": "Verification code sent."})


class ForgotPasswordView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = EmailSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].strip().lower()
        user = User.objects.filter(email=email, email_verified=True).first()
        if user is not None:
            try:
                issue_otp(email, EmailOtp.Purpose.PASSWORD_RESET)
            except OtpError as exc:
                return _otp_error(exc)
        return Response({"detail": "If an account exists, a reset code was sent."})


class VerifyResetOtpView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = EmailOtpSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            verify_otp(
                ser.validated_data["email"],
                EmailOtp.Purpose.PASSWORD_RESET,
                ser.validated_data["otp"],
                consume=False,
            )
        except OtpError as exc:
            return _otp_error(exc)
        return Response({"detail": "OTP verified."})


class ResetPasswordView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = ResetPasswordSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        email = ser.validated_data["email"].strip().lower()
        try:
            verify_otp(email, EmailOtp.Purpose.PASSWORD_RESET, ser.validated_data["otp"], consume=True)
        except OtpError as exc:
            return _otp_error(exc)
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return Response({"detail": "Invalid or expired code.", "code": "otp_invalid"}, status=400)
        user.set_password(ser.validated_data["new_password"])
        user.save(update_fields=["password"])
        return Response({"detail": "Password updated."})


class MeView(APIView):
    def get(self, request):
        return Response(MeSerializer(request.user).data)

    def patch(self, request):
        ser = ProfileUpdateSerializer(data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        user = request.user
        for field in ("full_name", "phone", "country", "avatar_url"):
            if field in data:
                setattr(user, field, data[field])
        user.save()
        if hasattr(user, "merchant_profile"):
            mp = user.merchant_profile
            for field in ("business_name", "industry", "years_in_operation"):
                if field in data:
                    setattr(mp, field, data[field])
            mp.save()
        return Response(MeSerializer(user).data)


class SessionListView(generics.ListAPIView):
    serializer_class = UserSessionSerializer

    def get_queryset(self):
        return UserSession.objects.filter(user=self.request.user, revoked_at__isnull=True)


class SessionRevokeView(APIView):
    def delete(self, request, session_id):
        session = UserSession.objects.filter(user=request.user, id=session_id).first()
        if not session:
            return Response({"detail": "Not found."}, status=404)
        session.revoked_at = timezone.now()
        session.save(update_fields=["revoked_at"])
        return Response(status=204)


class NotificationPreferenceView(APIView):
    def get(self, request):
        qs = NotificationPreference.objects.filter(user=request.user)
        return Response(NotificationPreferenceSerializer(qs, many=True).data)

    def patch(self, request):
        items = request.data if isinstance(request.data, list) else [request.data]
        out = []
        for item in items:
            ser = NotificationPreferenceSerializer(data=item)
            ser.is_valid(raise_exception=True)
            obj, _ = NotificationPreference.objects.update_or_create(
                user=request.user,
                role_scope=ser.validated_data["role_scope"],
                category=ser.validated_data["category"],
                defaults={"enabled": ser.validated_data["enabled"]},
            )
            out.append(obj)
        return Response(NotificationPreferenceSerializer(out, many=True).data)


class WsTicketView(APIView):
    """Mint a single-use cache ticket for WebSocket auth (AUDIT-012 residual)."""

    def post(self, request):
        import secrets

        from django.core.cache import cache

        ticket = secrets.token_urlsafe(32)
        # Single-use: consumer deletes on resolve. TTL covers connect race only.
        cache.set(f"ws_ticket:{ticket}", str(request.user.id), timeout=60)
        return Response({"ticket": ticket})


class RefreshView(APIView):
    """Rotate refresh from HttpOnly cookie (preferred) or request body."""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        # AUDIT-036: Origin allowlist; require Origin in prod (cookie CSRF substitute).
        from django.conf import settings

        from common.runtime import is_prod

        origin = (request.headers.get("Origin") or "").strip()
        allowed = set(getattr(settings, "CORS_ALLOWED_ORIGINS", []) or [])
        front = (getattr(settings, "FRONTEND_BASE_URL", "") or "").rstrip("/")
        if front:
            allowed.add(front)
        if is_prod() and not origin:
            return Response(
                {"detail": "Origin required.", "code": "origin_required"},
                status=403,
            )
        if origin and allowed and origin.rstrip("/") not in {o.rstrip("/") for o in allowed}:
            return Response({"detail": "Origin not allowed.", "code": "origin_denied"}, status=403)
        csrf_fail = require_cookie_csrf(request)
        if csrf_fail is not None:
            return csrf_fail
        refresh = read_refresh_token(request)
        if not refresh:
            return Response(
                {"detail": "Refresh token required.", "code": "refresh_required"},
                status=400,
            )
        serializer = TokenRefreshSerializer(data={"refresh": refresh})
        if not serializer.is_valid():
            response = Response(
                {"detail": "Token is invalid or expired.", "code": "token_not_valid"},
                status=401,
            )
            clear_refresh_cookie(response)
            return response

        access = serializer.validated_data["access"]
        new_refresh = serializer.validated_data.get("refresh") or refresh
        response = Response({"access": str(access)})
        set_refresh_cookie(response, str(new_refresh))
        return response
