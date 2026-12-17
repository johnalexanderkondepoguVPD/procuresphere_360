from decimal import Decimal

import django
from django.db import models

from apps.core.models import TimeStampedModel

_CHECK_KW = "condition" if django.VERSION >= (5, 1) else "check"


class GoodsReceipt(TimeStampedModel):
    grn_number = models.CharField(max_length=50, unique=True)
    po = models.ForeignKey(
        "orders.PurchaseOrder", on_delete=models.PROTECT, related_name="receipts"
    )
    received_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="received_grns"
    )
    received_date = models.DateTimeField()
    delivery_note_number = models.CharField(max_length=100, blank=True)
    remarks = models.TextField(blank=True)

    # GRN dispatch state: once sent to Finance & Vendor it is immutable (single dispatch)
    finance_dispatched_at = models.DateTimeField(null=True, blank=True, db_index=True)
    dispatched_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dispatched_grns",
    )

    def __str__(self):
        return f"{self.grn_number} for {self.po.po_number}"

    @property
    def overall_inspection_status(self):
        lines = list(self.lines.all())
        if not lines:
            return "PENDING"
        statuses = [line.inspection_status for line in lines]
        if all(s == "PASSED" for s in statuses):
            return "PASSED"
        if any(s in ["FAILED", "REJECTED"] for s in statuses):
            return "FAILED"
        if any(s == "PASSED" for s in statuses):
            return "PARTIALLY_INSPECTED"
        return "PENDING"

    @property
    def stock_handoff_status(self):
        lines = list(self.lines.all())
        if not lines:
            return "NO_STOCK"
        accepted_lines = [line for line in lines if line.quantity_accepted > Decimal("0.00")]
        if not accepted_lines:
            return "ALL_REJECTED"
        handed_off_count = sum(1 for line in accepted_lines if line.is_handed_off)
        if handed_off_count == len(accepted_lines):
            return "HANDED_OFF"
        if handed_off_count > 0:
            return "PARTIALLY_HANDED_OFF"
        return "PENDING_HANDOFF"

    @property
    def stock_handoff_status_display(self):
        status_map = {
            "HANDED_OFF": "Handed Off to Stock",
            "PARTIALLY_HANDED_OFF": "Partially Handed Off",
            "PENDING_HANDOFF": "Pending Stock Handoff",
            "ALL_REJECTED": "All Items Rejected",
            "NO_STOCK": "No Stock",
        }
        return status_map.get(self.stock_handoff_status, "Pending Stock Handoff")

    @property
    def can_hand_off_to_stock(self):
        accepted_lines = [
            line for line in self.lines.all() if line.quantity_accepted > Decimal("0.00")
        ]
        return len(accepted_lines) > 0 and self.stock_handoff_status != "HANDED_OFF"


class ReceiptLine(TimeStampedModel):
    receipt = models.ForeignKey(GoodsReceipt, on_delete=models.CASCADE, related_name="lines")
    po_line = models.ForeignKey(
        "orders.POLine", on_delete=models.PROTECT, related_name="receipt_lines"
    )
    quantity_received = models.DecimalField(max_digits=12, decimal_places=2)
    quantity_accepted = models.DecimalField(max_digits=12, decimal_places=2)
    quantity_rejected = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    notes = models.CharField(max_length=255, blank=True)

    def save(self, *args, **kwargs):
        self.quantity_rejected = self.quantity_received - self.quantity_accepted
        super().save(*args, **kwargs)

    @property
    def inspection_status(self):
        try:
            insp = self.inspection
        except Exception:
            insp = None
        prefetched = getattr(self, "_prefetched_objects_cache", {})
        has_rejections = (
            bool(prefetched["rejections"])
            if "rejections" in prefetched
            else self.rejections.exists()
        )
        if self.quantity_rejected > Decimal("0.00") or has_rejections:
            return "REJECTED"
        if not insp:
            return "PENDING"
        if insp.passed:
            return "PASSED"
        return "FAILED"

    @property
    def inspection_status_display(self):
        status_map = {
            "PENDING": "Pending Inspection",
            "PASSED": "Passed",
            "FAILED": "Failed",
            "REJECTED": "Rejected",
            "PARTIALLY_INSPECTED": "Partially Inspected",
        }
        return status_map.get(self.inspection_status, "Pending Inspection")

    @property
    def latest_rejection(self):
        prefetched = getattr(self, "_prefetched_objects_cache", {})
        if "rejections" in prefetched:
            records = prefetched["rejections"]
            return max(records, key=lambda r: r.created_at) if records else None
        return self.rejections.order_by("-created_at").first()

    @property
    def is_handed_off(self):
        try:
            return self.stock_handoff is not None
        except Exception:
            return False

    @property
    def stock_handoff_record(self):
        try:
            return self.stock_handoff
        except Exception:
            return None

    def __str__(self):
        return f"GRN Line: Recv {self.quantity_received}, Accept {self.quantity_accepted}, Reject {self.quantity_rejected}"


class InspectionRecord(TimeStampedModel):
    receipt_line = models.OneToOneField(
        ReceiptLine, on_delete=models.CASCADE, related_name="inspection"
    )
    inspected_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="inspections"
    )
    passed = models.BooleanField(default=True)
    inspection_notes = models.TextField()

    def __str__(self):
        return f"Inspection {'PASSED' if self.passed else 'FAILED'} by {self.inspected_by.email}"


class RejectionRecord(TimeStampedModel):
    receipt_line = models.ForeignKey(
        ReceiptLine, on_delete=models.CASCADE, related_name="rejections"
    )
    rejected_quantity = models.DecimalField(max_digits=12, decimal_places=2)
    rejection_reason = models.TextField()
    returned_to_vendor = models.BooleanField(default=False)

    def __str__(self):
        return f"Rejection: {self.rejected_quantity} units - {self.rejection_reason[:50]}"


class StockHandoffRecord(TimeStampedModel):
    """
    Formal record of accepted GRN materials handed over into warehouse inventory/stock.
    Provides complete end-to-end traceability from PO -> Receipt -> Inspection -> Stock.
    """

    receipt_line = models.OneToOneField(
        ReceiptLine, on_delete=models.CASCADE, related_name="stock_handoff"
    )
    handed_off_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="stock_handoffs"
    )
    quantity_handed_off = models.DecimalField(max_digits=12, decimal_places=2)
    storage_location = models.CharField(max_length=100, default="MAIN-WH")
    handoff_notes = models.TextField(blank=True, default="")
    handed_off_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Stock Handoff: {self.quantity_handed_off} units to {self.storage_location} ({self.receipt_line.receipt.grn_number})"


class StockItem(TimeStampedModel):
    """
    Minimal inventory position for an ordered item at a storage location.
    Quantity on hand increases via GRN stock handoffs (IN movements).
    """

    po_line = models.ForeignKey(
        "orders.POLine", on_delete=models.PROTECT, related_name="stock_items"
    )
    location = models.CharField(max_length=100, default="MAIN-WH")
    quantity_on_hand = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["po_line", "location"], name="stock_item_unique_line_location"
            ),
            models.CheckConstraint(
                **{_CHECK_KW: models.Q(quantity_on_hand__gte=Decimal("0.00"))},
                name="stock_item_quantity_non_negative",
            ),
        ]

    def __str__(self):
        return f"Stock: {self.po_line.item_description} @ {self.location} = {self.quantity_on_hand}"


class StockMovement(TimeStampedModel):
    """
    Append-only inventory movement ledger (IN from GRN handoff, OUT for future issues).
    """

    MOVE_IN = "IN"
    MOVE_OUT = "OUT"
    MOVE_CHOICES = [
        (MOVE_IN, "Stock In"),
        (MOVE_OUT, "Stock Out"),
    ]

    stock_item = models.ForeignKey(StockItem, on_delete=models.CASCADE, related_name="movements")
    movement_type = models.CharField(max_length=10, choices=MOVE_CHOICES)
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    reference_number = models.CharField(max_length=50, blank=True, default="")
    performed_by = models.ForeignKey(
        "accounts.User", on_delete=models.PROTECT, related_name="stock_movements"
    )
    notes = models.TextField(blank=True, default="")

    def __str__(self):
        return f"{self.movement_type} {self.quantity} x {self.stock_item.po_line.item_description} ({self.reference_number})"
