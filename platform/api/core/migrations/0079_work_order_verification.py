from django.db import migrations, models
from django.db.models.functions import Cast, Concat


def link_issued_entries(apps, schema_editor):
    """Only link a historical, system-generated record for that exact order."""
    alias = schema_editor.connection.alias
    Order = apps.get_model("core", "PartnerWorkOrder")
    Entry = apps.get_model("core", "LedgerEntry")
    previous = Entry.objects.using(alias).filter(
        partner_id=models.OuterRef("partner_id"), vehicle_id=models.OuterRef("vehicle_id"),
        source="partner", kind="service", corrects__isnull=True,
        verified_at=models.OuterRef("completed_at"),
        description=Concat(models.Value("작업지시 #"), Cast(models.OuterRef("pk"), models.CharField()),
                           models.Value(" 정비 완료")),
    ).order_by("pk")
    Order.objects.using(alias).filter(
        status="completed", completed_at__isnull=False, booking__isnull=False,
        vehicle__isnull=False, verified_entry__isnull=True,
    ).update(verified_entry_id=models.Subquery(previous.values("pk")[:1]))


class Migration(migrations.Migration):
    dependencies = [("core", "0078_oil_settlement_checks")]
    operations = [
        migrations.AddField(
            model_name="partnerworkorder", name="intake_ownership",
            field=models.ForeignKey(to="core.vehicleownership", on_delete=models.SET_NULL, null=True, blank=True,
                                    editable=False, related_name="+", verbose_name="현장 QR 접수 당시 차량 등록"),
        ),
        migrations.AddField(
            model_name="partnerworkorder", name="verified_entry",
            field=models.OneToOneField(to="core.ledgerentry", on_delete=models.SET_NULL, null=True, blank=True,
                                       editable=False, related_name="completed_work_order", verbose_name="발급한 인증 정비기록"),
        ),
        migrations.RunPython(link_issued_entries, migrations.RunPython.noop),
    ]
