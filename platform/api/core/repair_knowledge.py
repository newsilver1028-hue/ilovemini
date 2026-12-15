"""Build a private review queue, never a transcript archive.

Approval binds one verified source to one manually written pair of summaries
and specific use permissions. Ordinary chats, private notes and feedback are
not sources. Raw workshop fields stay on the original work order.
"""
import json
import re
from hmac import compare_digest

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils.crypto import salted_hmac

from .assistant_guides import vehicle_info
from .mini_doctor import PRIVATE, terms
from .models import DoctorReview, PartnerWorkOrder, RepairCase, RepairCaseTerm
from .vehicle_brands import (
    catalog_model, effective_manufacturer, manufacturer_from_model, vehicle_catalog,
)


def _vehicle_rows(order):
    for car in (order.vehicle, order.partner_vehicle):
        if car:
            yield (effective_manufacturer(car.manufacturer, car.model_name),
                   car.model_name, getattr(car, "generation", ""), car.model_year)
    yield (manufacturer_from_model(order.vehicle_model), order.vehicle_model, "", None)


def _labels(order):
    rows = list(_vehicle_rows(order))
    brands = {b for b, *_ in rows if b}
    brand = next(iter(brands)) if len(brands) == 1 else ""
    names = {catalog_model(brand, n) for _, n, _, _ in rows} - {""}
    years = {y for _, _, _, y in rows if y and 1900 <= y <= 2100}
    codes = vehicle_info(" ".join(n + " " + g for _, n, g, _ in rows))[0] if brand == "MINI" else set()
    labels = dict(manufacturer=brand, model_name=next(iter(names)) if len(names) == 1 else "",
                  vehicle_code=next(iter(codes)).upper() if len(codes) == 1 else "",
                  model_year=next(iter(years)) if len(years) == 1 else None)
    return labels, any(len(group) > 1 for group in (brands, names, codes, years))


def _digest(parts):
    return salted_hmac("mini.repair.review.v1", json.dumps(parts, ensure_ascii=False, default=str),
                       algorithm="sha256").hexdigest()


def source_stamp(case):
    """Opaque revision for the review form. Do not put source text into signed cookies/fields."""
    if case.work_order_id:
        order = case.work_order
        return _digest(["order", order.pk, order.partner_id, order.booking_id,
                        order.booking.customer_id if order.booking_id else None,
                        order.vehicle_id, order.partner_vehicle_id, list(_vehicle_rows(order)),
                        order.status, order.completed_at.timestamp() if order.completed_at else None, order.customer_concern,
                        order.inspection_notes, order.work_notes])
    report = case.report
    return _digest(["report", report.pk, report.member_id, report.question, report.helpful, report.done])


def _approval_stamp(case):
    return _digest([source_stamp(case), case.manufacturer, case.model_name, case.vehicle_code,
                    case.model_year, case.question, case.outcome, case.reviewed_by_id,
                    case.rights_ref, case.resolved, case.allow_ai, case.allow_training])


def eligible_source(source):
    if isinstance(source, DoctorReview):
        return not source.helpful and bool(source.question.strip())
    return (source.status == PartnerWorkOrder.Status.COMPLETED and source.completed_at is not None
            and bool(source.customer_concern.strip()) and bool(source.work_notes.strip())
            and (not source.booking_id or (source.booking.customer_id is not None
                                           and source.booking.partner_id == source.partner_id))
            and (not source.partner_vehicle_id or source.partner_vehicle.partner_id == source.partner_id))


def validate_case(case):
    from .doctor_cases import _summary

    if bool(case.work_order_id) == bool(case.report_id):
        raise ValidationError("원본 한 건을 연결해 주세요.")
    if case.status == RepairCase.Status.WITHDRAWN:
        return
    prefix = "partner" if case.work_order_id else "direct"
    if case.rights_ref or case.status == RepairCase.Status.APPROVED:
        if not re.fullmatch(prefix + r":[A-Za-z0-9_-]{1,48}", case.rights_ref) or PRIVATE.search(case.rights_ref):
            raise ValidationError(f"증빙 번호를 {prefix}:ticket-001 형식으로 입력해 주세요.")
    if case.question or case.outcome:
        try:
            for value, limit in ((case.question, 120), (case.outcome, 180)):
                if value:
                    _summary(value, limit)
                    if re.search(r"연락처|전화번호|차대번호|고객명|주소는|이름은|카톡|카카오톡", value):
                        raise ValueError
        except ValueError:
            raise ValidationError("요약에서 개인정보, 링크, 위험 증상 또는 특수 문자를 제거해 주세요.")
        if case.work_order_id:
            order = case.work_order
            originals = (order.customer_concern, order.inspection_notes, order.work_notes)
            for value in (order.customer_name, order.plate_number, order.technician_name, order.contact_phone):
                if len(value.strip()) > 1 and value.strip() in case.question + " " + case.outcome:
                    raise ValidationError("고객, 정비사 또는 차량을 식별할 수 있는 내용을 제외해 주세요.")
        else:
            originals = (case.report.question,)
        # Catch accidental paste of a source paragraph. Common short phrases
        # may repeat naturally. Human review is still required before approval.
        original_text = [re.sub(r"\W+", "", text).casefold() for text in originals]
        for value in (case.question, case.outcome):
            summary = re.sub(r"\W+", "", value).casefold()
            if summary and any(summary == raw or (len(raw) >= 12 and raw in summary)
                               or (len(summary) >= 20 and summary in raw) for raw in original_text):
                raise ValidationError("원문을 복사하지 말고 개인정보를 뺀 별도 요약을 작성해 주세요.")
    if case.status == RepairCase.Status.PENDING:
        return
    if case.status != RepairCase.Status.APPROVED:
        raise ValidationError("검토 상태를 확인해 주세요.")
    if not (case.resolved and case.question.strip() and case.outcome.strip()):
        raise ValidationError("증상과 실제 조치 결과를 요약하고 해결 여부를 확인해 주세요.")
    if not (case.allow_ai or case.allow_training):
        raise ValidationError("허락받은 이용 범위를 선택해 주세요.")
    brand = case.manufacturer
    if brand not in vehicle_catalog:
        raise ValidationError("목록에 있는 제조사를 선택해 주세요.")
    if brand == "MINI":
        if not re.fullmatch(r"[FRJU][0-9]{2}", case.vehicle_code):
            raise ValidationError("확인된 MINI 차대 코드를 입력해 주세요.")
        if case.model_name and case.model_name not in (*vehicle_catalog["MINI"], "쿠퍼", "3도어", "5도어"):
            raise ValidationError("MINI 차종을 확인해 주세요.")
    elif case.vehicle_code or case.model_name not in vehicle_catalog[brand]:
        raise ValidationError("해당 제조사의 등록 차종만 지정하고 MINI 차대 코드는 비워 주세요.")
    for text in (case.question, case.outcome):
        explicit = manufacturer_from_model(text)
        codes, _, years = vehicle_info(text)
        if ((explicit and explicit != brand) or (codes and codes != {case.vehicle_code.lower()})
                or (years and case.model_year and years != {case.model_year})):
            raise ValidationError("요약의 차량 정보가 등록 정보와 일치하지 않습니다.")
    if case.work_order_id:
        order = case.work_order
        if not eligible_source(order):
            raise ValidationError("증상과 작업 내용이 있는 정비 완료 기록이 필요합니다.")
        labels, conflict = _labels(order)
        if conflict or any(v and getattr(case, k) != v for k, v in labels.items()):
            raise ValidationError("정비 기록의 차량 정보와 일치하는지 확인해 주세요.")
    elif not eligible_source(case.report) or not case.report.done:
        raise ValidationError("회원이 공유한 질문을 먼저 검토 완료하고 실제 해결 결과를 별도로 확인해 주세요.")


def prepare_save(case):
    if case.status == RepairCase.Status.WITHDRAWN:
        case.question = case.outcome = case.rights_ref = ""
    if case.status != RepairCase.Status.APPROVED:
        case.allow_ai = case.allow_training = case.resolved = False
        case.source_stamp = ""
        case.reviewed_by = case.reviewed_at = None
    else:
        if not (case.reviewed_by_id and case.reviewed_by.is_superuser and case.reviewed_at):
            raise ValidationError("운영자 검토가 필요합니다.")
        # Re-read the source inside the save transaction. An ordinary review
        # cannot race a correction or a withdrawal in the underlying workshop.
        if case.work_order_id:
            case.work_order = PartnerWorkOrder.objects.select_for_update().get(pk=case.work_order_id)
        elif case.report_id:
            case.report = DoctorReview.objects.select_for_update().get(pk=case.report_id)
    validate_case(case)
    if case.status == RepairCase.Status.APPROVED:
        case.source_stamp = _approval_stamp(case)


def rebuild_terms(case):
    case.terms.all().delete()
    if case.status == RepairCase.Status.APPROVED and case.allow_ai:
        RepairCaseTerm.objects.bulk_create([
            RepairCaseTerm(case=case, term=word) for word in terms(case.question)
        ])


_PURPOSES = {"ai": "allow_ai", "training": "allow_training"}


def usable_cases(purpose):
    return RepairCase.objects.filter(
        status=RepairCase.Status.APPROVED, resolved=True, reviewed_by__isnull=False,
        reviewed_at__isnull=False, **{_PURPOSES[purpose]: True},
    ).exclude(source_stamp="").select_related(
        "work_order__vehicle", "work_order__partner_vehicle", "work_order__booking", "report",
    ).only(
        "status", "resolved", "reviewed_by_id", "reviewed_at", "source_stamp", "rights_ref",
        "allow_ai", "allow_training", "manufacturer", "model_name", "model_year", "vehicle_code",
        "question", "outcome", "report__member_id", "report__question", "report__helpful", "report__done",
        "work_order__status", "work_order__completed_at", "work_order__partner_id",
        "work_order__customer_name", "work_order__contact_phone", "work_order__plate_number",
        "work_order__technician_name", "work_order__customer_concern", "work_order__inspection_notes",
        "work_order__work_notes", "work_order__vehicle_model", "work_order__booking__customer_id",
        "work_order__booking__partner_id", "work_order__vehicle__manufacturer", "work_order__vehicle__model_name",
        "work_order__vehicle__model_year", "work_order__vehicle__generation", "work_order__partner_vehicle__partner_id",
        "work_order__partner_vehicle__manufacturer", "work_order__partner_vehicle__model_name",
        "work_order__partner_vehicle__model_year",
    )


def is_usable(case, purpose):
    # Also covers bulk updates that bypass model signals and term maintenance.
    if not (case.status == RepairCase.Status.APPROVED and case.reviewed_by_id
            and case.reviewed_at and getattr(case, _PURPOSES[purpose])):
        return False
    try:
        validate_case(case)
        return compare_digest(case.source_stamp, _approval_stamp(case))
    except (ValidationError, ValueError, TypeError):
        return False


@transaction.atomic
def sync_source(source, *, missing_only=False):
    """One pending row per eligible source, with no copy of the source text."""
    is_order = isinstance(source, PartnerWorkOrder)
    key = "work_order" if is_order else "report"
    # Serialize concurrent saves and use persisted fields even after update_fields.
    source = type(source).objects.select_for_update().filter(pk=source.pk).first()
    if source is None:
        return
    rows = RepairCase.objects.select_for_update().filter(**{key: source})
    if not eligible_source(source):
        if not missing_only:
            rows.delete()
        return False
    labels = _labels(source)[0] if is_order else {}
    case, created = rows.get_or_create(**{key: source}, defaults=labels)
    if created or missing_only or case.status != RepairCase.Status.APPROVED:
        return created
    setattr(case, key, source)
    if not compare_digest(case.source_stamp, _approval_stamp(case)):
        case.status = RepairCase.Status.PENDING
        case.question = case.outcome = case.rights_ref = ""
        for name, value in labels.items():
            setattr(case, name, value)
        case.save()


@receiver(post_save, sender=PartnerWorkOrder)
@receiver(post_save, sender=DoctorReview)
def source_changed(sender, instance, raw, **kwargs):
    if raw:
        return
    if kwargs.get("created") and not eligible_source(instance):
        return
    sync_source(instance)
