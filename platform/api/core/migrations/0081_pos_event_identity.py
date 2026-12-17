from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0080_workshop_approval_and_reclose")]
    operations = [
        # One integration per shop. Provider names are editable display labels.
        # No backfill or deletion: fail atomically on any legacy collision.
        migrations.AddConstraint(
            model_name="partnerpayment",
            constraint=models.UniqueConstraint(
                fields=["partner", "provider_transaction_id"], name="unique_shop_pos_event",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="partnerpayment", name="unique_partner_pos_transaction",
        ),
    ]
