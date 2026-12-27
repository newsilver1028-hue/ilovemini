"""UM-owned prepaid orders. No booking or payout amount originates in a browser callback."""
import logging
import os
import uuid
from datetime import timedelta

import portone_server_sdk as sdk
import requests
from django.core import signing
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import UserRateThrottle
from rest_framework.response import Response

from .booking_schedule import is_slot_available, service_duration
from .models import (OilOrder, OilPackage, OilSettlementCheck as Check, Partner,
                     PartnerBooking, PartnerPackageSettlement as Entry)
from .serializers import PartnerBookingSerializer

log = logging.getLogger(__name__)


def configured():
    return all(os.getenv("PORTONE_" + key) for key in ("STORE_ID", "CHANNEL_KEY", "API_SECRET", "WEBHOOK_SECRET"))


def enabled():
    return configured() and os.getenv("UM_OIL_CHECKOUT") == "live"


class CheckoutThrottle(UserRateThrottle):
    rate = "15/min"
    scope = "oil_checkout"


@api_view(["GET","POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([CheckoutThrottle])
def checkout(request, partner_id):
    if not enabled():
        return Response({"packages": []}) if request.method == "GET" else Response({"detail":"현재 선결제를 이용할 수 없습니다."},status=503)
    rates = OilPackage.objects.filter(active=True,partner_id=partner_id,partner__is_active=True,partner__booking_enabled=True)
    if request.method == "GET":
        return Response({"packages": list(rates.values("id","name","price","terms"))})
    data = request.data
    if not isinstance(data,dict) or type(data.get("package")) is not int:
        return Response({"detail":"상품을 선택하세요."},status=400)
    with transaction.atomic():
        shop = get_object_or_404(Partner.objects.select_for_update(),pk=partner_id,is_active=True)
        if not shop.accepts_app_bookings:
            return Response({"booking_enabled": False, "detail": "현재 앱 예약을 받지 않는 업체입니다."}, status=409)
        rate = get_object_or_404(rates.select_for_update(),pk=data["package"])
        if rate.price != data.get("expected_price"):
            return Response({"detail":"판매가가 변경되었습니다. 다시 확인해 주세요."},status=409)
        payload = {k:data[k] for k in ("vehicle","scheduled_at","customer_note","contact_phone") if k in data}
        payload.update(partner=shop.pk,service_type=rate.name)
        from django.contrib.auth import get_user_model
        get_user_model().objects.select_for_update().get(pk=request.user.pk)
        existing = OilOrder.objects.filter(customer=request.user,status="waiting",expires__gt=timezone.now()).first()
        if existing:
            from django.utils.dateparse import parse_datetime
            try:
                same_time = parse_datetime(str(payload.get("scheduled_at"))) == existing.scheduled_at
            except ValueError:
                same_time = False
            if not (existing.package_id == rate.pk and existing.vehicle_id == payload.get("vehicle") and same_time
                    and existing.price == rate.price and existing.partner_id == shop.pk):
                return Response({"detail":"진행 중인 결제가 있습니다. 10분 이내에 만료됩니다."},status=409)
            available, reason = is_slot_available(shop, existing.scheduled_at, existing.duration_minutes,
                                                  exclude_order=existing.pk)
            if not available:
                return Response({"detail": reason}, status=409)
            order = existing
        else:
            serializer = PartnerBookingSerializer(data=payload,context={"request":request})
            serializer.is_valid(raise_exception=True)
            values = serializer.validated_data
            now = timezone.now()
            if values["scheduled_at"] <= now + timedelta(minutes=10):
                return Response({"detail":"10분 이후 시간을 선택하세요."},status=400)
            order = OilOrder.objects.create(reference="um-"+uuid.uuid4().hex,package=rate,
                customer=request.user,partner=shop,vehicle=values["vehicle"],scheduled_at=values["scheduled_at"],
                duration_minutes=service_duration(shop,rate.name),phone=values.get("contact_phone",""),
                note=values.get("customer_note",""),name=rate.name,terms=rate.terms,
                price=rate.price,labor=rate.labor,filters=rate.filters,expires=now+timedelta(minutes=10))
    token = signing.dumps(order.reference,salt="um-oil")
    return Response({"url":request.build_absolute_uri(reverse("oil-pay",args=[token]))},status=201)


def notify(booking):
    from .push import send_booking_notification
    send_booking_notification(booking)


def verified_cancellation(order, payment):
    """Return a confirmed cumulative cancellation only for this exact live payment."""
    amount = payment.get("amount") or {}
    channel = payment.get("channel") or {}
    if (payment.get("id") != order.reference or payment.get("storeId") != os.environ["PORTONE_STORE_ID"]
            or channel.get("type") != "LIVE" or channel.get("key") != os.environ["PORTONE_CHANNEL_KEY"]
            or payment.get("currency") != "KRW" or type(amount.get("total")) is not int
            or amount["total"] != order.price):
        return None
    cancelled = amount.get("cancelled")
    if type(cancelled) is not int:
        return None
    status = payment.get("status")
    if (status == "PAID" and cancelled == 0
            or status == "PARTIAL_CANCELLED" and 0 < cancelled < order.price
            or status == "CANCELLED" and cancelled == order.price):
        return cancelled
    return None


def matches_order(order, booking, entry):
    return bool(booking and entry and order.booking_id == booking.pk == entry.booking_id
                and order.partner_id == booking.partner_id == entry.partner_id
                and order.reference == entry.reference and order.labor == entry.labor
                and order.filters == entry.filters)


@transaction.atomic
def reconcile(ref, payment):
    order = OilOrder.objects.select_for_update().get(reference=ref)
    if order.status == "cancelled":
        return order.status
    if (payment.get("id") != ref or payment.get("storeId") != os.environ["PORTONE_STORE_ID"]):
        raise ValueError("payment identity mismatch")
    status = payment["status"]
    # A late full cancellation supersedes a partial refund. Stale paid
    # events cannot reopen an order already under review.
    if order.status == "review" and status not in ("CANCELLED", "PARTIAL_CANCELLED", "CANCEL_PENDING"):
        return order.status
    if status == "FAILED":
        if order.status == "waiting":
            order.status = "failed"
            order.save(update_fields=["status"])
        return order.current_status
    if status not in ("PAID","CANCELLED","PARTIAL_CANCELLED","CANCEL_PENDING"):
        return order.current_status
    shop = Partner.objects.select_for_update().get(pk=order.partner_id)
    amount = payment.get("amount") or {}
    channel = payment.get("channel") or {}
    cancelled = verified_cancellation(order, payment)
    if status == "PARTIAL_CANCELLED" and cancelled is not None and order.status == "paid":
        # A repeated webhook must not put a verified, unchanged refund on hold again.
        decision = order.settlement_checks.filter(action=Check.Action.KEEP).order_by("-pk").first()
        if (decision and decision.cancelled_krw == cancelled
                and matches_order(order, order.booking, decision.settlement)):
            return order.status
    if (channel.get("key") != os.environ["PORTONE_CHANNEL_KEY"] or channel.get("type") != "LIVE"
        or payment.get("currency") != "KRW" or amount.get("total") != order.price):
        order.status = "review"
    elif status != "PAID" or amount.get("cancelled"):
        order.status = "cancelled" if status == "CANCELLED" else "review"
    elif order.status == "paid":
        return order.status
    else:
        valid = (shop.is_active and order.customer_id and order.vehicle_id and order.vehicle.owner_id == order.customer_id
                 and order.scheduled_at > timezone.now() and is_slot_available(shop,order.scheduled_at,
                     order.duration_minutes,exclude_order=order.pk)[0])
        if not valid:
            order.status = "review"
        else:
            booking = PartnerBooking.objects.create(customer=order.customer,partner=shop,vehicle=order.vehicle,
                scheduled_at=order.scheduled_at,duration_minutes=order.duration_minutes,service_type=order.name,
                contact_phone=order.phone,customer_note=order.note,status=PartnerBooking.Status.CONFIRMED)
            Entry.objects.create(partner=shop,reference=order.reference,booking=booking,labor=order.labor,filters=order.filters)
            order.booking = booking
            order.status = "paid"
            transaction.on_commit(lambda: notify(booking),robust=True)
    if order.booking_id and order.status != "paid":
        booking = PartnerBooking.objects.select_for_update().get(pk=order.booking_id)
        entry = Entry.objects.select_for_update().filter(booking=booking).first()
        if not matches_order(order, booking, entry):
            # Do not modify another order's booking or settlement after a broken link.
            order.status = "review"
            order.save(update_fields=["status"])
            return order.status
        if order.status == "cancelled" and booking.status == "confirmed" and entry.state in ("open","review") and not entry.completed_at and not entry.received_at:
            booking.status = "cancelled"
            booking.cancellation_reason = "포트원 결제 취소"
            booking.save(update_fields=["status","cancellation_reason","updated_at"])
            entry.state = "void"
            from .push import send_booking_cancel_notification
            transaction.on_commit(lambda: send_booking_cancel_notification(booking), robust=True)
        else:
            order.status = "review"
            entry.state = "review"
            last = order.settlement_checks.order_by("-pk").first()
            if not (last and last.action == Check.Action.HOLD and last.payment_status == status
                    and last.cancelled_krw == cancelled):
                Check.objects.create(order=order, settlement=entry, action=Check.Action.HOLD,
                                     payment_status=status, cancelled_krw=cancelled, settlement_krw=entry.total)
        entry.save(update_fields=["state"])
    order.save(update_fields=["booking","status"])
    return order.status


def fetch_payment(ref):
    response = requests.get("https://api.portone.io/payments/"+ref,
        params={"storeId":os.environ["PORTONE_STORE_ID"]},
        headers={"Authorization":"PortOne "+os.environ["PORTONE_API_SECRET"]},timeout=6)
    response.raise_for_status()
    return response.json()


def sync(ref):
    return reconcile(ref,fetch_payment(ref))


@csrf_exempt
@require_POST
def webhook(request):
    if not configured():
        return HttpResponse(status=503)
    try:
        event = sdk.webhook.verify(os.environ["PORTONE_WEBHOOK_SECRET"],request.body.decode(),request.headers)
    except Exception:
        return HttpResponse(status=400)
    ref = getattr(getattr(event,"data",None),"payment_id",None)
    if ref and OilOrder.objects.filter(reference=ref).exists():
        try:
            sync(ref)
        except Exception:
            log.warning("Oil payment reconciliation requires a retry")
            return HttpResponse(status=503)
    return HttpResponse(status=200)


@never_cache
def pay(request, token):
    try:
        ref = signing.loads(token,salt="um-oil",max_age=3600)
    except signing.BadSignature:
        return HttpResponse("결제 링크가 만료되었습니다. 앱에서 예약을 확인하세요.",status=410)
    order = get_object_or_404(OilOrder,reference=ref)
    if request.method == "POST":
        try:
            return JsonResponse({"state":sync(ref)})
        except Exception:
            return JsonResponse({"state":"retry"},status=503)
    options = None
    if enabled() and order.status == "waiting" and timezone.now()<order.expires:
        # A pending checkout may predate a change to the workshop schedule.
        # Always allow provider returns and payment status checks.
        if "return" not in request.GET:
            if not order.partner.accepts_app_bookings:
                return HttpResponse("현재 앱 예약을 받지 않는 업체입니다.", status=409, content_type="text/plain; charset=utf-8")
            available, reason = is_slot_available(order.partner, order.scheduled_at, order.duration_minutes,
                                                  exclude_order=order.pk)
            if not available:
                return HttpResponse(reason, status=409, content_type="text/plain; charset=utf-8")
        options = dict(storeId=os.environ["PORTONE_STORE_ID"],channelKey=os.environ["PORTONE_CHANNEL_KEY"],
            paymentId=ref,orderName=order.name,totalAmount=order.price,currency="CURRENCY_KRW",
            payMethod="CARD",redirectUrl=request.build_absolute_uri(request.path)+"?return=1")
    context = {"order":order,"options":options,"returned":"return" in request.GET}
    if order.status == "paid":
        cancelled = order.settlement_checks.filter(action=Check.Action.KEEP).order_by(
            "-pk").values_list("cancelled_krw", flat=True).first()
        if cancelled:
            context.update(cancelled=cancelled, net=order.price - cancelled)
    response = render(request,"core/oil_pay.html",context)
    response["Referrer-Policy"]="no-referrer"
    return response
