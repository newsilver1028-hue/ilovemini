"""Secondary warehouse balances. The primary store always holds the remainder.

All inventory writers lock PartnerPart first, including a move that leaves the
shop total unchanged. No opening balance needs to be copied or backfilled.
"""
from django.conf import settings
from django.db import models
from django.db.models.functions import Lower


PRIMARY = "기본창고"
MAX_STOCK = 2_147_483_647


class PartnerWarehouse(models.Model):
    partner = models.ForeignKey("Partner", on_delete=models.CASCADE, related_name="warehouses")
    name = models.CharField(max_length=60)

    class Meta:
        ordering = ("name", "pk")
        constraints = [models.UniqueConstraint(
            "partner", Lower("name"), name="unique_shop_warehouse_name",
        )]

    def __str__(self):
        return self.name


class WarehouseStock(models.Model):
    part = models.ForeignKey("PartnerPart", on_delete=models.PROTECT, related_name="warehouse_stock")
    warehouse = models.ForeignKey(PartnerWarehouse, on_delete=models.PROTECT, related_name="stock")
    quantity = models.PositiveIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("part", "warehouse"), name="unique_warehouse_part",
        )]


class WarehouseEvent(models.Model):
    class Kind(models.TextChoices):
        MOVE = "move", "이동"
        COUNT = "count", "실사"

    operation_id = models.UUIDField(unique=True)
    part = models.ForeignKey("PartnerPart", on_delete=models.PROTECT, related_name="warehouse_events")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    # Null on a move means the primary warehouse. Counts use source only.
    source = models.ForeignKey(PartnerWarehouse, null=True, on_delete=models.PROTECT, related_name="+")
    destination = models.ForeignKey(PartnerWarehouse, null=True, on_delete=models.PROTECT, related_name="+")
    before = models.PositiveIntegerField()
    after = models.PositiveIntegerField()
    destination_after = models.PositiveIntegerField(null=True)
    total_after = models.PositiveIntegerField()
    adjustment = models.OneToOneField("PartnerStockMovement", null=True, on_delete=models.PROTECT)
    note = models.CharField(max_length=160, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-pk",)

    @property
    def delta(self):
        return self.after - self.before

    @property
    def moved(self):
        return self.before - self.after


def allocated_quantities(part_ids):
    """Call after locking the affected parts before any primary warehouse issue."""
    return dict(WarehouseStock.objects.filter(part_id__in=part_ids).values("part_id")
                .annotate(allocated=models.Sum("quantity")).values_list("part_id", "allocated"))
