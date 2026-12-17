from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import (
    CharField,
    Count,
    DateTimeField,
    DecimalField,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from apps.accounts.models import Role
from apps.accounts.permissions import IsProcurementManager
from apps.invoices.models import SupplierInvoice
from apps.organization.models import CostCenter
from apps.sourcing.models import SourcingEvent
from apps.vendors.models import Vendor

from .models import DeliverySchedule, POAmendment, POLine, PurchaseOrder
from .selectors import scope_purchase_orders_queryset
from .services import (
    acknowledge_purchase_order_service,
    approve_po_amendment_service,
    approve_purchase_order_service,
    cancel_purchase_order_governance_service,
    issue_purchase_order_service,
    reject_po_amendment_service,
    reject_purchase_order_service,
    request_changes_purchase_order_service,
    request_po_amendment_service,
    submit_purchase_order_for_approval_service,
    vendor_reject_purchase_order_service,
)


class CanManagePurchaseOrder(BasePermission):
    """
    Enforces RBAC for Purchase Orders:
    - Safe methods (GET, HEAD, OPTIONS): Authenticated users (internal or vendor scoped).
    - Vendors can ONLY acknowledge their own orders via POST /acknowledge/.
    - Requesters and Auditors cannot create, update, amend, or cancel POs (403).
    - Creation/Update/Cancel restricted to PROC_EXEC, PROC_MGR, SUPER_ADMIN.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False

        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if role_code == Role.STORES_RECEIVER:
            return request.method in SAFE_METHODS

        if role_code == Role.AUDITOR:
            return request.method in SAFE_METHODS

        is_vendor = getattr(request.user, "is_vendor", False) or role_code == Role.VENDOR_USER

        if is_vendor:
            if request.method in SAFE_METHODS:
                return True
            if view.action in ("acknowledge", "vendor_reject"):
                return True
            return False

        if role_code == Role.REQUESTER:
            return request.method in SAFE_METHODS

        if request.method in SAFE_METHODS:
            return True

        if getattr(view, "action", None) == "destroy" or request.method == "DELETE":
            return bool(request.user.is_superuser or role_code == Role.SUPER_ADMIN)

        if getattr(view, "action", None) in (
            "reject",
            "request_changes",
            "approve_amendment",
            "reject_amendment",
        ):
            return bool(request.user.is_superuser or role_code in (Role.SUPER_ADMIN, Role.PROC_MGR))

        return request.user.is_superuser or request.user.role_code in [
            Role.SUPER_ADMIN,
            Role.PROC_MGR,
            Role.PROC_EXEC,
        ]

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        is_vendor = getattr(request.user, "is_vendor", False) or role_code == Role.VENDOR_USER
        if is_vendor:
            user_vendor_id = getattr(request.user, "vendor_id", None)
            if not user_vendor_id or user_vendor_id != obj.vendor_id:
                return False
            if request.method in SAFE_METHODS:
                return obj.status in [
                    PurchaseOrder.STATUS_ISSUED,
                    PurchaseOrder.STATUS_ACKNOWLEDGED,
                    PurchaseOrder.STATUS_PARTIAL_RECEIPT,
                    PurchaseOrder.STATUS_COMPLETED,
                ]
            if view.action in ("acknowledge", "vendor_reject"):
                return obj.status == PurchaseOrder.STATUS_ISSUED
            return False
        return True


class POLineSerializer(serializers.ModelSerializer):
    remaining_quantity = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    def validate_unit_price(self, value):
        if value <= Decimal("0.00"):
            raise serializers.ValidationError("Unit price must be greater than zero.")
        if value.as_tuple().exponent < -2:
            raise serializers.ValidationError("Unit price cannot have more than 2 decimal places.")
        return value

    def validate_quantity(self, value):
        if value <= Decimal("0.00"):
            raise serializers.ValidationError("Quantity must be greater than zero.")
        return value

    class Meta:
        model = POLine
        fields = [
            "id",
            "item_description",
            "quantity",
            "quantity_received",
            "remaining_quantity",
            "unit_of_measure",
            "unit_price",
            "line_total",
            "created_at",
            "updated_at",
        ]


class POAmendmentSerializer(serializers.ModelSerializer):
    requested_by_email = serializers.CharField(source="requested_by.email", read_only=True)
    approved_by_email = serializers.CharField(source="approved_by.email", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = POAmendment
        fields = [
            "id",
            "amendment_number",
            "status",
            "status_display",
            "reason",
            "delta_amount",
            "proposed_changes",
            "previous_version_snapshot",
            "requested_by",
            "requested_by_email",
            "approved_by",
            "approved_by_email",
            "approved_at",
            "rejection_reason",
            "created_at",
        ]


class DeliveryScheduleSerializer(serializers.ModelSerializer):
    line_description = serializers.CharField(source="po_line.item_description", read_only=True)

    class Meta:
        model = DeliverySchedule
        fields = [
            "id",
            "po_line",
            "line_description",
            "expected_delivery_date",
            "quantity_expected",
            "destination_address",
            "status",
            "created_at",
        ]


class POInvoiceSummarySerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = SupplierInvoice
        fields = [
            "id",
            "invoice_number",
            "invoice_date",
            "due_date",
            "status",
            "status_display",
            "subtotal",
            "tax_amount",
            "total_amount",
            "created_at",
        ]


class PurchaseOrderSerializer(serializers.ModelSerializer):
    lines = POLineSerializer(many=True, read_only=True)
    amendments = POAmendmentSerializer(many=True, read_only=True)
    delivery_schedules = DeliveryScheduleSerializer(many=True, read_only=True)
    invoices = POInvoiceSummarySerializer(many=True, read_only=True)

    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    vendor_number = serializers.CharField(source="vendor.vendor_number", read_only=True)
    vendor_status = serializers.CharField(source="vendor.status", read_only=True)
    vendor_risk_level = serializers.SerializerMethodField()

    cost_center_code = serializers.CharField(source="cost_center.code", read_only=True)
    department_id = serializers.CharField(source="cost_center.department.id", read_only=True)
    department_name = serializers.CharField(source="cost_center.department.name", read_only=True)
    department_code = serializers.CharField(source="cost_center.department.code", read_only=True)

    requisition_number = serializers.CharField(
        source="requisition.requisition_number", read_only=True
    )
    sourcing_title = serializers.CharField(source="sourcing_event.title", read_only=True)

    status_display = serializers.CharField(source="get_status_display", read_only=True)
    acknowledged_by_email = serializers.CharField(source="acknowledged_by.email", read_only=True)
    is_acknowledged = serializers.SerializerMethodField()

    lines_count = serializers.SerializerMethodField()
    total_quantity_ordered = serializers.SerializerMethodField()
    total_quantity_received = serializers.SerializerMethodField()
    fulfillment_percentage = serializers.SerializerMethodField()
    delivery_schedules_count = serializers.SerializerMethodField()
    invoices_count = serializers.SerializerMethodField()
    amendments_count = serializers.SerializerMethodField()
    latest_amendment_reason = serializers.SerializerMethodField()
    latest_amendment_date = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseOrder
        fields = [
            "id",
            "po_number",
            "version",
            "status",
            "status_display",
            "vendor",
            "vendor_name",
            "vendor_number",
            "vendor_status",
            "vendor_risk_level",
            "cost_center",
            "cost_center_code",
            "department_id",
            "department_name",
            "department_code",
            "requisition",
            "requisition_number",
            "sourcing_event",
            "sourcing_title",
            "subtotal",
            "tax_amount",
            "total_amount",
            "terms_and_conditions",
            "acknowledged_at",
            "acknowledged_by",
            "acknowledged_by_email",
            "acknowledgement_notes",
            "is_acknowledged",
            "lines_count",
            "total_quantity_ordered",
            "total_quantity_received",
            "fulfillment_percentage",
            "delivery_schedules_count",
            "invoices_count",
            "amendments_count",
            "latest_amendment_reason",
            "latest_amendment_date",
            "created_at",
            "updated_at",
            "lines",
            "amendments",
            "delivery_schedules",
            "invoices",
        ]
        read_only_fields = [
            "status",
            "version",
            "subtotal",
            "tax_amount",
            "total_amount",
            "acknowledged_at",
            "acknowledged_by",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "po_number": {"required": False},
        }

    def validate(self, attrs):
        vendor = attrs.get("vendor", getattr(self.instance, "vendor", None))
        if vendor and vendor.status != Vendor.STATUS_ACTIVE:
            if vendor.status == Vendor.STATUS_SUSPENDED:
                raise serializers.ValidationError(
                    {
                        "vendor": [
                            f"Cannot create Purchase Order: Vendor '{vendor.legal_name}' is not ACTIVE (current status: SUSPENDED). POs cannot be issued to suspended vendors."
                        ]
                    }
                )
            raise serializers.ValidationError(
                {
                    "vendor": [
                        f"Cannot create Purchase Order: Vendor '{vendor.legal_name}' is not ACTIVE (current status: {vendor.status})."
                    ]
                }
            )

        # A PO can only be created from an APPROVED requisition (on create, or if requisition is reassigned)
        requisition = attrs.get("requisition", getattr(self.instance, "requisition", None))
        is_new_or_changed_req = self.instance is None or (
            "requisition" in attrs
            and attrs["requisition"] != getattr(self.instance, "requisition", None)
        )
        if (
            is_new_or_changed_req
            and requisition
            and requisition.status not in ("APPROVED", "SOURCING")
        ):
            raise serializers.ValidationError(
                {
                    "requisition": [
                        f"Cannot create Purchase Order from requisition '{requisition.pr_number}': Requisition status is '{requisition.status}' (must be APPROVED)."
                    ]
                }
            )

        # A PO can only be created from an AWARDED sourcing event
        sourcing_event = attrs.get("sourcing_event", getattr(self.instance, "sourcing_event", None))
        if sourcing_event and sourcing_event.status != SourcingEvent.STATUS_AWARDED:
            raise serializers.ValidationError(
                {
                    "sourcing_event": [
                        f"Cannot create Purchase Order from sourcing event '{sourcing_event.event_number}': Sourcing event status is '{sourcing_event.status}' (must be AWARDED)."
                    ]
                }
            )

        po_num = attrs.get("po_number") or self.initial_data.get("po_number")
        if po_num and str(po_num).strip():
            clean_po = str(po_num).strip()
            qs_po = PurchaseOrder.objects.filter(po_number__iexact=clean_po)
            if self.instance:
                qs_po = qs_po.exclude(pk=self.instance.pk)
            if qs_po.exists():
                raise serializers.ValidationError(
                    {"po_number": [f"Purchase Order with number '{clean_po}' already exists."]}
                )

        if self.instance is None:
            lines_data = self.initial_data.get("lines") or self.initial_data.get("line_items")
            if not lines_data or not isinstance(lines_data, list) or len(lines_data) == 0:
                raise serializers.ValidationError(
                    {"lines": ["A purchase order requires at least one line item."]}
                )
            for idx, line_item in enumerate(lines_data):
                if isinstance(line_item, dict):
                    desc = str(line_item.get("item_description", "")).strip()
                    if not desc:
                        raise serializers.ValidationError(
                            {"lines": [f"Item description is required for line item {idx + 1}."]}
                        )
                    price = line_item.get("unit_price")
                    if price is not None:
                        try:
                            d_price = Decimal(str(price))
                            if d_price < Decimal("0.00"):
                                raise serializers.ValidationError(
                                    {
                                        "lines": [
                                            f"Unit price cannot be negative for line item {idx + 1}."
                                        ]
                                    }
                                )
                            if d_price == Decimal("0.00"):
                                raise serializers.ValidationError(
                                    {
                                        "lines": [
                                            f"Unit price must be greater than zero for line item {idx + 1}."
                                        ]
                                    }
                                )
                            if d_price.as_tuple().exponent < -2:
                                raise serializers.ValidationError(
                                    {
                                        "lines": [
                                            f"Unit price cannot have more than 2 decimal places for line item {idx + 1}."
                                        ]
                                    }
                                )
                        except (TypeError, ValueError, ArithmeticError) as e:
                            if isinstance(e, serializers.ValidationError):
                                raise
                            raise serializers.ValidationError(
                                {"lines": [f"Invalid unit price for line item {idx + 1}."]}
                            )
                    qty = line_item.get("quantity")
                    if qty is not None:
                        try:
                            if Decimal(str(qty)) <= Decimal("0.00"):
                                raise serializers.ValidationError(
                                    {
                                        "lines": [
                                            f"Quantity must be greater than zero for line item {idx + 1}."
                                        ]
                                    }
                                )
                        except (TypeError, ValueError, ArithmeticError):
                            raise serializers.ValidationError(
                                {"lines": [f"Invalid quantity for line item {idx + 1}."]}
                            )
        return attrs

    def create(self, validated_data):
        from django.db import transaction

        with transaction.atomic():
            if not validated_data.get("po_number"):
                from apps.core.services import generate_document_number

                validated_data["po_number"] = generate_document_number(
                    PurchaseOrder, "po_number", "PO"
                )
            lines_data = self.initial_data.get("lines") or self.initial_data.get("line_items") or []
            po = super().create(validated_data)
            if lines_data and isinstance(lines_data, list):
                subtotal = Decimal("0.00")
                for item in lines_data:
                    line = POLine.objects.create(
                        po=po,
                        item_description=item.get("item_description", "Item"),
                        quantity=Decimal(str(item.get("quantity", "1"))),
                        unit_price=Decimal(str(item.get("unit_price", "0.00"))),
                        unit_of_measure=item.get("unit_of_measure", "EA"),
                    )
                    subtotal += line.line_total
                tax = subtotal * Decimal("0.10")
                po.subtotal = subtotal
                po.tax_amount = tax
                po.total_amount = subtotal + tax
                po.save(update_fields=["subtotal", "tax_amount", "total_amount"])
            return po

    def get_vendor_risk_level(self, obj):
        if hasattr(obj, "_vendor_risk_level"):
            return obj._vendor_risk_level or "LOW"
        if hasattr(obj, "vendor") and obj.vendor:
            cached_records = getattr(obj.vendor, "_prefetched_objects_cache", {}).get(
                "risk_records"
            )
            if cached_records is not None:
                latest = sorted(cached_records, key=lambda r: r.created_at, reverse=True)
                return latest[0].risk_level if latest else "LOW"
            latest_risk = obj.vendor.risk_records.order_by("-created_at").first()
            return latest_risk.risk_level if latest_risk else "LOW"
        return "LOW"

    def get_is_acknowledged(self, obj):
        return bool(obj.acknowledged_at or obj.status == PurchaseOrder.STATUS_ACKNOWLEDGED)

    def get_lines_count(self, obj):
        if hasattr(obj, "_lines_count"):
            return int(obj._lines_count or 0)
        if hasattr(obj, "_prefetched_objects_cache") and "lines" in obj._prefetched_objects_cache:
            return len(obj._prefetched_objects_cache["lines"])
        return obj.lines.count()

    def get_total_quantity_ordered(self, obj):
        if hasattr(obj, "_total_quantity_ordered"):
            return float(obj._total_quantity_ordered or Decimal("0.00"))
        total = sum((line.quantity for line in obj.lines.all()), Decimal("0.00"))
        return float(total)

    def get_total_quantity_received(self, obj):
        if hasattr(obj, "_total_quantity_received"):
            return float(obj._total_quantity_received or Decimal("0.00"))
        total = sum(
            (line.quantity_received or Decimal("0.00") for line in obj.lines.all()),
            Decimal("0.00"),
        )
        return float(total)

    def get_fulfillment_percentage(self, obj):
        if hasattr(obj, "_lines_count"):
            lines_cnt = int(obj._lines_count or 0)
            if lines_cnt == 0:
                return 100.0 if obj.status == PurchaseOrder.STATUS_COMPLETED else 0.0
            total_ordered = obj._total_quantity_ordered or Decimal("0.00")
            total_received = obj._total_quantity_received or Decimal("0.00")
            if total_ordered <= Decimal("0.00"):
                return 100.0 if obj.status == PurchaseOrder.STATUS_COMPLETED else 0.0
            pct = (total_received / total_ordered) * Decimal("100.0")
            return min(100.0, round(float(pct), 1))
        lines = list(obj.lines.all())
        if not lines:
            return 100.0 if obj.status == PurchaseOrder.STATUS_COMPLETED else 0.0
        total_ordered = sum((line.quantity for line in lines), Decimal("0.00"))
        total_received = sum(
            (line.quantity_received or Decimal("0.00") for line in lines),
            Decimal("0.00"),
        )
        if total_ordered <= Decimal("0.00"):
            return 100.0 if obj.status == PurchaseOrder.STATUS_COMPLETED else 0.0
        pct = (total_received / total_ordered) * Decimal("100.0")
        return min(100.0, round(float(pct), 1))

    def _get_prefetched_or_none(self, obj, rel_name):
        cache = getattr(obj, "_prefetched_objects_cache", None)
        if cache is not None and rel_name in cache:
            return cache[rel_name]
        return None

    def _get_latest_amendment(self, obj):
        amendments = self._get_prefetched_or_none(obj, "amendments")
        if amendments is not None:
            return max(amendments, key=lambda a: a.amendment_number) if amendments else None
        return obj.amendments.order_by("-amendment_number").first()

    def get_delivery_schedules_count(self, obj):
        if hasattr(obj, "_delivery_schedules_count"):
            return int(obj._delivery_schedules_count or 0)
        schedules = self._get_prefetched_or_none(obj, "delivery_schedules")
        return len(schedules) if schedules is not None else obj.delivery_schedules.count()

    def get_invoices_count(self, obj):
        if hasattr(obj, "_invoices_count"):
            return int(obj._invoices_count or 0)
        invoices = self._get_prefetched_or_none(obj, "invoices")
        return len(invoices) if invoices is not None else obj.invoices.count()

    def get_amendments_count(self, obj):
        if hasattr(obj, "_amendments_count"):
            return int(obj._amendments_count or 0)
        amendments = self._get_prefetched_or_none(obj, "amendments")
        return len(amendments) if amendments is not None else obj.amendments.count()

    def get_latest_amendment_reason(self, obj):
        if hasattr(obj, "_latest_amendment_reason"):
            return obj._latest_amendment_reason or ""
        latest = self._get_latest_amendment(obj)
        return latest.reason if latest else ""

    def get_latest_amendment_date(self, obj):
        if hasattr(obj, "_latest_amendment_date"):
            dt = obj._latest_amendment_date
            return dt.isoformat() if dt else None
        latest = self._get_latest_amendment(obj)
        return latest.created_at.isoformat() if latest else None


class PurchaseOrderListSerializer(PurchaseOrderSerializer):
    """Lightweight list serializer omitting nested arrays (available via detail endpoint)."""

    lines = None
    amendments = None
    delivery_schedules = None
    invoices = None

    class Meta(PurchaseOrderSerializer.Meta):
        fields = [
            f
            for f in PurchaseOrderSerializer.Meta.fields
            if f not in ("lines", "amendments", "delivery_schedules", "invoices")
        ]


class PurchaseOrderViewSet(viewsets.ModelViewSet):
    queryset = PurchaseOrder.objects.select_related(
        "vendor",
        "cost_center",
        "cost_center__department",
        "cost_center__department__organization",
        "requisition",
        "sourcing_event",
        "acknowledged_by",
    ).order_by("-created_at")
    serializer_class = PurchaseOrderSerializer
    permission_classes = [IsAuthenticated, CanManagePurchaseOrder]
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ["status", "vendor", "cost_center"]
    ordering_fields = ["created_at", "total_amount", "po_number", "version", "status"]

    def get_serializer_class(self):
        if getattr(self, "action", None) == "list":
            include_details = self.request.query_params.get("include_details", "").lower()
            if include_details not in ("true", "1", "yes"):
                return PurchaseOrderListSerializer
        return super().get_serializer_class()

    def perform_create(self, serializer):
        po = serializer.save()
        from apps.audit.models import AuditLog
        from apps.audit.services import create_audit_log_service

        actor = (
            self.request.user
            if getattr(self.request, "user", None) and self.request.user.is_authenticated
            else None
        )
        create_audit_log_service(
            actor=actor,
            action=AuditLog.ACTION_CREATE,
            target_model="PurchaseOrder",
            target_object_id=str(po.id),
            new_state={
                "po_number": po.po_number,
                "version": po.version,
                "total_amount": str(po.total_amount),
                "vendor": po.vendor.legal_name if po.vendor else "",
                "status": po.status,
            },
            request=self.request,
        )

    def create(self, request, *args, **kwargs):
        from django.db import IntegrityError, transaction

        try:
            with transaction.atomic():
                return super().create(request, *args, **kwargs)
        except IntegrityError as exc:
            err_msg = str(exc).lower()
            if "po_number" in err_msg or "orders_purchaseorder" in err_msg or "unique" in err_msg:
                return Response(
                    {
                        "error": {
                            "code": "DUPLICATE_RESOURCE",
                            "message": "A Purchase Order with this PO number already exists or concurrent creation collided. Please retry.",
                            "details": {
                                "po_number": ["Purchase Order with this PO number already exists."]
                            },
                        }
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            raise

    def get_object(self):
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        lookup_val = self.kwargs.get(lookup_url_kwarg)

        import uuid

        is_valid_uuid = False
        try:
            uuid.UUID(str(lookup_val))
            is_valid_uuid = True
        except (ValueError, AttributeError, TypeError):
            is_valid_uuid = False

        from django.db.models import Q

        base_qs = scope_purchase_orders_queryset(self.queryset, self.request.user)
        if is_valid_uuid:
            obj = base_qs.filter(Q(pk=lookup_val) | Q(po_number__iexact=str(lookup_val))).first()
        else:
            obj = base_qs.filter(po_number__iexact=str(lookup_val)).first()

        if not obj:
            unrestricted_qs = PurchaseOrder.objects.all()
            if is_valid_uuid:
                unrestricted_obj = unrestricted_qs.filter(
                    Q(pk=lookup_val) | Q(po_number__iexact=str(lookup_val))
                ).first()
            else:
                unrestricted_obj = unrestricted_qs.filter(po_number__iexact=str(lookup_val)).first()

            if unrestricted_obj:
                from rest_framework.exceptions import PermissionDenied

                raise PermissionDenied("You do not have permission to access this Purchase Order.")

            from rest_framework.exceptions import NotFound

            raise NotFound(f"Purchase Order '{lookup_val}' not found.")

        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        user = self.request.user
        qs = scope_purchase_orders_queryset(self.queryset, user)

        action_name = getattr(self, "action", None)
        include_details = self.request.query_params.get("include_details", "").lower() in (
            "true",
            "1",
            "yes",
        )
        if action_name and action_name not in ("list", "summary"):
            return qs.prefetch_related(
                "lines",
                "amendments",
                "amendments__requested_by",
                "amendments__approved_by",
                "delivery_schedules",
                "delivery_schedules__po_line",
                "invoices",
                "vendor__risk_records",
            )
        if action_name == "summary":
            return qs

        # Filter by search param
        search_query = self.request.query_params.get("search", "").strip()
        if search_query:
            qs = qs.filter(
                Q(po_number__icontains=search_query)
                | Q(vendor__legal_name__icontains=search_query)
                | Q(terms_and_conditions__icontains=search_query)
                | Q(lines__item_description__icontains=search_query)
            ).distinct()

        # Filter by status query param
        status_param = self.request.query_params.get("status", "").strip().upper()
        if status_param:
            valid_statuses = [choice[0] for choice in PurchaseOrder.STATUS_CHOICES]
            if status_param not in valid_statuses:
                raise serializers.ValidationError(
                    {
                        "status": [
                            f"Invalid status '{status_param}'. Valid choices are: {', '.join(valid_statuses)}"
                        ]
                    }
                )
            qs = qs.filter(status=status_param)

        # Filter by acknowledgement_status query param
        ack_param = self.request.query_params.get("acknowledgement_status", "").strip().lower()
        if ack_param == "acknowledged":
            qs = qs.filter(
                Q(acknowledged_at__isnull=False) | Q(status=PurchaseOrder.STATUS_ACKNOWLEDGED)
            )
        elif ack_param == "pending":
            qs = qs.filter(
                acknowledged_at__isnull=True,
                status__in=[
                    PurchaseOrder.STATUS_ISSUED,
                    PurchaseOrder.STATUS_DRAFT,
                    PurchaseOrder.STATUS_APPROVAL,
                ],
            )

        # Filter by vendor query param
        vendor_param = self.request.query_params.get("vendor", "").strip()
        if vendor_param:
            qs = qs.filter(vendor_id=vendor_param)

        # Filter by cost_center query param
        cost_center_param = self.request.query_params.get("cost_center", "").strip()
        if cost_center_param:
            qs = qs.filter(cost_center_id=cost_center_param)

        # Filter by department query param
        department_param = self.request.query_params.get("department", "").strip()
        if department_param:
            qs = qs.filter(
                Q(cost_center__department_id=department_param)
                | Q(cost_center__department__code__iexact=department_param)
            )

        # Filter by has_amendments query param
        has_amendments = self.request.query_params.get("has_amendments", "").strip().lower()
        if has_amendments in ["true", "1", "yes"]:
            qs = qs.filter(amendments__isnull=False).distinct()
        elif has_amendments in ["false", "0", "no"]:
            qs = qs.filter(amendments__isnull=True)

        # Sorting
        sort_by = self.request.query_params.get("sort_by", "").strip()
        if sort_by:
            allowed_sorts = [
                "created_at",
                "-created_at",
                "total_amount",
                "-total_amount",
                "po_number",
                "-po_number",
                "version",
                "-version",
                "status",
                "-status",
            ]
            if sort_by in allowed_sorts:
                qs = qs.order_by(sort_by)

        if include_details:
            return qs.prefetch_related(
                "lines",
                "amendments",
                "amendments__requested_by",
                "amendments__approved_by",
                "delivery_schedules",
                "delivery_schedules__po_line",
                "invoices",
                "vendor__risk_records",
            )

        from apps.vendors.models import VendorRiskRecord

        latest_risk_sq = Subquery(
            VendorRiskRecord.objects.filter(vendor_id=OuterRef("vendor_id"))
            .order_by("-created_at")
            .values("risk_level")[:1],
            output_field=CharField(),
        )
        lines_agg_sq = POLine.objects.filter(po_id=OuterRef("pk")).order_by().values("po_id")
        lines_count_sq = Subquery(
            lines_agg_sq.annotate(c=Count("id")).values("c")[:1],
            output_field=IntegerField(),
        )
        qty_ord_sq = Subquery(
            lines_agg_sq.annotate(s=Sum("quantity")).values("s")[:1],
            output_field=DecimalField(max_digits=14, decimal_places=2),
        )
        qty_rec_sq = Subquery(
            lines_agg_sq.annotate(s=Sum("quantity_received")).values("s")[:1],
            output_field=DecimalField(max_digits=14, decimal_places=2),
        )
        sched_count_sq = Subquery(
            DeliverySchedule.objects.filter(po_id=OuterRef("pk"))
            .order_by()
            .values("po_id")
            .annotate(c=Count("id"))
            .values("c")[:1],
            output_field=IntegerField(),
        )
        inv_count_sq = Subquery(
            SupplierInvoice.objects.filter(po_id=OuterRef("pk"))
            .order_by()
            .values("po_id")
            .annotate(c=Count("id"))
            .values("c")[:1],
            output_field=IntegerField(),
        )
        amd_qs = POAmendment.objects.filter(po_id=OuterRef("pk"))
        amd_count_sq = Subquery(
            amd_qs.order_by().values("po_id").annotate(c=Count("id")).values("c")[:1],
            output_field=IntegerField(),
        )
        amd_reason_sq = Subquery(
            amd_qs.order_by("-amendment_number").values("reason")[:1],
            output_field=CharField(),
        )
        amd_date_sq = Subquery(
            amd_qs.order_by("-amendment_number").values("created_at")[:1],
            output_field=DateTimeField(),
        )
        return qs.annotate(
            _vendor_risk_level=latest_risk_sq,
            _lines_count=Coalesce(lines_count_sq, Value(0)),
            _total_quantity_ordered=Coalesce(
                qty_ord_sq,
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            _total_quantity_received=Coalesce(
                qty_rec_sq,
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            ),
            _delivery_schedules_count=Coalesce(sched_count_sq, Value(0)),
            _invoices_count=Coalesce(inv_count_sq, Value(0)),
            _amendments_count=Coalesce(amd_count_sq, Value(0)),
            _latest_amendment_reason=amd_reason_sq,
            _latest_amendment_date=amd_date_sq,
        )

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """
        GET /api/v1/purchase-orders/summary/
        Returns comprehensive KPI metrics for the Purchase Orders Governance Desk.
        """
        qs = self.get_queryset()

        total_pos = qs.count()
        total_value_data = qs.aggregate(total=Sum("total_amount"))
        total_po_value = float(total_value_data["total"] or Decimal("0.00"))

        status_counts = dict(qs.order_by().values_list("status").annotate(count=Count("id")))
        issued_count = status_counts.get(PurchaseOrder.STATUS_ISSUED, 0)
        acknowledged_count = status_counts.get(PurchaseOrder.STATUS_ACKNOWLEDGED, 0)
        partial_receipt_count = status_counts.get(PurchaseOrder.STATUS_PARTIAL_RECEIPT, 0)
        completed_count = status_counts.get(PurchaseOrder.STATUS_COMPLETED, 0)
        cancelled_count = status_counts.get(PurchaseOrder.STATUS_CANCELLED, 0)
        draft_count = status_counts.get(PurchaseOrder.STATUS_DRAFT, 0)
        approval_count = status_counts.get(PurchaseOrder.STATUS_APPROVAL, 0)

        # Pending Acknowledgements
        pending_ack_count = qs.filter(
            status=PurchaseOrder.STATUS_ISSUED, acknowledged_at__isnull=True
        ).count()

        # Active commitments value (ISSUED, ACKNOWLEDGED, PARTIAL_RECEIPT)
        active_commitments_data = qs.filter(
            status__in=[
                PurchaseOrder.STATUS_ISSUED,
                PurchaseOrder.STATUS_ACKNOWLEDGED,
                PurchaseOrder.STATUS_PARTIAL_RECEIPT,
            ]
        ).aggregate(total=Sum("total_amount"))
        active_commitments_value = float(active_commitments_data["total"] or Decimal("0.00"))

        # Amended orders count
        amended_orders_count = qs.filter(amendments__isnull=False).distinct().count()

        return Response(
            {
                "total_pos": total_pos,
                "total_po_value": total_po_value,
                "active_commitments_value": active_commitments_value,
                "issued_count": issued_count,
                "acknowledged_count": acknowledged_count,
                "pending_acknowledgement_count": pending_ack_count,
                "partial_receipt_count": partial_receipt_count,
                "completed_count": completed_count,
                "cancelled_count": cancelled_count,
                "draft_count": draft_count,
                "approval_count": approval_count,
                "has_amendments_count": amended_orders_count,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="governance-cancel",
        permission_classes=[IsAuthenticated, IsProcurementManager],
    )
    def governance_cancel(self, request, pk=None):
        """
        POST /api/v1/purchase-orders/<uuid:pk>/governance-cancel/
        Manager governance action to cancel a PO and release remaining budget commitment.
        """
        po = self.get_object()
        reason = str(request.data.get("reason", request.data.get("justification", ""))).strip()

        if not reason:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Cancellation justification reason is mandatory.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            updated_po = cancel_purchase_order_governance_service(
                po=po, actor=request.user, reason=reason
            )
            serializer = self.get_serializer(updated_po)
            return Response(
                {
                    "message": f"Purchase Order {po.po_number} successfully cancelled. Financial commitments released.",
                    "purchase_order": serializer.data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return self._po_service_error_response(e)

    def perform_update(self, serializer):
        instance = self.get_object()
        if instance.status != PurchaseOrder.STATUS_DRAFT:
            raise serializers.ValidationError(
                {
                    "status": [
                        f"Purchase orders in '{instance.status}' status cannot be edited directly. Use /amend/ to propose changes."
                    ]
                }
            )
        serializer.save()

    def perform_destroy(self, instance):
        if instance.status != PurchaseOrder.STATUS_DRAFT:
            raise serializers.ValidationError(
                {
                    "status": [
                        f"Purchase orders in '{instance.status}' status cannot be deleted. Use /governance-cancel/ to cancel."
                    ]
                }
            )
        instance.delete()

    @action(detail=False, methods=["post"], url_path="generate-from-award")
    def generate_from_award(self, request):
        """
        POST /api/v1/purchase-orders/generate-from-award/
        Body: {"event_id": "<uuid>", "cost_center_id": "<uuid>"} (cost center optional
        when the sourcing event is linked to a requisition).
        Creates a DRAFT purchase order from the approved award decision.
        """
        from apps.sourcing import services as sourcing_services

        event_id = (
            request.data.get("event_id")
            or request.data.get("sourcing_event_id")
            or request.data.get("sourcing_event")
        )
        if not event_id:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "event_id is required.",
                        "details": {"event_id": ["This field is required."]},
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        event = get_object_or_404(SourcingEvent, pk=event_id)
        cost_center = None
        cost_center_id = request.data.get("cost_center_id")
        if cost_center_id:
            cost_center = get_object_or_404(CostCenter, pk=cost_center_id)
        try:
            po = sourcing_services.generate_po_from_award_service(
                event=event, user=request.user, cost_center=cost_center
            )
        except ValidationError as e:
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": msg[0] if isinstance(msg, list) else str(e),
                        "details": msg,
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(po).data, status=status.HTTP_201_CREATED)

    def _po_service_error_response(self, e):
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied

        if isinstance(e, (DjangoPermissionDenied, DRFPermissionDenied)):
            return Response(
                {
                    "error": {
                        "code": "PERMISSION_DENIED",
                        "message": str(e),
                        "details": [str(e)],
                    }
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if isinstance(e, ValidationError):
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            first_msg = msg[0] if isinstance(msg, list) else str(e)
            if "permission denied" in first_msg.lower():
                return Response(
                    {
                        "error": {
                            "code": "PERMISSION_DENIED",
                            "message": first_msg,
                            "details": msg,
                        }
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": first_msg,
                        "details": msg,
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        raise e

    def _run_lifecycle_action(self, fn, *args, **kwargs):
        try:
            po = fn(*args, **kwargs)
        except Exception as e:
            return self._po_service_error_response(e)
        return Response(self.get_serializer(po).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="submit")
    def submit(self, request, pk=None):
        """DRAFT -> PENDING_APPROVAL. Notifies procurement managers."""
        po = self.get_object()
        return self._run_lifecycle_action(
            submit_purchase_order_for_approval_service, po=po, actor=request.user
        )

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        """PENDING_APPROVAL -> APPROVED. Enforces separation of duties."""
        po = self.get_object()
        comments = str(request.data.get("comments", "")).strip()
        return self._run_lifecycle_action(
            approve_purchase_order_service, po=po, approver=request.user, comments=comments
        )

    @action(detail=True, methods=["post"], url_path="issue")
    def issue(self, request, pk=None):
        """APPROVED -> ISSUED. Notifies the vendor and requester."""
        # DEF-009: Standardize lookup through get_object() and enforce invalid transition check (HTTP 400 on DRAFT)
        po = self.get_object()
        if po.status != PurchaseOrder.STATUS_APPROVED:
            return Response(
                {
                    "error": {
                        "code": "INVALID_TRANSITION",
                        "message": f"Cannot issue PO in status '{po.status}'. Must be APPROVED.",
                        "details": {
                            "status": [
                                f"Cannot issue PO in status '{po.status}'. Must be APPROVED."
                            ]
                        },
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._run_lifecycle_action(issue_purchase_order_service, po=po, actor=request.user)

    @action(detail=True, methods=["post"], url_path="request-changes")
    def request_changes(self, request, pk=None):
        """PENDING_APPROVAL -> DRAFT with a mandatory reviewer note."""
        po = self.get_object()
        note = str(request.data.get("note", request.data.get("reason", ""))).strip()
        return self._run_lifecycle_action(
            request_changes_purchase_order_service,
            po=po,
            reviewer=request.user,
            note=note,
        )

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        """PENDING_APPROVAL -> DRAFT with a mandatory rejection reason."""
        po = self.get_object()
        reason = str(request.data.get("reason", "")).strip()
        return self._run_lifecycle_action(
            reject_purchase_order_service, po=po, approver=request.user, reason=reason
        )

    @action(detail=True, methods=["post"], url_path="vendor-reject")
    def vendor_reject(self, request, pk=None):
        """Vendor rejects an ISSUED purchase order with a mandatory reason."""
        po = PurchaseOrder.objects.filter(pk=pk).first()
        if not po:
            return Response(
                {"error": {"code": "NOT_FOUND", "message": f"Purchase Order '{pk}' not found."}},
                status=status.HTTP_404_NOT_FOUND,
            )
        is_vendor = (
            getattr(request.user, "is_vendor", False)
            or getattr(request.user, "role_code", None) == Role.VENDOR_USER
        )
        if not is_vendor and not request.user.is_superuser:
            return Response(
                {
                    "error": {
                        "code": "PERMISSION_DENIED",
                        "message": "Only the assigned vendor user can reject this purchase order.",
                    }
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if is_vendor:
            user_vendor_id = getattr(request.user, "vendor_id", None)
            if (
                not user_vendor_id or user_vendor_id != po.vendor_id
            ) and not request.user.is_superuser:
                return Response(
                    {
                        "error": {
                            "code": "PERMISSION_DENIED",
                            "message": "You can only reject purchase orders issued to your vendor.",
                        }
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            if po.status != PurchaseOrder.STATUS_ISSUED and not request.user.is_superuser:
                return Response(
                    {
                        "error": {
                            "code": "PERMISSION_DENIED",
                            "message": f"Cannot reject Purchase Order in status '{po.status}'. PO must be in ISSUED status.",
                        }
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Rejection reason is mandatory.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._run_lifecycle_action(
            vendor_reject_purchase_order_service,
            po=po,
            vendor_user=request.user,
            reason=reason,
        )

    @action(detail=True, methods=["post"], url_path="acknowledge")
    def acknowledge(self, request, pk=None):
        po = PurchaseOrder.objects.filter(pk=pk).first()
        if not po:
            return Response(
                {"error": {"code": "NOT_FOUND", "message": f"Purchase Order '{pk}' not found."}},
                status=status.HTTP_404_NOT_FOUND,
            )
        is_vendor = (
            getattr(request.user, "is_vendor", False)
            or getattr(request.user, "role_code", None) == Role.VENDOR_USER
        )
        if not is_vendor and not request.user.is_superuser:
            return Response(
                {
                    "error": {
                        "code": "PERMISSION_DENIED",
                        "message": "Only the assigned vendor user can acknowledge this purchase order.",
                    }
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if is_vendor:
            user_vendor_id = getattr(request.user, "vendor_id", None)
            if (
                not user_vendor_id or user_vendor_id != po.vendor_id
            ) and not request.user.is_superuser:
                return Response(
                    {
                        "error": {
                            "code": "PERMISSION_DENIED",
                            "message": "You can only acknowledge purchase orders issued to your vendor.",
                        }
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            if po.status != PurchaseOrder.STATUS_ISSUED and not request.user.is_superuser:
                return Response(
                    {
                        "error": {
                            "code": "PERMISSION_DENIED",
                            "message": f"Cannot acknowledge Purchase Order in status '{po.status}'. PO must be in ISSUED status.",
                        }
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
        notes = request.data.get("acknowledgement_notes", request.data.get("notes", ""))
        try:
            updated_po = acknowledge_purchase_order_service(
                po=po, vendor_user=request.user, acknowledgement_notes=notes
            )
            return Response(self.get_serializer(updated_po).data, status=status.HTTP_200_OK)
        except Exception as e:
            return self._po_service_error_response(e)

    @action(detail=True, methods=["post"], url_path="amend")
    def amend(self, request, pk=None):
        po = self.get_object()
        if po.status in [
            PurchaseOrder.STATUS_CANCELLED,
            PurchaseOrder.STATUS_COMPLETED,
            PurchaseOrder.STATUS_DRAFT,
        ]:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": f"Purchase orders in '{po.get_status_display()}' status cannot be amended.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Amendment justification reason is required.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_lines = request.data.get("lines") or request.data.get("line_items")
        if raw_lines and isinstance(raw_lines, list):
            for idx, line in enumerate(raw_lines):
                if not isinstance(line, dict):
                    return Response(
                        {
                            "error": {
                                "code": "VALIDATION_ERROR",
                                "message": f"Line {idx+1} must be an object.",
                            }
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if not line.get("item_description"):
                    return Response(
                        {
                            "error": {
                                "code": "VALIDATION_ERROR",
                                "message": f"Line {idx+1} is missing item_description.",
                            }
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                qty = line.get("quantity")
                price = line.get("unit_price")
                try:
                    from decimal import Decimal, InvalidOperation

                    d_qty = Decimal(str(qty))
                    d_price = Decimal(str(price))
                    if d_qty <= 0:
                        return Response(
                            {
                                "error": {
                                    "code": "VALIDATION_ERROR",
                                    "message": f"Line {idx+1} quantity must be greater than zero.",
                                }
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if d_price < 0:
                        return Response(
                            {
                                "error": {
                                    "code": "VALIDATION_ERROR",
                                    "message": f"Line {idx+1} unit price cannot be negative.",
                                }
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if d_price == 0:
                        return Response(
                            {
                                "error": {
                                    "code": "VALIDATION_ERROR",
                                    "message": f"Line {idx+1} unit price must be greater than zero.",
                                }
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                except (InvalidOperation, TypeError, ValueError):
                    return Response(
                        {
                            "error": {
                                "code": "VALIDATION_ERROR",
                                "message": f"Line {idx+1} has invalid quantity or unit price.",
                            }
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            lines = raw_lines
        else:
            lines = [
                {
                    "id": str(line.id),
                    "item_description": line.item_description,
                    "quantity": line.quantity,
                    "unit_price": line.unit_price,
                    "unit_of_measure": line.unit_of_measure,
                }
                for line in po.lines.all()
            ]
        try:
            amendment = request_po_amendment_service(
                po=po,
                reason=reason,
                updated_line_items=lines,
                requested_by_user=request.user,
            )
            po.refresh_from_db()
            return Response(
                {
                    "message": f"PO Amendment #{amendment.amendment_number} submitted and pending manager approval.",
                    "amendment": POAmendmentSerializer(amendment).data,
                    "purchase_order": self.get_serializer(po).data,
                    "version": po.version,
                    "amendments_count": po.amendments.count(),
                    "amendments": POAmendmentSerializer(po.amendments.all(), many=True).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return self._po_service_error_response(e)

    @action(detail=True, methods=["post"], url_path="approve-amendment")
    def approve_amendment(self, request, pk=None):
        po = self.get_object()
        amendment_id = request.data.get("amendment_id")
        if amendment_id:
            amendment = get_object_or_404(POAmendment, pk=amendment_id, po=po)
        else:
            amendment = po.amendments.filter(status=POAmendment.STATUS_PENDING).first()
            if not amendment:
                return Response(
                    {
                        "error": {
                            "code": "NOT_FOUND",
                            "message": "No pending amendment found for this purchase order.",
                        }
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

        comments = request.data.get("comments", "")
        try:
            updated_po = approve_po_amendment_service(
                amendment=amendment,
                approver=request.user,
                comments=comments,
            )
            return Response(
                {
                    "message": f"PO Amendment #{amendment.amendment_number} approved successfully. Version updated to V{updated_po.version}.",
                    "purchase_order": self.get_serializer(updated_po).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return self._po_service_error_response(e)

    @action(detail=True, methods=["post"], url_path="reject-amendment")
    def reject_amendment(self, request, pk=None):
        po = self.get_object()
        amendment_id = request.data.get("amendment_id")
        if amendment_id:
            amendment = get_object_or_404(POAmendment, pk=amendment_id, po=po)
        else:
            amendment = po.amendments.filter(status=POAmendment.STATUS_PENDING).first()
            if not amendment:
                return Response(
                    {
                        "error": {
                            "code": "NOT_FOUND",
                            "message": "No pending amendment found for this purchase order.",
                        }
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

        reason = str(request.data.get("reason", "")).strip()
        if not reason:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Rejection reason is mandatory.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            updated_po = reject_po_amendment_service(
                amendment=amendment,
                rejector=request.user,
                reason=reason,
            )
            return Response(
                {
                    "message": f"PO Amendment #{amendment.amendment_number} rejected.",
                    "purchase_order": self.get_serializer(updated_po).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return self._po_service_error_response(e)


router = DefaultRouter()
router.register(r"", PurchaseOrderViewSet, basename="purchase-order")

urlpatterns = router.urls
