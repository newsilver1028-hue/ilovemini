import logging
import base64
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework_simplejwt.tokens import RefreshToken
from .models import NaverIdentity, NaverOAuthAttempt
from .member_display import sync_profile_email

TOKEN_URL = "https://nid.naver.com/oauth2.0/token"


class NaverUnavailable(Exception):
    pass


class NaverRejected(NaverUnavailable):
    """Naver refused the authorization code or refresh token."""


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _clean_token(value):
    text = str(value or "")
    if not text or len(text) > 2048 or any(ch.isspace() for ch in text):
        return ""
    try:
        text.encode("ascii")
    except UnicodeError:
        return ""
    return text


def _box():
    # Fernet key is the urlsafe form of a 32-byte HMAC derived from SECRET_KEY.
    material = salted_hmac("naver.oauth.grant", "v1", algorithm="sha256").digest()
    return Fernet(base64.urlsafe_b64encode(material))


def _normalize(data, refresh=""):
    if not isinstance(data, dict):
        raise NaverRejected
    access = _clean_token(data.get("access_token"))
    kept = _clean_token(data.get("refresh_token") or refresh)
    if not access:
        raise NaverRejected
    try:
        seconds = int(data.get("expires_in", 3600))
    except (TypeError, ValueError):
        seconds = 3600
    seconds = max(30, min(seconds, 86400))
    return {
        "access_token": access,
        "refresh_token": kept,
        "expires_at": (timezone.now() + timedelta(seconds=seconds)).isoformat(),
    }


def _read_token_payload(response):
    try:
        data = json.loads(response.read().decode("utf-8"))
    except (ValueError, UnicodeError, AttributeError) as exc:
        raise NaverUnavailable from exc
    return data


def _token_request(params):
    if not settings.NAVER_CLIENT_ID or not settings.NAVER_CLIENT_SECRET:
        raise NaverUnavailable
    body = urllib.parse.urlencode(params).encode("utf-8")
    request = urllib.request.Request(TOKEN_URL, data=body, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            data = _read_token_payload(response)
    except urllib.error.HTTPError as exc:
        try:
            data = _read_token_payload(exc)
        except NaverUnavailable:
            raise NaverUnavailable from exc
        if isinstance(data, dict) and data.get("error"):
            raise NaverRejected from exc
        raise NaverUnavailable from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise NaverUnavailable from exc
    if not isinstance(data, dict) or data.get("error") or not data.get("access_token"):
        raise NaverRejected
    return data


def issue_grant(code, state):
    """Exchange an authorization code for an access token and a refresh token."""
    return _normalize(_token_request({
        "grant_type": "authorization_code",
        "client_id": settings.NAVER_CLIENT_ID,
        "client_secret": settings.NAVER_CLIENT_SECRET,
        "code": code,
        "state": state,
    }))


def exchange_code(code, state):
    return issue_grant(code, state)["access_token"]


def refresh_grant(refresh_token):
    """Issue a new access token. Naver keeps the same refresh token."""
    return _normalize(_token_request({
        "grant_type": "refresh_token",
        "client_id": settings.NAVER_CLIENT_ID,
        "client_secret": settings.NAVER_CLIENT_SECRET,
        "refresh_token": refresh_token,
    }), refresh=refresh_token)


def seal_grant(grant):
    if not grant or "expires_at" not in grant:
        grant = _normalize(grant or {})
    access = _clean_token(grant.get("access_token"))
    refresh = _clean_token(grant.get("refresh_token"))
    if not access:
        raise NaverRejected
    payload = json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": grant["expires_at"],
    }, separators=(",", ":")).encode("utf-8")
    return _box().encrypt(payload).decode("ascii")


def open_grant(sealed):
    if not sealed:
        return None
    try:
        data = json.loads(_box().decrypt(sealed.encode("ascii")).decode("utf-8"))
    except (InvalidToken, ValueError, TypeError, UnicodeError):
        return None
    access = _clean_token(data.get("access_token") if isinstance(data, dict) else "")
    if not access:
        return None
    return {
        "access_token": access,
        "refresh_token": _clean_token(data.get("refresh_token")),
        "expires_at": str(data.get("expires_at") or ""),
    }


def save_identity_grant(identity, grant):
    identity.oauth_grant = seal_grant(grant)
    identity.save(update_fields=["oauth_grant"])


def grant_expired(grant, now=None):
    now = now or timezone.now()
    try:
        expires = datetime.fromisoformat((grant or {}).get("expires_at") or "")
    except (TypeError, ValueError):
        return True
    if timezone.is_naive(expires):
        expires = timezone.make_aware(expires, timezone.get_current_timezone())
    return expires <= now + timedelta(seconds=60)


def select_access(grant, sealed=""):
    """Choose a stored access token without calling Naver.

    Returns ('ok', token), ('refresh', None), or ('none', None).
    """
    if sealed and (not grant or grant.get("access_token") != sealed or not grant_expired(grant)):
        return "ok", sealed
    if not sealed and grant and not grant_expired(grant):
        return "ok", grant["access_token"]
    if (grant or {}).get("refresh_token"):
        return "refresh", None
    return "none", None


def clear_expired_oauth_grants():
    """Drop provider tokens left on login attempts that can no longer be redeemed."""
    NaverOAuthAttempt.objects.filter(expires_at__lte=timezone.now()).exclude(sealed_grant="").update(sealed_grant="")


def refresh_identity(identity):
    grant = open_grant(getattr(identity, "oauth_grant", ""))
    refresh = (grant or {}).get("refresh_token") or ""
    if not refresh:
        raise NaverRejected
    refreshed = refresh_grant(refresh)
    save_identity_grant(identity, refreshed)
    return refreshed["access_token"]


def get_profile(access_token):
    request = urllib.request.Request(
        "https://openapi.naver.com/v1/nid/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            data = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise NaverUnavailable from exc
    profile = data.get("response") or {}
    if data.get("resultcode") != "00" or not profile.get("id"):
        raise NaverUnavailable
    logging.getLogger(__name__).warning(
        "NAVER_RAW_PROFILE name_key=%s email_key=%s name_value=%s email_value=%s",
        "name" in profile, "email" in profile, bool(profile.get("name")), bool(profile.get("email")),
    )
    return profile


def sync_identity(identity, profile):
    changed = []
    for field in ("name", "email", "nickname", "profile_image", "gender", "birthday", "age", "birthyear", "mobile"):
        value = str(profile.get(field) or "").strip()
        limit = identity._meta.get_field(field).max_length
        value = value[:limit] if limit else value
        if value and getattr(identity, field) != value:
            setattr(identity, field, value)
            changed.append(field)
    if changed:
        identity.save(update_fields=changed)
    sync_profile_email(identity.user, profile)


def user_for_profile(profile):
    User = get_user_model()
    subject = str(profile["id"])
    try:
        with transaction.atomic():
            identity = NaverIdentity.objects.select_related("user").filter(subject=subject).first()
            if identity is None:
                user = User.objects.create_user(username="naver_" + digest(subject)[:40], password=None)
                identity = NaverIdentity.objects.create(user=user, subject=subject)
            sync_identity(identity, profile)
            return identity.user
    except IntegrityError:
        identity = NaverIdentity.objects.select_related("user").get(subject=subject)
        sync_identity(identity, profile)
        return identity.user


def jwt_pair(user):
    refresh = RefreshToken.for_user(user)
    return {"access": str(refresh.access_token), "refresh": str(refresh)}
