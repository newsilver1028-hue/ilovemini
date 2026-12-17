from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0079_work_order_verification")]
    operations = [
        migrations.AddField(
            model_name="partnerdailyclose", name="reopened_at",
            field=models.DateTimeField("재마감 대기 시각", null=True, blank=True),
        ),
        migrations.AddField(
            model_name="partnerworkorder", name="app_estimate",
            field=models.ForeignKey(to="core.serviceestimate", on_delete=models.PROTECT,
                                    null=True, blank=True, editable=False, related_name="+",
                                    verbose_name="연결된 앱 견적"),
        ),
    ]
