from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0070_naver_oauth_grant")]

    operations = [
        migrations.AddField(
            model_name="memberconsent",
            name="ai_accepted_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="memberconsent",
            name="ai_notice_version",
            field=models.CharField(blank=True, editable=False, max_length=64, null=True),
        ),
    ]
