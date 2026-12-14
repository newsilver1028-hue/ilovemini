from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0058_assistant_limits")]
    operations = [
        migrations.AlterModelOptions(
            name="assistantmonth",
            options={
                "verbose_name": "미니박사 월 사용액",
                "verbose_name_plural": "미니박사 월 사용액",
            },
        ),
    ]
