from django.test import TestCase
from django.urls import reverse
from . import test_workshop_audit as fixture
from .models import PartnerPackageSettlement as Entry, PartnerPayment, PartnerDailyClose, PartnerStaff


class PackageTests(TestCase):
    setUp = fixture.WorkshopAuditTests.setUp

    def test_flow(self):
        url = reverse("partner_admin:package-settlements")
        self.assertContains(self.client.get(reverse("partner_admin:index")), url)
        data = dict(action="add", partner=self.partner.pk, reference="TEST-1", labor=44000, filters=22000, confirmed="on")
        for invalid in [dict(partner=self.other.pk), dict(confirmed=""), dict(filters=-1)]:
            self.assertEqual(self.client.post(url, data | invalid).status_code, 200)
        self.assertFalse(Entry.objects.exists())
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertContains(self.client.post(url, data), "이미 등록")
        row = Entry.objects.get()
        def move(action, code, **kwargs):
            self.assertEqual(self.client.post(url, {"id":row.pk, "action":action, **kwargs}).status_code, code)
        move("received",409, verified="on")
        move("due",302)
        move("due",409)
        self.assertEqual(self.client.get(url).context["due"],66000)
        move("received",400)
        move("received",302,verified="on")
        self.assertEqual(self.client.get(url).context["due"],0)
        self.assertFalse(PartnerPayment.objects.exists())
        self.assertFalse(PartnerDailyClose.objects.exists())
        row = Entry.objects.create(partner=self.other,reference="HIDDEN",labor=1,updated_by=self.worker)
        self.assertNotContains(self.client.get(url),"HIDDEN")
        move("due",404)
        PartnerStaff.objects.filter(user=self.worker).update(can_manage_bookings=False)
        self.assertIn(self.client.get(url).status_code,[403,302])
