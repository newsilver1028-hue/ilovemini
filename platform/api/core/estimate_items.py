"""Shared validation for admin, mobile estimates and conversion into work lines."""
from django.core.exceptions import ValidationError

from .models import PartnerPart, PartnerWorkOrderLine


def estimate_items(items, partner_id, *, lock=False):
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise ValidationError("견적 항목을 1~50개 입력해 주세요.")
    part_ids = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValidationError("견적 항목 형식을 확인해 주세요.")
        if "part_id" in item and "part" in item and item["part_id"] != item["part"]:
            raise ValidationError("연결한 부품이 서로 다릅니다. 재고 부품을 다시 선택해 주세요.")
        pk = item.get("part_id", item.get("part"))
        if pk is not None:
            if type(pk) is not int or not 0 < pk < 2**63:
                raise ValidationError("재고 부품을 다시 선택해 주세요.")
            part_ids.add(pk)
    qs = PartnerPart.objects.filter(partner_id=partner_id, pk__in=part_ids, is_active=True).order_by("pk")
    parts = {part.pk: part for part in (qs.select_for_update() if lock else qs)}
    if part_ids != parts.keys():
        raise ValidationError("예약 업체의 사용 중인 재고 부품만 선택할 수 있습니다. 부품을 다시 확인해 주세요.")

    result = []
    for index, item in enumerate(items, 1):
        part = parts.get(item.get("part_id", item.get("part")))
        kind = item.get("kind", "part" if part else "other")
        if kind not in PartnerWorkOrderLine.Kind.values or (kind == "part") != bool(part):
            raise ValidationError(f"{index}번 항목의 유형과 연결한 부품을 확인해 주세요.")
        title = item.get("title", part.name if part else "")
        if not isinstance(title, str) or not title.strip() or len(title) > 160:
            raise ValidationError(f"{index}번 작업명은 1~160자로 입력해 주세요.")
        quantity = item.get("quantity", 1)
        if type(quantity) is not int or not 1 <= quantity <= 9_999_999:
            raise ValidationError(f"{index}번 수량은 1 이상 정수로 입력해 주세요.")
        amount = item.get("amount_krw")
        if "amount_krw" in item and (type(amount) is not int or not 0 <= amount <= 100_000_000):
            raise ValidationError(f"{index}번 항목 금액을 확인해 주세요.")
        price = item.get("unit_price_krw")
        if "unit_price_krw" not in item:
            if amount is not None:
                price = amount // quantity
            elif part:
                price = part.sale_price_krw
        if type(price) is not int or not 0 <= price * quantity <= 100_000_000:
            raise ValidationError(f"{index}번 단가와 수량을 확인해 주세요. 항목당 최대 1억 원입니다.")
        if amount is not None and amount != price * quantity:
            raise ValidationError(f"{index}번 금액이 수량과 단가를 곱한 값과 다릅니다.")
        row = {"title": title.strip(), "amount_krw": price * quantity}
        # Existing clients use simple title/amount rows. Never guess a stock
        # movement from a similar part name, or change an agreed unit price.
        if part or any(key in item for key in ("kind", "quantity", "unit_price_krw")):
            row.update(kind=kind, quantity=quantity, unit_price_krw=price)
        if part:
            row.update(part_id=part.pk, unit=part.unit)
        result.append(row)
    if sum(row["amount_krw"] for row in result) > 2_147_483_647:
        raise ValidationError("견적 합계가 저장 가능한 금액을 초과했습니다.")
    return result
