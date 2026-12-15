from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0069_assistant_call_reserve_default"),
    ]

    operations = [
        migrations.AddField(
            model_name="naveridentity",
            name="oauth_grant",
            field=models.TextField(blank=True, default="", editable=False),
        ),
        migrations.AddField(
            model_name="naveroauthattempt",
            name="sealed_grant",
            field=models.TextField(blank=True, default="", editable=False),
        ),
    ]
