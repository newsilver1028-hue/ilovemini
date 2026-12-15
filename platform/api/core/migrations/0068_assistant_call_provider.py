from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0067_weekly_break"),
    ]

    operations = [
        migrations.AddField(
            model_name="assistantcall",
            name="provider",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
