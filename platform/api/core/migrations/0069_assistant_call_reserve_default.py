from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0068_assistant_call_provider"),
    ]

    operations = [
        migrations.AlterField(
            model_name="assistantcall",
            name="micro_usd",
            field=models.PositiveIntegerField(default=750),
        ),
    ]
