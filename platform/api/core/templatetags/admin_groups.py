from django import template
from django.urls import reverse

register = template.Library()

@register.filter
def admin_groups(app_list):
    # Use Django's permission-filtered list; never expose inaccessible models.
    models = {model['object_name']: model for app in app_list for model in app['models']}
    definitions = [
        ('협력업체', '업체 정보, 예약, 서비스 분야, 사진, 담당자 권한, 리뷰와 혜택', ['Partner', 'PartnerBooking', 'PartnerServiceCategoryOption', 'PartnerImage', 'PartnerStaff', 'PartnerAccessRequest', 'PartnerReview', 'Offer']),
        ('선결제·정산', '업체별 상품 가격과 공임, 포트원 주문 및 환불 확인', ['OilPackage','OilOrder']),
        ('미니박사', '정비 사례 검수, 미해결 질문과 사용량 확인', ['RepairCase', 'DoctorReview', 'CafeQuestion', 'AssistantMonth']),
        ('앱 콘텐츠·공지', '추천 상품, 공동구매, 공지와 시즌 배너', ['AppContent', 'Notice', 'SeasonBanner']),
        ('회원·권한', '가입 회원, 등급, 심사 계정과 회원 앱 설정', ['User', 'AppReviewAccount', 'MemberPreference', 'Group']),
        ('포인트·출석', '출석, 포인트 적립과 사용 요청', ['AttendanceCheckin', 'PointTransaction', 'PointRedemptionRequest']),
        ('차량·정비', '회원 차량, 차계부와 정비 기록', ['Vehicle', 'LedgerEntry', 'RecordCorrectionRequest', 'Reminder', 'VehicleOwnership', 'VehiclePlateHistory', 'VehicleTransferCode']),
        ('연결 서비스 · 수업쉼표', '정비 업무와 구분되는 교육기관·수업·기기 관리', ['Organization', 'OrganizationAdministrator', 'Classroom', 'Student', 'TeacherAssignment', 'GuardianLink', 'Device', 'PairingCode', 'ClassSession', 'RemoteCommand']),
        ('앱 운영', '앱 업데이트 안내와 푸시 알림 기기', ['AppRelease', 'PushDevice', 'AppRuntimeSettings']),
    ]
    groups = []
    used = set()
    for title, description, names in definitions:
        rows = [models[name] for name in names if name in models]
        used.update(names)
        if rows:
            groups.append({'title': title, 'description': description, 'models': rows})
    other = [model for name, model in models.items() if name not in used]
    if other:
        groups.append({'title': '기타 관리', 'description': '추가 운영 메뉴', 'models': other})
    return groups


_SECTIONS = {
    "협력업체": ("운영 관리", "tool"),
    "선결제·정산": ("운영 관리", "wallet"),
    "미니박사": ("운영 관리", "help"),
    "앱 콘텐츠·공지": ("운영 관리", "doc"),
    "회원·권한": ("회원 관리", "user"),
    "포인트·출석": ("회원 관리", "bars"),
    "차량·정비": ("회원 관리", "car"),
    "연결 서비스 · 수업쉼표": ("서비스 관리", "book"),
    "앱 운영": ("서비스 관리", "gear"),
}


@register.simple_tag(takes_context=True)
def operations_menu(context):
    """Build navigation once per request using only Django's authorized links."""
    request = context.get("request")
    if (not request or getattr(request.resolver_match, "namespace", None) != "admin"
            or context.get("is_popup") or context.get("is_partner_admin")
            or request.resolver_match.url_name in ("login", "logout")
            or not (request.user.is_active and request.user.is_staff)):
        return None
    if hasattr(request, "_operations_menu"):
        return request._operations_menu
    menu = {"home": request.path == reverse("admin:index"), "groups": [], "mobile": []}
    links = {}
    for group in admin_groups(context.get("available_apps") or []):
        options = []
        for model in group["models"]:
            name = model["object_name"]
            url = model.get("admin_url") or model.get("add_url")
            if not url:
                continue
            title = "업체 리뷰" if name == "PartnerReview" else str(model["name"])
            link = {
                "title": title, "url": url, "active": request.path.startswith(url),
                "add": model.get("add_url") if model.get("admin_url") else None,
            }
            if not model.get("admin_url"):
                link["title"] += " 추가"
            else:
                links[name] = link
            if link["active"]:
                menu["current"] = link
            options.append(link)
        if options:
            section, icon = _SECTIONS.get(group["title"], ("서비스 관리", "box"))
            menu["groups"].append({
                "title": group["title"], "icon": icon, "section": section,
                "links": options, "url": options[0]["url"],
                "active": any(item["active"] for item in options),
            })
    for name, title, icon in (("User", "회원", "user"), ("PartnerBooking", "예약", "calendar"),
                              ("Partner", "업체", "tool"), ("Notice", "공지", "doc"),
                              ("Vehicle", "차량", "car")):
        if name in links and len(menu["mobile"]) < 3:
            menu["mobile"].append({**links[name], "mobile": title, "icon": icon})
    menu["members"] = links.get("User")
    menu["access"] = links.get("PartnerAccessRequest")
    request._operations_menu = menu
    return menu
