import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0072_vehicle_manufacturer'),
    ]

    operations = [
        migrations.CreateModel(
            name='DoctorCase',
            fields=[
                ('post', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, serialize=False, to='core.doctorpost')),
                ('source_comment_id', models.PositiveBigIntegerField(null=True)),
                ('vehicle_code', models.CharField(db_index=True, max_length=3)),
                ('question', models.CharField(max_length=120)),
                ('outcome', models.CharField(max_length=180)),
                ('allow_ai', models.BooleanField(default=False)),
                ('allow_training', models.BooleanField(default=False)),
            ],
        ),
        migrations.AddField(
            model_name='doctorpost',
            name='rights_ref',
            field=models.CharField(blank=True, max_length=64),
        ),
    ]
