"""Store only the cafe nickname a member enters. A Naver account alias is separate."""
import unicodedata

from django.contrib.auth import get_user_model
from django.db import transaction

from .models import CafeNicknameCheck


STATUS_LABELS = {"empty": "미등록", "pending": "회원 입력", "verified": "관리자 확인"}


def nickname_key(value):
    return unicodedata.normalize("NFKC", value.strip()).casefold()


def usable_nickname(value):
    return (isinstance(value, str) and 0 < len(value.strip()) <= 40
            and not any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value))


def cafe_nickname(user):
    for provider in ("naver_identity", "apple_identity"):
        identity = getattr(user, provider, None)
        if identity and identity.cafe_nickname.strip():
            return identity.cafe_nickname.strip()
    return ""


def cafe_status(user):
    nickname = cafe_nickname(user)
    if not nickname:
        return "empty"
    check = getattr(user, "cafe_nickname_check", None)
    return "verified" if check and check.nickname == nickname else "pending"


def cafe_fields(user):
    return {
        "cafe_nickname": cafe_nickname(user),
        "cafe_nickname_status": cafe_status(user),
    }


def lock_member(pk):
    # Serialize admin checks and app edits on the user, not on nullable outer joins.
    return get_user_model().objects.select_for_update().get(pk=pk)


class NicknameConflict(Exception):
    pass


@transaction.atomic
def save_cafe_nickname(user_id, nickname, previous=None):
    member = lock_member(user_id)
    naver = getattr(member, "naver_identity", None)
    apple = getattr(member, "apple_identity", None)
    identity = naver or apple
    if identity is None:
        raise ValueError("로그인 회원 정보를 확인할 수 없습니다.")
    current = cafe_nickname(member)
    if nickname == current:
        return cafe_fields(member)
    if previous is not None and current != previous:
        raise NicknameConflict("다른 기기에서 카페 닉네임이 변경됐습니다. MY에서 다시 확인해 주세요.")
    if CafeNicknameCheck.objects.filter(nickname_key=nickname_key(nickname)).exclude(user=member).exists():
        raise NicknameConflict("이미 확인된 카페 닉네임입니다. 본인 닉네임이라면 운영진에게 문의해 주세요.")
    # Editing the alias always revokes a prior check, even if a later edit reverts it.
    CafeNicknameCheck.objects.filter(user=member).delete()
    identity.cafe_nickname = nickname
    identity.save(update_fields=["cafe_nickname"])
    return cafe_fields(member)
