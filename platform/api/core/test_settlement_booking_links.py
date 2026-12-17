from unittest.mock import patch

from django.shortcuts import get_object_or_404
from django.test import TestCase
from django.urls import reverse

from . import test_workshop_audit as fixture
from .models import OilOrder, OilPackage, PartnerBooking, PartnerPackageSettlement as Entry, PartnerStaff


def paid_booking(booking, state="open"):
    package = OilPackage.objects.create(partner=booking.partner, name="오일 교환", price=165000,
                                         labor=44000, filters=22000)
    order = OilOrder.objects.create(
        partner=booking.partner, package=package, booking=booking, name=package.name, status="paid",
        customer=booking.customer, vehicle=booking.vehicle, reference="um-test", price=package.price,
        labor=package.labor, filters=package.filters, scheduled_at=booking.scheduled_at,
        duration_minutes=booking.duration_minutes, expires=booking.scheduled_at,
    )
    return Entry.objects.create(partner=booking.partner, booking=booking, reference=order.reference,
                                labor=order.labor, filters=order.filters, state=state)


class SettlementBookingLinkTests(TestCase):
    setUp = fixture.WorkshopAuditTests.setUp
    booking = fixture.WorkshopAuditTests.booking

    def post_action(self, row, action):
        return self.client.post(reverse("partner_admin:package-settlements"), {
            "id": row.pk, "action": action, "verified": "on",
        })

    def test_settlement_cannot_bypass_received_work_order(self):
        from .models import PartnerWorkOrder
        booking = self.booking()
        PartnerWorkOrder.objects.create(booking=booking, partner=self.partner, status="in_progress")
        row = Entry.objects.create(partner=self.partner, booking=booking, reference="um-test", labor=44000)
        self.assertContains(self.post_action(row, "due"), "작업지시에서 완료", status_code=409)
        row.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual((row.state, booking.status), ("open", "confirmed"))

    def test_unlinked_um_order_cannot_be_advanced_or_voided(self):
        row = Entry.objects.create(partner=self.partner, reference="um-test", labor=44000)
        for state, action in (("open", "due"), ("open", "void"), ("due", "received")):
            with self.subTest(state=state, action=action):
                Entry.objects.filter(pk=row.pk).update(state=state)
                page = self.client.get(reverse("partner_admin:package-settlements"))
                self.assertContains(page, "예약 연결을 확인할 수 없습니다.")
                self.assertNotContains(page, 'name="action"')
                self.assertEqual(self.post_action(row, action).status_code, 409)
                row.refresh_from_db()
                self.assertEqual(row.state, state)
                self.assertIsNone(row.updated_by_id)

    def test_legacy_manual_rows_do_not_bypass_transfer_evidence(self):
        row = Entry.objects.create(partner=self.partner, reference="manual", labor=10000)
        other = Entry.objects.create(partner=self.partner, reference="manual-2", labor=10000)
        with patch("core.push.send_booking_status_notification") as send, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.post_action(row, "due").status_code, 302)
            self.assertEqual(self.post_action(row, "received").status_code, 409)
            self.assertEqual(self.post_action(other, "void").status_code, 302)
        send.assert_not_called()
        row.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((row.state, other.state), ("due", "void"))

    def test_wrong_shop_is_not_visible_even_when_both_shops_are_managed(self):
        booking = self.booking()
        PartnerBooking.objects.filter(pk=booking.pk).update(partner=self.other, service_type="다른 업체 항목")
        row = Entry.objects.create(partner=self.partner, reference="um-test", booking=booking, labor=44000)
        page = self.client.get(reverse("partner_admin:package-settlements"))
        self.assertNotContains(page, "다른 업체 항목")
        self.assertContains(page, "예약 연결을 확인할 수 없습니다.")
        self.assertEqual(self.client.get(reverse("partner_admin:package-upcoming")).json()["recent"], [])
        PartnerStaff.objects.create(user=self.worker, partner=self.other, can_manage_bookings=True, is_active=True)
        self.assertEqual(self.post_action(row, "due").status_code, 409)
        booking.refresh_from_db()
        self.assertEqual(booking.status, "confirmed")

    def test_changed_link_is_rechecked_after_lock(self):
        booking = self.booking()
        replacement = self.booking()
        row = Entry.objects.create(partner=self.partner, reference="um-test", booking=booking, labor=44000)

        def relink_on_lock(queryset, **kwargs):
            if queryset.model is Entry and queryset.query.select_for_update:
                Entry.objects.filter(pk=row.pk).update(booking=replacement)
            return get_object_or_404(queryset, **kwargs)

        with patch("core.package_settlements.get_object_or_404", side_effect=relink_on_lock):
            self.assertEqual(self.post_action(row, "due").status_code, 409)
        self.assertEqual(PartnerBooking.objects.filter(status="confirmed").count(), 2)
        row.refresh_from_db()
        self.assertEqual(row.state, "open")

    def test_exactly_one_notification_after_completion_commit(self):
        booking = self.booking()
        row = paid_booking(booking)
        with patch("core.push.send_booking_status_notification") as send:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post_action(row, "due").status_code, 302)
                send.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post_action(row, "due").status_code, 409)
                self.assertEqual(self.post_action(row, "received").status_code, 409)
            send.assert_called_once()
            notified = send.call_args.args[0]
            self.assertEqual((notified.pk, notified.status), (booking.pk, "completed"))
