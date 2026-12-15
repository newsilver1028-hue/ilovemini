"""Validate the existing browser subscription key pair without sending a push."""
import base64
import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from py_vapid import Vapid


def _decode(value):
    encoded = b"".join(value.split())
    return base64.b64decode(encoded + b"=" * (-len(encoded) % 4), altchars=b"-_", validate=True)


def _load_private(value):
    # pywebpush interprets strings as either file names or Base64 raw/DER.
    # A PEM *value* (including Render's escaped line breaks) needs framing removed.
    value = value.strip().strip("\"'").strip()
    if os.path.isfile(value):
        data = Path(value).read_bytes().strip()
    else:
        data = value.encode("ascii")
    if re.fullmatch(rb"[0-9a-fA-F]{64}", data):
        data = bytes.fromhex(data.decode("ascii"))
    elif not data.startswith(b"-----BEGIN"):
        data = _decode(data)
    if data.startswith(b"-----BEGIN"):
        data = data.replace(b"\\r", b"").replace(b"\\n", b"\n").strip()
        pem = re.fullmatch(rb"-----BEGIN ((?:EC )?PRIVATE KEY)-----(.+)-----END \1-----", data, re.S)
        if not pem:
            raise ValueError("Unsupported PEM")
        data = _decode(pem[2])
    if len(data) == 32:
        return ec.derive_private_key(int.from_bytes(data, "big"), ec.SECP256R1())
    key = serialization.load_der_private_key(data, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Expected a P-256 signing key")
    return key


@lru_cache(maxsize=1)
def _validate(private, public, subject):
    # Keep failures local to web push. Never include key material or provider
    # exception text in the logs, and never generate replacement keys here.
    if not private or not public:
        return None, "key missing"
    stage = "private key format"
    try:
        key = _load_private(private)
        stage = "public key format"
        expected = _decode(public.encode("ascii"))
        actual = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        )
        if expected != actual:
            return None, "key pair mismatch"
        # py-vapid accepts an HTTPS origin or a mailto address, not a URL path.
        stage = "subject"
        parsed = urlsplit(subject)
        if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
            subject = "https://" + parsed.hostname
        elif parsed.scheme != "mailto":
            return None, stage
        signer = Vapid(key)
        # Sign and verify a local challenge. No network request or device needed.
        auth = signer.sign({"aud": "https://push.example.invalid", "sub": subject})
        stage = "signature"
        if not Vapid.verify(auth["Authorization"]):
            return None, stage
        return (signer, subject), "key pair and signature verified"
    except Exception:
        return None, stage


def web_push_config():
    return _validate(
        settings.WEB_PUSH_VAPID_PRIVATE_KEY.strip(),
        settings.WEB_PUSH_VAPID_PUBLIC_KEY.strip(),
        settings.WEB_PUSH_VAPID_SUBJECT.strip(),
    )


def log_web_push_readiness():
    config, result = web_push_config()
    logging.getLogger("gunicorn.error").log(
        logging.INFO if config else logging.WARNING, "Partner web push preflight: %s", result,
    )
