from django.db import migrations, models


# Frozen labels from the old picker. Only correct its explicit "make model"
# format. A bare model name, nickname or chassis code is not reliable evidence.
MAKES = (
    "현대", "제네시스", "기아", "쉐보레", "GM대우·대우", "르노코리아·르노삼성",
    "KG모빌리티·쌍용", "BMW", "메르세데스-벤츠", "아우디", "폭스바겐", "포르쉐",
    "스마트", "오펠", "토요타", "렉서스", "혼다", "닛산", "인피니티", "마쓰다",
    "스바루", "미쓰비시", "스즈키", "테슬라", "포드", "링컨", "캐딜락",
    "GMC", "지프", "크라이슬러", "닷지", "램", "랜드로버", "재규어", "벤틀리",
    "롤스로이스", "애스턴마틴", "맥라렌", "로터스", "르노", "푸조", "시트로엥",
    "DS", "알핀", "피아트", "알파로메오", "마세라티", "페라리", "람보르기니",
    "볼보", "폴스타", "사브", "BYD", "지커",
)


def correct_legacy_makes(apps, schema_editor):
    vehicles = apps.get_model("core", "Vehicle").objects.using(schema_editor.connection.alias)
    # Older versions defaulted manufacturer to MINI even when another maker
    # was selected. Leave both user-entered makes and BMW MINI labels alone.
    legacy = vehicles.filter(status="active", manufacturer="MINI").exclude(
        model_name__istartswith="BMW MINI"
    ).exclude(model_name__startswith="BMW 미니")
    filters = models.Q()
    conditions = []
    for make in MAKES:
        prefix = models.Q(model_name__startswith=make + " ")
        filters |= prefix
        conditions.append(models.When(prefix, then=models.Value(make)))
    legacy.filter(filters).update(manufacturer=models.Case(*conditions))


class Migration(migrations.Migration):
    dependencies = [("core", "0071_member_ai_consent")]
    operations = [
        migrations.AlterField(
            model_name="vehicle", name="manufacturer",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
        migrations.RunPython(correct_legacy_makes, migrations.RunPython.noop),
    ]
