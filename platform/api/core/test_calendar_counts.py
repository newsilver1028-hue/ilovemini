from datetime import date, datetime
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import AttendanceCheckin, LedgerEntry, PointTransaction, Vehicle


class CalendarCountsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("calendar-operator")
        self.client.force_login(self.user)

    def test_empty_month_keeps_operator_dates_available(self):
        page = self.client.get(reverse("admin:core_ledgerentry_changelist"), {
            "entry_date__year": 2026, "entry_date__month": 12,
        })
        self.assertNotContains(page, "partner-ledger-list")
        self.assertContains(page, "12월 달력에 표시할 기록이 없습니다.")
        self.assertContains(page, 'role="gridcell"', count=35)
        self.assertContains(page, "2026년 12월 31일 0건")

    def test_attendance_uses_plain_date(self):
        AttendanceCheckin.objects.create(user=self.user, checkin_date=date(2025, 11, 8))
        page = self.client.get(reverse("admin:core_attendancecheckin_changelist"), {
            "checkin_date__year": 2025, "checkin_date__month": 11,
        })
        self.assertContains(page, "2025년 11월 8일 1건")
        self.assertNotContains(page, "달력에 표시할 기록이 없습니다.")

    def test_day_selection_preserves_month_totals_scope_search_and_filters(self):
        vehicle = Vehicle.objects.create(model_name="MINI")

        def entry(day, description="필터", kind=LedgerEntry.Kind.SERVICE):
            return LedgerEntry.objects.create(
                vehicle=vehicle, entry_date=date(2025, 11, day), kind=kind, description=description,
            )

        selected = entry(8)
        entry(9)
        entry(9, description="교체")
        entry(9, kind=LedgerEntry.Kind.PART)
        excluded = entry(9)
        scoped = LedgerEntry.objects.exclude(pk=excluded.pk)
        with patch.object(admin.site._registry[LedgerEntry], "get_queryset", return_value=scoped):
            page = self.client.get(reverse("admin:core_ledgerentry_changelist"), {
                "entry_date__year": 2025, "entry_date__month": 11, "entry_date__day": 8,
                "kind__exact": LedgerEntry.Kind.SERVICE, "q": "필터",
            })
        self.assertContains(page, "2025년 11월 8일 1건")
        self.assertContains(page, "2025년 11월 9일 1건")
        self.assertEqual(list(page.context["cl"].result_list), [selected])
        self.assertEqual(page.context["cl"].filter_params["entry_date__day"], ["8"])
        self.assertEqual(page.wsgi_request.GET["entry_date__day"], "8")

    @timezone.override("Asia/Seoul")
    def test_datetime_counts_use_local_midnight_across_days(self):
        for day in (8, 9):
            row = PointTransaction.objects.create(
                user=self.user, transaction_type=PointTransaction.Type.SERVICE_EARN, points_delta=day,
            )
            PointTransaction.objects.filter(pk=row.pk).update(
                created_at=timezone.make_aware(datetime(2025, 11, day, 0, 1)),
            )
        page = self.client.get(reverse("admin:core_pointtransaction_changelist"), {
            "created_at__year": 2025, "created_at__month": 11, "created_at__day": 8,
        })
        self.assertContains(page, "2025년 11월 8일 1건, 8P 적립")
        self.assertContains(page, "2025년 11월 9일 1건, 9P 적립")
        self.assertEqual(page.context["cl"].result_count, 1)
