"""Exercise real Web Push signing and encryption without sending any network traffic."""
import base64
import json
import secrets
from unittest.mock import patch

import http_ece
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import TestCase, override_settings
from django.urls import reverse
from py_vapid import Vapid
from rest_framework.test import APIClient

from . import test_workshop_audit as fixture
from .models import PartnerBooking, PushDevice, WebPushSubscription
from .push import send_booking_notification
from .web_push_keys import web_push_config


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@override_settings(WEB_PUSH_VAPID_SUBJECT="mailto:qa@example.test")
class PartnerCancelPushTests(TestCase):
    def setUp(self):
        fixture.WorkshopAuditTests.setUp(self)
        self.booking = PartnerBooking.objects.create(
            partner=self.partner, customer=self.owner, vehicle=self.vehicle,
            scheduled_at=self.start, status="requested", service_type="테스트 취소",
        )
        self.app = APIClient()
        self.app.force_authenticate(self.owner)
        self.receiver = ec.generate_private_key(ec.SECP256R1())
        self.signing_key = ec.generate_private_key(ec.SECP256R1())
        self.public = b64url(self.signing_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        ))
        self.pem = self.signing_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ).decode()
        self.enterContext(self.settings(
            WEB_PUSH_VAPID_PUBLIC_KEY=self.public, WEB_PUSH_VAPID_PRIVATE_KEY=self.pem,
        ))
        self.auth = secrets.token_bytes(16)
        self.subscription = WebPushSubscription.objects.create(
            partner=self.partner, user=self.worker, endpoint="https://push.example.test/fixture",
            auth=b64url(self.auth),
            p256dh=b64url(self.receiver.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
            )),
        )
        self.enterContext(patch("core.push._ensure_firebase", return_value=False))
        self.post = self.enterContext(patch("requests.post"))
        self.post.return_value.status_code = 201

    def cancel(self, key):
        with self.settings(WEB_PUSH_VAPID_PRIVATE_KEY=key), self.captureOnCommitCallbacks(execute=True):
            response = self.app.post(
                f"/api/bookings/{self.booking.pk}/cancel/", {"cancellation_reason": "테스트"}, format="json",
            )
        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, "cancelled")

    def test_cancel_signs_and_encrypts_the_correct_web_notification(self):
        self.cancel(self.pem.replace("\n", "\\n"))
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[0], self.subscription.endpoint)
        params = self.post.call_args.kwargs
        self.assertTrue(Vapid.verify(params["headers"]["authorization"]))
        data = json.loads(http_ece.decrypt(params["data"], private_key=self.receiver, auth_secret=self.auth))
        self.assertEqual(data["title"], f"예약 취소 · {self.partner.name}")
        self.assertIn(self.booking.service_type, data["body"])
        self.assertEqual(data["tag"], f"partner-booking-{self.booking.pk}")
        self.assertEqual(data["url"], reverse("partner_admin:core_partnerbooking_change", args=[self.booking.pk]))

    def test_request_accepts_supported_render_encodings_and_the_default_subject(self):
        raw = self.signing_key.private_numbers().private_value.to_bytes(32, "big")
        der = self.signing_key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        )
        sec1 = self.signing_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption(),
        ).decode()
        keys = [self.pem, self.pem.replace("\n", ""), sec1, b64url(self.pem.encode()),
                b64url(raw), raw.hex(), base64.b64encode(der).decode(), b64url(der)]
        for index, key in enumerate(keys):
            with self.subTest(index=index), self.settings(
                WEB_PUSH_VAPID_PRIVATE_KEY=key, WEB_PUSH_VAPID_SUBJECT="https://ilovemini.onrender.com/privacy/",
            ):
                self.post.reset_mock()
                self.assertEqual(send_booking_notification(self.booking), 1)
                self.post.assert_called_once()
                params = self.post.call_args.kwargs
                self.assertTrue(Vapid.verify(params["headers"]["authorization"]))
                data = json.loads(http_ece.decrypt(params["data"], private_key=self.receiver, auth_secret=self.auth))
                self.assertEqual(data["title"], f"새 예약 요청 · {self.partner.name}")

    def test_subscription_check_is_read_only_and_rejects_unusable_keys(self):
        url = reverse("partner_web_push_subscribe")
        body = {"endpoint": self.subscription.endpoint, "check_only": True, "keys": {
            "p256dh": self.subscription.p256dh, "auth": self.subscription.auth,
        }}
        self.assertTrue(self.client.post(url, body, content_type="application/json").json()["registered"])
        body["endpoint"] += "/missing"
        self.assertFalse(self.client.post(url, body, content_type="application/json").json()["registered"])
        body.pop("check_only")
        with self.settings(WEB_PUSH_VAPID_PUBLIC_KEY=self.subscription.p256dh):
            self.assertEqual(web_push_config(), (None, "key pair mismatch"))
            self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 503)
            with self.assertLogs("core.push", level="ERROR"):
                self.assertEqual(send_booking_notification(self.booking), 0)
        self.assertEqual(WebPushSubscription.objects.count(), 1)
        self.post.assert_not_called()

    def test_inactive_account_gets_no_web_notification(self):
        self.worker.is_active = False
        self.worker.save(update_fields=["is_active"])
        self.assertEqual(send_booking_notification(self.booking), 0)
        self.post.assert_not_called()

    def test_failed_web_signing_does_not_block_mobile_delivery(self):
        PushDevice.objects.create(user=self.worker, installation_id="test-worker", platform="android")
        with patch("core.push._ensure_firebase", return_value=True), \
                patch("core.push.messaging.send_each_for_multicast") as send, \
                self.assertLogs("core.push", level="ERROR"):
            send.return_value.success_count = 1
            self.cancel(b64url(b"wrong format"))
        self.post.assert_not_called()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0].tokens, ["test-worker"])
        self.assertEqual(send.call_args.args[0].data["status"], "cancelled")

    def test_unreadable_signing_key_does_not_undo_cancellation_or_send_a_request(self):
        with self.assertLogs("core", level="WARNING") as logs:
            self.cancel(b64url(b"not a private key"))
        self.post.assert_not_called()
        self.assertTrue(any("Booking cancellation push was not delivered" in row for row in logs.output))
