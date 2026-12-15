"""Vehicle labels shared by the vehicle API and the assistant's safe context."""

import json
import re
import unicodedata
from pathlib import Path


vehicle_catalog = json.loads(Path(__file__).with_name("vehicle_catalog.json").read_text(encoding="utf-8"))
known_brands = frozenset(vehicle_catalog)

# The catalog labels themselves are always accepted. Alternate spellings are
# only lookup keys; no value supplied by the user becomes an AI label.
_ALIASES = {
    "현대": ("Hyundai", "현대자동차"),
    "제네시스": ("Genesis",),
    "기아": ("Kia", "기아자동차"),
    "쉐보레": ("Chevrolet", "Chevy", "쉐비"),
    "GM대우·대우": ("GM대우", "대우", "GM Daewoo", "Daewoo"),
    "르노코리아·르노삼성": ("르노코리아", "르노삼성", "Renault Korea", "Renault Samsung"),
    "KG모빌리티·쌍용": ("KG모빌리티", "KGM", "쌍용", "쌍용자동차", "KG Mobility", "SsangYong"),
    "MINI": ("미니", "BMW MINI", "BMW 미니"),
    "BMW": ("비엠더블유", "비엠"),
    "메르세데스-벤츠": ("Mercedes-Benz", "Mercedes", "Benz", "벤츠", "메르세데스"),
    "아우디": ("Audi",),
    "폭스바겐": ("Volkswagen", "VW", "폭스바겐코리아"),
    "포르쉐": ("Porsche", "포르셰"),
    "스마트": ("Smart",),
    "오펠": ("Opel",),
    "토요타": ("Toyota", "도요타"),
    "렉서스": ("Lexus",),
    "혼다": ("Honda",),
    "닛산": ("Nissan",),
    "인피니티": ("Infiniti",),
    "마쓰다": ("Mazda", "마쯔다"),
    "스바루": ("Subaru",),
    "미쓰비시": ("Mitsubishi", "미츠비시"),
    "스즈키": ("Suzuki",),
    "테슬라": ("Tesla",),
    "포드": ("Ford",),
    "링컨": ("Lincoln",),
    "캐딜락": ("Cadillac",),
    "GMC": ("지엠씨",),
    "지프": ("Jeep",),
    "크라이슬러": ("Chrysler",),
    "닷지": ("Dodge", "다지"),
    "램": ("Ram",),
    "랜드로버": ("Land Rover", "Range Rover", "레인지로버"),
    "재규어": ("Jaguar",),
    "벤틀리": ("Bentley",),
    "롤스로이스": ("Rolls-Royce",),
    "애스턴마틴": ("Aston Martin", "애스톤마틴"),
    "맥라렌": ("McLaren",),
    "로터스": ("Lotus",),
    "르노": ("Renault",),
    "푸조": ("Peugeot",),
    "시트로엥": ("Citroën", "Citroen"),
    "DS": ("DS Automobiles",),
    "알핀": ("Alpine",),
    "피아트": ("Fiat",),
    "알파로메오": ("Alfa Romeo",),
    "마세라티": ("Maserati",),
    "페라리": ("Ferrari",),
    "람보르기니": ("Lamborghini",),
    "볼보": ("Volvo",),
    "폴스타": ("Polestar",),
    "사브": ("Saab",),
    "BYD": ("비야디",),
    "지커": ("Zeekr",),
}

_SEPARATOR = re.compile(r"[\s·/‐‑–—_-]+")


def _key(value):
    if not isinstance(value, str):
        return ""
    return _SEPARATOR.sub("", unicodedata.normalize("NFKC", value).casefold())


_LABELS = {
    _key(alias): brand
    for brand in known_brands
    for alias in (brand, *_ALIASES.get(brand, ()))
}
# Unbranded names like Roadster, convertible and coupe are ambiguous.
_MINI_NAMES = {_key(name) for name in (
    "쿠퍼", "쿠퍼 S", "쿠퍼 D", "쿠퍼 SD", "쿠퍼 3도어", "쿠퍼 5도어", "쿠퍼 일렉트릭",
    "클럽맨", "컨트리맨", "에이스맨", "페이스맨", "클래식 MINI",
    "Cooper", "Cooper S", "Cooper D", "Cooper SD", "Clubman", "Countryman", "Aceman", "Paceman",
)}
_COMPACT = {
    prefix + _key(model): brand
    for prefix, brand in _LABELS.items()
    for model in vehicle_catalog[brand]
}


def canonical_manufacturer(value):
    """Normalize an explicit, whole manufacturer label. Unknown is always blank."""
    return _LABELS.get(_key(value), "")


def manufacturer_from_model(model_name):
    """Infer the old picker’s 'brand model' label without arbitrary substring matches."""
    if not isinstance(model_name, str):
        return ""
    parts = _SEPARATOR.split(unicodedata.normalize("NFKC", model_name).strip().casefold())
    # Prefer 'Renault Korea' to 'Renault' and 'BMW MINI' to 'BMW'.
    for count in range(min(len(parts), 4), 0, -1):
        brand = _LABELS.get("".join(parts[:count]))
        if brand:
            return brand
    compact = "".join(parts)
    if compact in _MINI_NAMES:
        return "MINI"
    for prefix in ("미니", "mini"):
        if compact.startswith(prefix) and compact[len(prefix):] in _MINI_NAMES:
            return "MINI"
    # Accept joined catalog labels but never guess from e.g. '미니밴' or 'MINIvan'.
    return _COMPACT.get(compact, "")


def effective_manufacturer(manufacturer, model_name):
    """Return only a trusted catalog label, even for legacy rows defaulted to MINI."""
    brand = canonical_manufacturer(manufacturer)
    if brand and brand != "MINI":
        return brand
    return manufacturer_from_model(model_name)


def catalog_model(brand, name):
    """Return a picker label only. Never echo a plate, VIN or arbitrary free text."""
    text = name.strip().casefold()
    labels = vehicle_catalog.get(brand, ())
    if brand == "MINI":
        labels = (*labels, "쿠퍼", "3도어", "5도어")
    for model in labels:
        if text.endswith(model.casefold()):
            prefix = text[:-len(model)].strip()
            if not prefix or canonical_manufacturer(prefix) == brand:
                return model
    return ""
