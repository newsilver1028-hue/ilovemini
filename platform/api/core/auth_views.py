import logging
import re
import secrets
import hmac
import json
import urllib.error
import urllib.request
from datetime import timedelta
from urllib.parse import urlencode
import jwt
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.db import models, transaction
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import escape
from django.views import View
from .cafe_members import cafe_nickname
from .models import CafeNicknameCheck
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import ScopedRateThrottle
from .models import (NaverOAuthAttempt, MemberConsent, NaverIdentity, AppleIdentity,
                     Vehicle, VehicleOwnership, VehiclePlateHistory, LedgerEntry,
                     VehicleTransferCode,
                     LedgerEvidence, PointTransaction, RecordCorrectionRequest,
                     PushDevice, AttendanceCheckin, Reminder, PartnerBooking, PartnerReview,
                     MemberPreference, AppReviewAccount, PartnerStaff, Partner,
                     PartnerAccessRequest, ServiceEstimate, PartnerWorkOrder,
                     PartnerCustomer, PartnerVehicle, PartnerQuoteShare, OilOrder,
                     DoctorNote, DoctorReview, CafeQuestion, WebPushSubscription)

from .naver_auth import (digest, exchange_code, issue_grant, get_profile, jwt_pair, sync_identity,
                         user_for_profile, seal_grant, open_grant, save_identity_grant,
                         clear_expired_oauth_grants, NaverUnavailable)
from .apple_auth import (apple_revocation_configured, verify_apple_identity,
                         revoke_apple_authorization, AppleAuthorizationUnavailable)
from .integrity import ledger_record_hash
from .models import PointRedemptionRequest

class NaverAppRedirect(HttpResponseRedirect):
    allowed_schemes = ["ilovemini"]


class PartnerNaverLoginStartView(APIView):
    """Start Naver OAuth for an existing member applying to a selected partner."""
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "partner_naver_start"
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        if not settings.NAVER_CLIENT_ID or not settings.NAVER_CLIENT_SECRET or not settings.NAVER_REDIRECT_URI:
            messages.error(request, "네이버 로그인 설정을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.")
            return redirect("partner_admin:login")
        key = request.query_params.get("partner_id", "")
        partner = (Partner.objects.filter(pk=key, is_active=True).first()
                   if re.fullmatch(r"[1-9][0-9]{0,17}", key) else None)
        if partner is None:
            messages.error(request, "신청할 협력업체를 선택해 주세요.")
            return redirect("partner_admin:login")
        state = secrets.token_urlsafe(32)
        NaverOAuthAttempt.objects.create(
            flow=NaverOAuthAttempt.Flow.PARTNER_ADMIN,
            partner=partner,
            state_digest=digest(state),
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        query = urlencode({
            "response_type": "code",
            "client_id": settings.NAVER_CLIENT_ID,
            "redirect_uri": settings.NAVER_REDIRECT_URI,
            "state": state,
        })
        return redirect("https://nid.naver.com/oauth2.0/authorize?" + query)


def partner_login_redirect(error):
    return redirect(settings.ADMIN_CUSTOM_ORIGIN + "/partner-admin/login/?naver_error=" + error)


def partner_access(user, partner_id):
    from django.db.models import Q
    return PartnerStaff.objects.filter(
        user=user, partner_id=partner_id, is_active=True, partner__is_active=True,
    ).filter(Q(can_manage_bookings=True) | Q(can_verify_records=True)).exists()


def partner_user_for_naver_profile(profile, partner):
    identity = NaverIdentity.objects.select_related("user").filter(
        subject=str(profile.get("id", ""))
    ).first()
    if identity is None:
        return None
    user = identity.user
    if not user.is_active or user.is_superuser or AppReviewAccount.objects.filter(user=user).exists():
        return None
    staff = partner_access(user, partner.pk)
    return identity, user, staff


def partner_naver_handoff(ticket):
    action = escape(settings.ADMIN_CUSTOM_ORIGIN + "/partner-admin/naver/complete/")
    safe_ticket = escape(ticket)
    response = HttpResponse(
        "<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta name='referrer' content='no-referrer'><title>로그인 확인 중</title>"
        f"{render_to_string('brand_icons.html')}</head>"
        "<body><main><p>협력업체 계정을 확인하고 있습니다.</p>"
        f"<form id='handoff' method='post' action='{action}'>"
        f"<input type='hidden' name='ticket' value='{safe_ticket}'>"
        "<button type='submit'>계속</button></form></main>"
        "<script>document.getElementById('handoff').submit()</script></body></html>",
        content_type="text/html; charset=utf-8",
    )
    response["Cache-Control"] = "no-store, private"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = (
        "default-src 'none'; img-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        f"form-action {settings.ADMIN_CUSTOM_ORIGIN}; base-uri 'none'; frame-ancestors 'none'"
    )
    return response


def complete_partner_naver_callback(attempt, state, code):
    if not code:
        attempt.delete()
        return partner_login_redirect("cancelled")
    try:
        access_token = exchange_code(code, state)
        profile = get_profile(access_token)
    except NaverUnavailable:
        attempt.delete()
        return partner_login_redirect("provider")

    partner = attempt.partner
    if partner is None or not partner.is_active:
        attempt.delete()
        return partner_login_redirect("not_partner")
    match = partner_user_for_naver_profile(profile, partner)
    if match is None:
        attempt.delete()
        return partner_login_redirect("not_registered")
    identity, user, has_partner_access = match
    sync_identity(identity, profile)
    ticket = secrets.token_urlsafe(32)
    with transaction.atomic():
        attempt = NaverOAuthAttempt.objects.select_for_update().filter(pk=attempt.pk).first()
        if not attempt or attempt.consumed_at or attempt.expires_at <= timezone.now():
            return partner_login_redirect("expired")
        if not has_partner_access:
            # A login retry must never reset a review or change its selected permissions.
            if PartnerStaff.objects.filter(user=user, is_active=True).exclude(partner=partner).exists():
                attempt.delete()
                return partner_login_redirect("other_shop")
            application, _ = PartnerAccessRequest.objects.get_or_create(partner=partner, user=user)
            attempt.delete()
            return partner_login_redirect({
                "pending": "approval_pending", "rejected": "approval_rejected",
                "approved": "access_disabled",
            }[application.status])
        attempt.user = user
        attempt.ticket_digest = digest(ticket)
        attempt.consumed_at = timezone.now()
        attempt.expires_at = timezone.now() + timedelta(minutes=3)
        attempt.save(update_fields=["user", "ticket_digest", "consumed_at", "expires_at"])
    return partner_naver_handoff(ticket)


@method_decorator(csrf_exempt, name="dispatch")
class PartnerNaverLoginCompleteView(View):
    """Consume a short-lived, one-use handoff on the admin host to establish its session."""
    def post(self, request):
        ticket = request.POST.get("ticket", "")
        if not isinstance(ticket, str) or len(ticket) < 24:
            return partner_login_redirect("invalid")
        with transaction.atomic():
            attempt = NaverOAuthAttempt.objects.select_for_update().filter(
                flow=NaverOAuthAttempt.Flow.PARTNER_ADMIN,
                ticket_digest=digest(ticket),
                consumed_at__isnull=False,
                expires_at__gt=timezone.now(),
                user__isnull=False,
            ).first()
            if attempt is None:
                return partner_login_redirect("expired")
            user = attempt.user
            staff = partner_access(user, attempt.partner_id)
            if not staff or not user.is_active or user.is_superuser:
                attempt.delete()
                return partner_login_redirect("not_partner")
            attempt.delete()
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return redirect("partner_admin:index")


class NaverStartView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "naver_start"
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    def post(self, request):
        clear_expired_oauth_grants()
        if not settings.NAVER_CLIENT_ID or not settings.NAVER_CLIENT_SECRET or not settings.NAVER_REDIRECT_URI:
            return Response({"detail": "네이버 로그인 설정이 아직 완료되지 않았습니다."}, status=503)
        state = secrets.token_urlsafe(32)
        NaverOAuthAttempt.objects.create(state_digest=digest(state), expires_at=timezone.now() + timedelta(minutes=10))
        query = urlencode({"response_type": "code", "client_id": settings.NAVER_CLIENT_ID,
                          "redirect_uri": settings.NAVER_REDIRECT_URI, "state": state})
        return Response({"authorization_url": "https://nid.naver.com/oauth2.0/authorize?" + query})

class NaverCallbackView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    def get(self, request):
        clear_expired_oauth_grants()
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        if state.startswith("mdc_"):
            from .cafe_question import cafe_callback
            return cafe_callback(state, code if not request.query_params.get("error") else "")
        if not state:
            return Response({"detail": "네이버 로그인이 취소되었거나 인증에 실패했습니다."}, status=400)
        attempt = NaverOAuthAttempt.objects.filter(state_digest=digest(state), consumed_at__isnull=True,
                                                    expires_at__gt=timezone.now()).first()
        if not attempt:
            expired_partner_attempt = NaverOAuthAttempt.objects.filter(
                state_digest=digest(state), flow=NaverOAuthAttempt.Flow.PARTNER_ADMIN,
            ).first()
            if expired_partner_attempt:
                return partner_login_redirect("expired")
            return Response({"detail": "만료되었거나 올바르지 않은 로그인 요청입니다."}, status=400)
        if attempt.flow == NaverOAuthAttempt.Flow.PARTNER_ADMIN:
            if request.query_params.get("error") or not code:
                attempt.delete()
                return partner_login_redirect("cancelled")
            return complete_partner_naver_callback(attempt, state, code)
        if request.query_params.get("error") or not code:
            return Response({"detail": "네이버 로그인이 취소되었거나 인증에 실패했습니다."}, status=400)
        try:
            grant = issue_grant(code, state)
            access_token = grant["access_token"]
            profile = get_profile(access_token)
            if not profile.get("id"):
                return Response({"detail": "네이버 회원 정보를 확인할 수 없습니다."}, status=502)
            sealed_grant = seal_grant(grant)
            # Cafe publish can run before /complete copies the ticket. An existing
            # member's grant has to be on the identity as soon as Naver accepts the code.
            existing = NaverIdentity.objects.filter(subject=str(profile.get("id") or "")[:64]).first()
            if existing:
                save_identity_grant(existing, grant)
        except NaverUnavailable:
            return Response({"detail": "네이버 인증 서버에 연결하지 못했습니다."}, status=502)
        ticket = secrets.token_urlsafe(32)
        with transaction.atomic():
            attempt = NaverOAuthAttempt.objects.select_for_update().get(pk=attempt.pk)
            if attempt.consumed_at or attempt.expires_at <= timezone.now():
                return Response({"detail": "로그인 요청이 이미 사용되었거나 만료되었습니다."}, status=400)
            fields = ("id", "name", "email", "nickname", "profile_image", "gender", "birthday", "age", "birthyear", "mobile")
            attempt.profile_data = {key: str(profile[key])[:2048] for key in fields if profile.get(key)}
            attempt.provider_subject = str(profile["id"])[:64]
            attempt.nickname = str(profile.get("nickname", ""))[:80]
            attempt.ticket_digest = digest(ticket)
            attempt.sealed_grant = sealed_grant
            attempt.consumed_at = timezone.now()
            attempt.expires_at = timezone.now() + timedelta(minutes=3)
            attempt.save(update_fields=["profile_data", "provider_subject", "nickname", "ticket_digest", "sealed_grant", "consumed_at", "expires_at"])
        return NaverAppRedirect(settings.MOBILE_AUTH_REDIRECT_URI + "?" + urlencode({"ticket": ticket}))

class NaverCompleteView(APIView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "naver_complete"
    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    def post(self, request):
        clear_expired_oauth_grants()
        ticket = request.data.get("ticket", "")
        if request.data.get("terms_accepted") is not True or request.data.get("privacy_accepted") is not True:
            return Response({"detail": "이용약관과 개인정보 처리 안내에 동의해야 가입할 수 있습니다."}, status=400)
        if not isinstance(ticket, str) or len(ticket) < 24:
            return Response({"detail": "로그인 확인값이 올바르지 않습니다."}, status=400)
        with transaction.atomic():
            attempt = NaverOAuthAttempt.objects.select_for_update().filter(
                ticket_digest=digest(ticket), consumed_at__isnull=False,
                expires_at__gt=timezone.now(), provider_subject__gt="",
            ).first()
            if not attempt:
                return Response({"detail": "로그인 확인값이 만료되었거나 이미 사용되었습니다."}, status=400)
            profile = dict(attempt.profile_data or {})
            profile["id"] = attempt.provider_subject
            profile.setdefault("nickname", attempt.nickname)
            stored_grant = open_grant(attempt.sealed_grant)
            user = user_for_profile(profile)
            offer_alias = user.last_login is None and not cafe_nickname(user)
            now = timezone.now()
            user.last_login = now
            user.save(update_fields=["last_login"])
            MemberConsent.objects.update_or_create(user=user, defaults={
                "terms_accepted_at": now, "privacy_accepted_at": now,
                "marketing_opt_in": bool(request.data.get("marketing_opt_in", False)),
            })
            if stored_grant:
                save_identity_grant(user.naver_identity, stored_grant)
            attempt.user = user
            attempt.ticket_digest = None
            attempt.profile_data = {}
            attempt.sealed_grant = ""
            attempt.save(update_fields=["user", "ticket_digest", "profile_data", "sealed_grant"])
            tokens = jwt_pair(user)
            if offer_alias:
                tokens["cafe_nickname_prompt"] = True
        return Response(tokens)


class AppleLoginView(APIView):
    """Verify a native Sign in with Apple identity token and create an app session."""
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "apple_login"
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        token = request.data.get("identity_token", "")
        nonce = request.data.get("nonce", "")
        if request.data.get("terms_accepted") is not True or request.data.get("privacy_accepted") is not True:
            return Response({"detail": "이용약관과 개인정보 처리방침에 동의해야 가입할 수 있습니다."}, status=400)
        if not isinstance(token, str) or not token or not isinstance(nonce, str) or len(nonce) < 16:
            return Response({"detail": "Apple 로그인 정보가 올바르지 않습니다."}, status=400)
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or not header.get("kid"):
                raise jwt.InvalidTokenError("Unexpected signing key")
            with urllib.request.urlopen("https://appleid.apple.com/auth/keys", timeout=6) as response:
                jwks = json.loads(response.read())
            jwk = next((key for key in jwks.get("keys", []) if key.get("kid") == header["kid"]), None)
            if not jwk:
                raise jwt.InvalidTokenError("Unknown signing key")
            public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
            claims = jwt.decode(
                token, public_key, algorithms=["RS256"], audience=settings.APPLE_CLIENT_ID,
                issuer="https://appleid.apple.com", options={"require": ["exp", "iat", "sub", "nonce"]},
            )
            if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
                raise jwt.InvalidTokenError("Nonce mismatch")
        except (jwt.InvalidTokenError, jwt.PyJWKError, ValueError, KeyError, urllib.error.URLError, TimeoutError):
            return Response({"detail": "Apple 로그인을 확인할 수 없습니다. 다시 시도해 주세요."}, status=401)

        subject = str(claims.get("sub", ""))
        email = str(claims.get("email", ""))[:254]
        if not subject:
            return Response({"detail": "Apple 계정 식별값이 없습니다."}, status=401)
        with transaction.atomic():
            identity = AppleIdentity.objects.select_related("user").filter(subject=subject).first()
            if identity is None:
                User = get_user_model()
                username = "apple_" + digest(subject)[:40]
                user = User.objects.filter(username=username).first()
                if user is None:
                    user = User.objects.create_user(username=username, email=email, password=None)
                AppleIdentity.objects.create(user=user, subject=subject, email=email)
            else:
                user = identity.user
                if email and identity.email != email:
                    identity.email = email
                    identity.save(update_fields=["email"])
                if email and not user.email:
                    user.email = email
                    user.save(update_fields=["email"])
            now = timezone.now()
            user.last_login = now
            user.save(update_fields=["last_login"])
            MemberConsent.objects.update_or_create(user=user, defaults={
                "terms_accepted_at": now, "privacy_accepted_at": now,
                "marketing_opt_in": False,
            })
            tokens = jwt_pair(user)
        return Response(tokens)



class AppReviewLoginView(APIView):
    """Authenticate a demo account created by a site administrator for app review."""
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "review_login"
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        username = request.data.get("username", "")
        password = request.data.get("password", "")
        if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
            return Response({"detail": "아이디 또는 비밀번호를 확인해 주세요."}, status=400)

        with transaction.atomic():
            account = AppReviewAccount.objects.select_for_update().filter(
                username=username, is_active=True,
            ).first()
            if not account or not account.password_hash or not check_password(password, account.password_hash):
                return Response({"detail": "아이디 또는 비밀번호를 확인해 주세요."}, status=400)

            User = get_user_model()
            user = account.user
            if user is None:
                if User.objects.filter(username=username).exists():
                    return Response({"detail": "심사용 계정을 사용할 수 없습니다."}, status=503)
                user = User.objects.create_user(
                    username=username, password=None, first_name="앱 심사 데모",
                    is_active=True, is_staff=False, is_superuser=False,
                )
                account.user = user
                account.save(update_fields=["user", "updated_at"])
            if (not user.is_active or user.is_staff or user.is_superuser
                    or NaverIdentity.objects.filter(user=user).exists()
                    or PartnerStaff.objects.filter(user=user, is_active=True, partner__is_active=True).exists()):
                return Response({"detail": "심사용 계정을 사용할 수 없습니다."}, status=503)

            now = timezone.now()
            user.last_login = now
            user.save(update_fields=["last_login"])
            MemberConsent.objects.update_or_create(user=user, defaults={
                "terms_accepted_at": now, "privacy_accepted_at": now,
                "marketing_opt_in": False,
            })
            if not VehicleOwnership.objects.filter(user=user, ended_at__isnull=True).exists():
                vehicle = Vehicle.objects.create(
                    model_name="MINI Cooper S", generation="F56", model_year=2022,
                    manufacturer="MINI", current_odometer_km=46200,
                )
                VehicleOwnership.objects.create(user=user, vehicle=vehicle)
            tokens = jwt_pair(user)
        return Response(tokens)


def _scrub(value, needles):
    if not isinstance(value, str) or not value:
        return value
    for needle in needles:
        value = value.replace(needle, "")
    return value.strip()


def _scrub_json(value, needles):
    if isinstance(value, str):
        return _scrub(value, needles)
    if isinstance(value, list):
        return [_scrub_json(item, needles) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_json(item, needles) for key, item in value.items()}
    return value


def _identity_needles(user):
    values = [user.email, user.first_name, user.last_name]
    identity = NaverIdentity.objects.filter(user=user).first()
    if identity is not None:
        values.extend([
            identity.name, identity.email, identity.nickname, identity.cafe_nickname,
            identity.mobile, identity.profile_image,
        ])
    apple = AppleIdentity.objects.filter(user=user).first()
    if apple is not None:
        values.extend([apple.email, apple.cafe_nickname])
    for plate, nickname in Vehicle.objects.filter(ownerships__user=user).values_list(
        "plate_number", "nickname",
    ):
        values.extend([plate, nickname])
    values.extend(PartnerBooking.objects.filter(customer=user).values_list("contact_phone", flat=True))
    needles = []
    seen = set()
    for raw in values:
        text = (raw or "").strip()
        if len(text) < 3 or text in seen:
            continue
        seen.add(text)
        needles.append(text)
        digits = re.sub(r"\D", "", text)
        if len(digits) >= 8 and digits not in seen:
            seen.add(digits)
            needles.append(digits)
    return needles


def _extend_needles(needles, values):
    seen = set(needles)
    for raw in values:
        text = (raw or "").strip()
        if len(text) < 3 or text in seen:
            continue
        seen.add(text)
        needles.append(text)
        digits = re.sub(r"\D", "", text)
        if len(digits) >= 8 and digits not in seen:
            seen.add(digits)
            needles.append(digits)
    return needles


def detach_partner_records(user, needles):
    """Keep shop books, drop the member link, and strip customer identifiers."""
    needles = list(needles)
    booking_ids = list(
        PartnerBooking.objects.filter(customer=user).values_list("pk", flat=True)
    )
    for booking in PartnerBooking.objects.filter(pk__in=booking_ids):
        booking.customer = None
        booking.contact_phone = ""
        booking.customer_note = ""
        booking.partner_note = _scrub(booking.partner_note, needles)
        booking.cancellation_reason = _scrub(booking.cancellation_reason, needles)
        booking.save(update_fields=[
            "customer", "contact_phone", "customer_note", "partner_note",
            "cancellation_reason", "updated_at",
        ])
    orders = list(
        PartnerWorkOrder.objects.filter(booking_id__in=booking_ids).select_related(
            "partner_vehicle", "customer",
        )
    )
    _extend_needles(needles, [
        value
        for order in orders
        for value in (
            order.customer_name,
            order.contact_phone,
            order.plate_number,
            order.partner_vehicle.plate_number if order.partner_vehicle_id else "",
            order.partner_vehicle.vin if order.partner_vehicle_id else "",
        )
    ])
    customer_ids = [order.customer_id for order in orders if order.customer_id]
    anonymized_customers = []
    for row in PartnerCustomer.objects.filter(pk__in=customer_ids):
        linked = " ".join([row.name, row.phone, row.email, row.address, row.notes])
        if not any(needle and needle in linked for needle in needles):
            continue
        anonymized_customers.append(row.pk)
        row.name = "탈퇴한 회원"
        row.phone = ""
        row.email = ""
        row.address = ""
        row.notes = _scrub(row.notes, needles)
        row.save(update_fields=["name", "phone", "email", "address", "notes", "updated_at"])
    vehicle_ids = {order.partner_vehicle_id for order in orders if order.partner_vehicle_id}
    vehicle_ids.update(
        PartnerVehicle.objects.filter(customer_id__in=anonymized_customers).values_list("pk", flat=True)
    )
    for vehicle in PartnerVehicle.objects.filter(pk__in=vehicle_ids):
        blob = " ".join([vehicle.plate_number, vehicle.vin, vehicle.notes])
        if vehicle.customer_id not in anonymized_customers and not any(
            needle and needle in blob for needle in needles
        ):
            continue
        _extend_needles(needles, [vehicle.plate_number, vehicle.vin])
        vehicle.plate_number = f"x{vehicle.pk}"[:16]
        vehicle.vin = ""
        vehicle.notes = ""
        vehicle.save(update_fields=["plate_number", "vin", "notes"])
    for order in orders:
        order.customer_name = ""
        order.contact_phone = ""
        order.plate_number = ""
        order.customer_concern = _scrub(order.customer_concern, needles)
        order.customer_message = _scrub(order.customer_message, needles)
        order.internal_note = _scrub(order.internal_note, needles)
        order.quote_decline_reason = _scrub(order.quote_decline_reason, needles)
        order.items = _scrub_json(order.items, needles)
        order.save(update_fields=[
            "customer_name", "contact_phone", "plate_number", "customer_concern",
            "customer_message", "internal_note", "quote_decline_reason", "items",
            "updated_at",
        ])
    now = timezone.now()
    shares = PartnerQuoteShare.objects.filter(
        models.Q(work_order__booking_id__in=booking_ids) | models.Q(estimate__booking_id__in=booking_ids)
    )
    for share in shares:
        share.snapshot = _scrub_json(share.snapshot or {}, needles)
        if share.revoked_at is None:
            share.revoked_at = now
        share.save(update_fields=["snapshot", "revoked_at"])
    for estimate in ServiceEstimate.objects.filter(booking_id__in=booking_ids):
        estimate.note = _scrub(estimate.note, needles)
        estimate.items = _scrub_json(estimate.items, needles)
        estimate.save(update_fields=["note", "items"])
    OilOrder.objects.filter(customer=user).update(customer=None, phone="", note="")
    for tx in PointTransaction.objects.filter(user=user):
        memo = _scrub(tx.memo, needles)
        if memo != tx.memo:
            tx.memo = memo
            tx.save(update_fields=["memo"])
    DoctorNote.objects.filter(member=user).delete()
    DoctorReview.objects.filter(member=user).delete()
    CafeQuestion.objects.filter(member=user).delete()
    WebPushSubscription.objects.filter(user=user).delete()


class AccountDeletionView(APIView):
    """Disable a member login and erase directly identifying account data."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        linked = AppleIdentity.objects.filter(user=request.user).exists()
        return Response({
            "requires_apple_reauthentication": linked,
            "deletion_available": not linked or apple_revocation_configured(),
        })

    def delete(self, request):
        try:
            return self._delete_locked(request)
        except Exception as exc:
            logging.getLogger(__name__).error(
                "Account deletion failed: %s", type(exc).__name__,
            )
            return Response(
                {
                    "detail": (
                        "계정 삭제를 마치지 못했어요. 계정은 삭제되지 않았습니다. "
                        "잠시 후 다시 시도해 주세요. 그래도 안 되면 아이러브미니 네이버 카페에 "
                        "글을 남겨 문의해 주세요. https://cafe.naver.com/minilover"
                    ),
                },
                status=503,
            )

    def _delete_locked(self, request):
        now = timezone.now()
        with transaction.atomic():
            user = get_user_model().objects.select_for_update().get(pk=request.user.pk)
            if not user.is_active:
                return Response({"detail": "이미 삭제된 계정입니다."}, status=401)
            # Plates and names are cleared below, so capture them first.
            needles = _identity_needles(user)
            apple = AppleIdentity.objects.filter(user=user).first()
            if apple is not None:
                if not apple_revocation_configured():
                    return Response({"detail": "Apple 계정 연결 해제 설정을 준비 중입니다. 잠시 후 다시 시도해 주세요."}, status=503)
                token = request.data.get("apple_identity_token")
                nonce = request.data.get("apple_nonce")
                code = request.data.get("apple_authorization_code")
                if not all(isinstance(value, str) and value for value in (token, nonce, code)) or len(nonce) < 16:
                    return Response({"detail": "계정 삭제를 위해 Apple 본인 확인이 필요합니다."}, status=400)
                try:
                    claims = verify_apple_identity(token, nonce)
                    if not hmac.compare_digest(str(claims.get("sub", "")), apple.subject):
                        return Response({"detail": "가입한 Apple 계정으로 확인해 주세요."}, status=403)
                    revoke_apple_authorization(code, apple.subject)
                except (jwt.PyJWTError, ValueError, KeyError, urllib.error.URLError, TimeoutError):
                    return Response({"detail": "Apple 본인 확인을 완료하지 못했습니다. 다시 시도해 주세요."}, status=401)
                except AppleAuthorizationUnavailable:
                    return Response({"detail": "Apple 연결 해제를 완료하지 못했습니다. 계정은 삭제되지 않았습니다. 다시 시도해 주세요."}, status=503)
            owned_ids = VehicleOwnership.objects.filter(
                user=user, ended_at__isnull=True,
            ).values("vehicle_id")
            vehicles = list(Vehicle.objects.select_for_update().filter(
                pk__in=owned_ids,
            ))
            RecordCorrectionRequest.objects.filter(requested_by=user).delete()
            for vehicle in vehicles:
                Reminder.objects.filter(vehicle=vehicle).delete()
                entries = vehicle.ledger_entries.all()
                verified_ids = list(entries.filter(
                    source=LedgerEntry.Source.PARTNER,
                ).values_list("pk", flat=True))
                owner_ids = list(entries.filter(
                    source=LedgerEntry.Source.OWNER,
                ).values_list("pk", flat=True))

                retained_owner_ids = set()
                if owner_ids:
                    RecordCorrectionRequest.objects.filter(
                        models.Q(entry_id__in=owner_ids) |
                        models.Q(resolved_entry_id__in=owner_ids)
                    ).delete()
                    retained_owner_ids = set(LedgerEntry.objects.filter(
                        corrects_id__in=owner_ids,
                    ).values_list("corrects_id", flat=True))
                    retained_owner_ids |= set(PointTransaction.objects.filter(
                        ledger_entry_id__in=owner_ids,
                    ).values_list("ledger_entry_id", flat=True))
                    removable_ids = set(owner_ids) - retained_owner_ids
                    if removable_ids:
                        PointTransaction.objects.filter(
                            ledger_entry_id__in=removable_ids,
                        ).update(ledger_entry=None)
                        LedgerEvidence.objects.filter(entry_id__in=removable_ids).delete()
                        LedgerEntry.objects.filter(pk__in=removable_ids).update(corrects=None)
                        LedgerEntry.objects.filter(pk__in=removable_ids).delete()

                VehicleOwnership.objects.filter(vehicle=vehicle, user=user).update(
                    user=None, ended_at=now,
                )
                VehicleTransferCode.objects.filter(
                    vehicle=vehicle, accepted_at__isnull=True, invalidated_at__isnull=True,
                ).update(invalidated_at=now)
                VehiclePlateHistory.objects.filter(vehicle=vehicle).delete()
                if verified_ids or retained_owner_ids:
                    # Certified maintenance is kept for the disclosed one-year
                    # period, detached from the member and vehicle identifiers.
                    LedgerEvidence.objects.filter(entry__vehicle=vehicle).delete()
                    for entry in vehicle.ledger_entries.all():
                        entry.evidence_url = ""
                        entry.description = entry.get_kind_display()
                        entry.line_items = []
                        entry.part_number = ""
                        entry.correction_reason = ""
                        if entry.source == LedgerEntry.Source.PARTNER or entry.record_hash:
                            entry.record_hash = ledger_record_hash(entry)
                        entry.save(update_fields=["evidence_url", "description", "line_items",
                                                  "part_number", "correction_reason", "record_hash"])
                    vehicle.plate_number = ""
                    vehicle.vin_hash = ""
                    vehicle.nickname = ""
                    vehicle.passport_public = False
                    vehicle.retention_expires_at = now + timedelta(days=365)
                    vehicle.save(update_fields=[
                        "plate_number", "vin_hash", "nickname", "passport_public",
                        "retention_expires_at",
                    ])
                else:
                    vehicle.delete()

            # Remove the departed member's identity from older ownership rows,
            # while leaving any current owner's vehicle details untouched.
            VehicleOwnership.objects.filter(user=user).update(user=None)
            PointRedemptionRequest.objects.filter(
                member=user, status__in=[PointRedemptionRequest.Status.PENDING,
                                        PointRedemptionRequest.Status.APPROVED],
            ).update(status=PointRedemptionRequest.Status.CANCELLED, responded_at=now)

            PushDevice.objects.filter(user=user).delete()
            AttendanceCheckin.objects.filter(user=user).delete()
            detach_partner_records(user, needles)
            PartnerReview.objects.filter(user=user).delete()
            PartnerStaff.objects.filter(user=user).delete()
            MemberPreference.objects.filter(user=user).delete()
            naver_subject = NaverIdentity.objects.filter(user=user).values_list("subject", flat=True).first() or ""
            NaverOAuthAttempt.objects.filter(user=user).delete()
            if naver_subject:
                NaverOAuthAttempt.objects.filter(provider_subject=naver_subject).delete()
            clear_expired_oauth_grants()
            MemberConsent.objects.filter(user=user).delete()
            CafeNicknameCheck.objects.filter(user=user).delete()
            CafeNicknameCheck.objects.filter(verified_by=user).update(verified_by=None)
            NaverIdentity.objects.filter(user=user).delete()
            AppleIdentity.objects.filter(user=user).delete()
            AppReviewAccount.objects.filter(user=user).update(user=None)

            # Keep an unidentifiable inactive tombstone only for protected point
            # and verified-history audit references.
            user.username = f"deleted_{secrets.token_hex(16)}"
            user.email = ""
            user.first_name = ""
            user.last_name = ""
            user.last_login = None
            user.is_active = False
            user.set_unusable_password()
            user.save(update_fields=[
                "username", "email", "first_name", "last_name",
                "last_login", "is_active", "password",
            ])
        return Response(status=status.HTTP_204_NO_CONTENT)
