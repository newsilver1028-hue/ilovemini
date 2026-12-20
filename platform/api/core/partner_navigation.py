"""Group the links already authorised by the partner AdminSite for this request."""

from django.urls import reverse


# The first entry is the direct link. Each custom view is gated by the
# corresponding model's visibility, in addition to its own server-side checks.
MENU = (
    ("정비 업무", "예약 관리", "예약", "calendar", (
        "PartnerBooking", ("intake", "예약 접수함"), "PartnerWeeklySchedule",
        "PartnerScheduleException", "PartnerScheduleBlock", "PartnerServiceDuration",
        ("partner-booking-export", "예약 엑셀 다운로드"),
    )),
    ("정비 업무", "작업 현황", "작업 현황", "tool", (
        "PartnerWorkOrder", ("workshop-board", "작업 현황판"), "PartnerWorkResource",
        "PartnerServicePreset",
    )),
    ("정비 업무", "견적 관리", "견적", "doc", ("ServiceEstimate", "PartnerQuoteShare")),
    ("정비 업무", "차량·고객", "", "car", ("PartnerVehicle", "PartnerCustomer")),
    ("정비 업무", "정비기록", "정비기록", "book", (
        "LedgerEntry", ("workorder-verifications", "정비기록 인증 대기"),
        "MaintenanceRecommendation", ("partner-maintenance-export", "정비기록 엑셀 다운로드"),
    )),
    ("매장 관리", "부품·재고", "", "box", (
        "PartnerPart", "PartnerSupplier", "PartnerPurchaseLine", "PartnerStockMovement",
        ("workshop-storage", "창고 이동 · 실사"), ("part-history", "부품별 정비 이력"),
    )),
    ("매장 관리", "수납·정산", "", "wallet", (
        ("workshop-receivables", "미수 · 수납"), "PartnerPayment", "PartnerTaxInvoice",
        ("package-settlements", "선결제 정산"), "PartnerPosIntegration",
    )),
    ("매장 관리", "매출·마감", "", "bars", (
        ("partner-operations-report", "월간 리포트"), "PartnerFinancialEntry", "PartnerDailyClose",
        ("partner-workshop-export", "운영자료 내보내기"),
    )),
    ("설정", "매장 설정", "", "gear", (
        ("setup", "매장 시작 설정 · 자료 이관"),
        ("partner-kakao-channel-settings", "카카오톡 채널 설정"),
    )),
)


def partner_menu(request, available_apps):
    models = {
        row["object_name"]: row
        for app in available_apps for row in app["models"] if row.get("admin_url")
    }
    current = request.resolver_match.url_name if request.resolver_match else ""
    can_work = "PartnerWorkOrder" in models
    can_view_records = "LedgerEntry" in models
    groups = []
    for section, title, mobile, icon, entries in MENU:
        links = []
        for item in entries:
            if isinstance(item, str):
                model = models.get(item)
                if not model:
                    continue
                prefix = model["admin_url"]
                links.append({
                    "title": model["name"], "url": prefix, "add": model.get("add_url"),
                    "active": current != "workorder-verifications" and request.path.startswith(prefix),
                })
            else:
                if not (can_view_records if "LedgerEntry" in entries else can_work):
                    continue
                name, label = item
                links.append({"title": label, "url": reverse("partner_admin:" + name), "active": current == name})
        if links:
            groups.append({
                "section": section, "title": title, "mobile": mobile, "icon": icon,
                "url": links[0]["url"], "links": links, "active": any(row["active"] for row in links),
            })

    # New registrations stay reachable without widening any permission.
    assigned = {item for *_, entries in MENU for item in entries if isinstance(item, str)}
    extra = [{"title": m["name"], "url": m["admin_url"], "add": m.get("add_url"),
              "active": request.path.startswith(m["admin_url"])}
             for name, m in models.items() if name not in assigned]
    if extra:
        groups.append({"section": "기타", "title": "기타 업무", "icon": "menu", "url": extra[0]["url"],
                       "links": extra, "active": any(row["active"] for row in extra)})
    mobile = [group for group in groups if group.get("mobile")][:3]
    return {
        "home": current in ("index", "app_list"), "groups": groups, "mobile": mobile,
        "current": next((row for group in groups for row in group["links"] if row["active"]), None),
        "orders": models.get("PartnerWorkOrder"), "estimates": models.get("ServiceEstimate"),
        "records": models.get("LedgerEntry"), "bookings": models.get("PartnerBooking"),
    }
