from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Q
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import filters, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from apps.accounts.models import Role
from apps.orders.models import PurchaseOrder
from apps.orders.selectors import scope_purchase_orders_queryset
from apps.vendors.models import Vendor
from apps.vendors.selectors import scope_vendors_queryset

from .models import InvoiceLine, MatchException, SupplierInvoice
from .selectors import scope_invoices_queryset
from .services import (
    create_supplier_invoice_service,
    mark_invoice_paid_service,
    resolve_match_exception_service,
    run_3_way_match_service,
)


class CanManageSupplierInvoice(BasePermission):
    """
    Enforces RBAC on supplier invoices:
    - Safe methods (GET, HEAD, OPTIONS): Authenticated users (vendor-scoped).
    - Auditors: Strictly read-only (SAFE_METHODS).
    - Vendors: Cannot pay invoices or resolve exceptions.
    - Payment: Restricted to FINANCE_AP and SUPER_ADMIN.
    - Write/Create: FINANCE_AP, SUPER_ADMIN (internal), VENDOR_USER (vendor-scoped PO).
    - Requester, Dept Approver, Legal Mgr: Strictly blocked (HTTP 403).
    - Default deny for all other roles.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False

        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        is_vendor = getattr(request.user, "is_vendor", False) or role_code in [
            Role.VENDOR_USER,
            "VENDOR_USER",
        ]

        # Vendors cannot pay, run match, create line-item invoices via internal endpoint, or modify match exceptions
        if is_vendor:
            basename = getattr(view, "basename", "") or ""
            action = getattr(view, "action", "") or ""
            view_name = view.__class__.__name__
            if action in ["resolve", "pay_invoice", "pay", "run_match", "run_3_way_match"]:
                return False
            if (
                "exception" in basename or "exception" in action or "MatchException" in view_name
            ) and request.method not in SAFE_METHODS:
                return False
            if action == "create_invoice":
                return False
            if request.method in SAFE_METHODS:
                return True
            if request.method == "POST" and (
                action in ["create", None, ""] or "SupplierInvoice" in view_name
            ):
                return True
            return False

        # Superuser has full access
        if request.user.is_superuser:
            return True

        # Roles with no invoice access in the RBAC matrix (Requester, Dept Approver, Legal Mgr)
        if role_code in [
            Role.REQUESTER,
            Role.DEPT_APPROVER,
            Role.LEGAL_MGR,
            "REQUESTER",
            "DEPT_APPROVER",
            "LEGAL_MGR",
        ]:
            return False

        # Specific restricted actions
        if getattr(view, "action", None) in ["pay_invoice", "pay", "resolve_exception", "resolve"]:
            return role_code in [Role.SUPER_ADMIN, Role.FINANCE_AP, "SUPER_ADMIN", "FINANCE_AP"]

        if getattr(view, "action", None) in ["run_match", "run_3_way_match"]:
            return role_code in [Role.SUPER_ADMIN, Role.FINANCE_AP, "SUPER_ADMIN", "FINANCE_AP"]

        # Procurement Executives and Procurement Managers have read-only access to invoices
        # and match exceptions per docs/rbac_matrix.md (DEF-RBAC-D04).
        if role_code in [
            Role.PROC_EXEC,
            Role.PROC_MGR,
            "PROC_EXEC",
            "PROC_MGR",
        ]:
            return request.method in SAFE_METHODS

        # Internal read-only roles on invoices per RBAC matrix (Stores Receiver, Auditor)
        if role_code in [
            Role.STORES_RECEIVER,
            Role.AUDITOR,
            "STORES_RECEIVER",
            "AUDITOR",
        ]:
            return request.method in SAFE_METHODS

        # Finance AP and Super Admin roles have full access
        if role_code in [Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]:
            return True

        # Default deny for any unassigned or unrecognized roles
        return False

    def has_object_permission(self, request, view, obj):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.user.is_superuser:
            return True

        target_inv = obj.invoice if isinstance(obj, MatchException) else obj
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        is_vendor = getattr(request.user, "is_vendor", False) or role_code in [
            Role.VENDOR_USER,
            "VENDOR_USER",
        ]

        if is_vendor:
            # Vendor can only view their own vendor invoices
            if getattr(target_inv, "vendor_id", None) != getattr(request.user, "vendor_id", None):
                return False
            return request.method in SAFE_METHODS

        if (
            isinstance(target_inv, SupplierInvoice)
            and not scope_invoices_queryset(
                SupplierInvoice.objects.filter(pk=target_inv.pk), request.user
            ).exists()
        ):
            return False

        if role_code in [
            Role.REQUESTER,
            Role.DEPT_APPROVER,
            Role.LEGAL_MGR,
            "REQUESTER",
            "DEPT_APPROVER",
            "LEGAL_MGR",
        ]:
            return False

        if role_code in [
            Role.PROC_EXEC,
            Role.PROC_MGR,
            "PROC_EXEC",
            "PROC_MGR",
        ]:
            return request.method in SAFE_METHODS

        if role_code in [
            Role.STORES_RECEIVER,
            Role.AUDITOR,
            "STORES_RECEIVER",
            "AUDITOR",
        ]:
            return request.method in SAFE_METHODS

        if role_code in [Role.FINANCE_AP, Role.SUPER_ADMIN, "FINANCE_AP", "SUPER_ADMIN"]:
            return True

        return False


class InvoiceLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceLine
        fields = "__all__"

    def validate_quantity(self, value):
        if value <= Decimal("0.00"):
            raise serializers.ValidationError(
                "Total Quantity Billed must be greater than zero. The count cannot be less than zero or negative."
            )
        return value

    def validate_unit_price(self, value):
        if value <= Decimal("0.00"):
            raise serializers.ValidationError("Unit price must be greater than zero.")
        return value


class MatchExceptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = MatchException
        fields = "__all__"
        read_only_fields = [
            "status",
            "resolved_by",
            "resolution_notes",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        request = self.context.get("request") if hasattr(self, "context") else None
        user = getattr(request, "user", None)
        invoice = attrs.get("invoice", getattr(self.instance, "invoice", None))
        if (
            user
            and user.is_authenticated
            and invoice is not None
            and not scope_invoices_queryset(
                SupplierInvoice.objects.filter(pk=invoice.pk), user
            ).exists()
        ):
            raise serializers.ValidationError(
                {"invoice": ["Invoice not found within your organization scope."]}
            )
        return attrs

    def create(self, validated_data):
        validated_data["status"] = MatchException.STATUS_OPEN
        return super().create(validated_data)


class SupplierInvoiceSerializer(serializers.ModelSerializer):
    lines = InvoiceLineSerializer(many=True, read_only=True)
    exceptions = MatchExceptionSerializer(many=True, read_only=True)
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)

    class Meta:
        model = SupplierInvoice
        fields = "__all__"
        read_only_fields = ["status", "created_at", "updated_at"]

    def validate(self, attrs):
        if self.instance and self.instance.status in [
            SupplierInvoice.STATUS_PAID,
            SupplierInvoice.STATUS_READY_FOR_PAYMENT,
            SupplierInvoice.STATUS_APPROVAL,
        ]:
            raise serializers.ValidationError(
                {"status": [f"Invoices in '{self.instance.status}' status cannot be edited."]}
            )
        vendor = attrs.get("vendor", getattr(self.instance, "vendor", None))
        po = attrs.get("po", getattr(self.instance, "po", None))
        request = self.context.get("request") if hasattr(self, "context") else None
        req_user = getattr(request, "user", None)
        if req_user and req_user.is_authenticated and not getattr(req_user, "is_superuser", False):
            req_role = getattr(req_user, "role_code", None) or (
                req_user.role.code if getattr(req_user, "role", None) else None
            )
            if getattr(req_user, "is_vendor", False) or req_role == Role.VENDOR_USER:
                req_vendor_id = getattr(req_user, "vendor_id", None)
                if vendor and vendor.id != req_vendor_id:
                    raise serializers.ValidationError(
                        {"vendor": ["Vendor users may only submit invoices for their own vendor."]}
                    )
                if po and po.vendor_id != req_vendor_id:
                    raise serializers.ValidationError(
                        {"po": ["Purchase Order does not belong to your vendor."]}
                    )
            else:
                if (
                    vendor
                    and not scope_vendors_queryset(
                        Vendor.objects.filter(pk=vendor.pk), req_user
                    ).exists()
                ):
                    raise serializers.ValidationError(
                        {"vendor": ["Vendor is outside your organization scope."]}
                    )
                if (
                    po
                    and not scope_purchase_orders_queryset(
                        PurchaseOrder.objects.filter(pk=po.pk), req_user
                    ).exists()
                ):
                    raise serializers.ValidationError(
                        {"po": ["Purchase Order is outside your organization scope."]}
                    )
        if po:
            if po.status not in [
                PurchaseOrder.STATUS_ISSUED,
                PurchaseOrder.STATUS_ACKNOWLEDGED,
                PurchaseOrder.STATUS_PARTIAL_RECEIPT,
                PurchaseOrder.STATUS_COMPLETED,
            ]:
                raise serializers.ValidationError(
                    {
                        "po": [
                            f"Cannot create invoice against PO in status '{po.status}'. Invoices require an issued purchase order."
                        ]
                    }
                )
        if not vendor and po:
            vendor = po.vendor
        if not vendor and hasattr(self, "context") and "request" in self.context:
            req_user = self.context["request"].user
            if getattr(req_user, "vendor", None):
                vendor = req_user.vendor

        if vendor and getattr(vendor, "status", None) != "ACTIVE":
            raise serializers.ValidationError(
                {
                    "vendor": [
                        f"Cannot create invoice: Vendor '{vendor.legal_name}' is in status '{vendor.status}'. Vendor must be ACTIVE."
                    ]
                }
            )

        invoice_number = attrs.get("invoice_number", getattr(self.instance, "invoice_number", None))
        if invoice_number:
            clean_inv_num = str(invoice_number).strip()
            attrs["invoice_number"] = clean_inv_num
            if vendor:
                qs = SupplierInvoice.objects.filter(
                    vendor=vendor, invoice_number__iexact=clean_inv_num
                )
                if self.instance:
                    qs = qs.exclude(pk=self.instance.pk)
                if qs.exists():
                    raise serializers.ValidationError(
                        {
                            "invoice_number": [
                                f"Duplicate invoice detected: Invoice '{clean_inv_num}' already exists for vendor '{vendor.legal_name}'."
                            ]
                        }
                    )

        po = attrs.get("po", getattr(self.instance, "po", None))
        if po and vendor and po.vendor_id != vendor.id:
            raise serializers.ValidationError(
                {
                    "po": [
                        f"Purchase Order {po.po_number} does not belong to vendor '{vendor.legal_name}'."
                    ]
                }
            )

        subtotal = attrs.get("subtotal", getattr(self.instance, "subtotal", None))
        tax_amount = attrs.get("tax_amount", getattr(self.instance, "tax_amount", Decimal("0.00")))
        if tax_amount is None:
            tax_amount = Decimal("0.00")
        total_amount = attrs.get("total_amount", getattr(self.instance, "total_amount", None))
        if subtotal is not None and subtotal < Decimal("0.00"):
            raise serializers.ValidationError({"subtotal": ["Subtotal cannot be negative."]})
        if tax_amount is not None and tax_amount < Decimal("0.00"):
            raise serializers.ValidationError({"tax_amount": ["Tax amount cannot be negative."]})
        if total_amount is not None and total_amount < Decimal("0.00"):
            raise serializers.ValidationError(
                {"total_amount": ["Total amount cannot be negative."]}
            )
        if subtotal is not None and total_amount is not None:
            expected_total = subtotal + tax_amount
            if abs(total_amount - expected_total) > Decimal("0.01"):
                raise serializers.ValidationError(
                    {
                        "total_amount": [
                            f"Total amount ({total_amount}) must equal subtotal ({subtotal}) plus tax ({tax_amount}) = {expected_total}."
                        ]
                    }
                )
            if po and total_amount:
                from django.db.models import Sum

                prior_inv_qs = SupplierInvoice.objects.filter(po=po).exclude(
                    status=SupplierInvoice.STATUS_REJECTED
                )
                if self.instance:
                    prior_inv_qs = prior_inv_qs.exclude(pk=self.instance.pk)
                prior_sum = prior_inv_qs.aggregate(s=Sum("total_amount"))["s"] or Decimal("0.00")
                if prior_sum + total_amount > po.total_amount:
                    raise serializers.ValidationError(
                        {
                            "total_amount": [
                                f"Cumulative invoiced amount (${prior_sum + total_amount:,.2f}) would exceed Purchase Order total (${po.total_amount:,.2f})."
                            ]
                        }
                    )

        invoice_date = attrs.get("invoice_date", getattr(self.instance, "invoice_date", None))
        due_date = attrs.get("due_date", getattr(self.instance, "due_date", None))
        if invoice_date and due_date and due_date < invoice_date:
            raise serializers.ValidationError(
                {"due_date": ["Due date cannot be before invoice date."]}
            )

        return attrs


class InvoiceLineItemPayloadSerializer(serializers.Serializer):
    description = serializers.CharField(required=False, default="", allow_blank=True)
    quantity = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    unit_price = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01")
    )
    po_line_id = serializers.CharField(required=False, allow_null=True)


class InvoiceCreatePayloadSerializer(serializers.Serializer):
    vendor_id = serializers.CharField(required=True, help_text="ID of the vendor")
    po_id = serializers.CharField(required=True, help_text="ID of the purchase order")
    invoice_number = serializers.CharField(required=True, max_length=100)
    invoice_date = serializers.DateField(required=True)
    due_date = serializers.DateField(required=False, allow_null=True)
    line_items = InvoiceLineItemPayloadSerializer(many=True, required=True)
    notes = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        invoice_date = attrs.get("invoice_date")
        due_date = attrs.get("due_date")
        if invoice_date and due_date and due_date < invoice_date:
            raise serializers.ValidationError(
                {"due_date": ["Due date cannot be earlier than invoice date."]}
            )
        return attrs


class SupplierInvoiceViewSet(viewsets.ModelViewSet):
    queryset = (
        SupplierInvoice.objects.select_related("vendor", "po")
        .prefetch_related("lines", "exceptions")
        .order_by("-created_at", "-id")
    )
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["invoice_number", "vendor__legal_name", "po__po_number"]
    serializer_class = SupplierInvoiceSerializer
    permission_classes = [IsAuthenticated, CanManageSupplierInvoice]

    def get_queryset(self):
        user = self.request.user
        qs = scope_invoices_queryset(self.queryset, user)

        status_param = self.request.query_params.get("status", "").strip().upper()
        if status_param:
            valid_statuses = [choice[0] for choice in SupplierInvoice.STATUS_CHOICES]
            if status_param not in valid_statuses:
                raise serializers.ValidationError(
                    {
                        "status": [
                            f"Invalid status '{status_param}'. Valid choices are: {', '.join(valid_statuses)}"
                        ]
                    }
                )
            qs = qs.filter(status=status_param)

        po_param = self.request.query_params.get("po")
        if po_param:
            qs = qs.filter(po_id=po_param)

        return qs

    def perform_update(self, serializer):
        instance = self.get_object()
        if instance.status in [
            SupplierInvoice.STATUS_PAID,
            SupplierInvoice.STATUS_READY_FOR_PAYMENT,
            SupplierInvoice.STATUS_APPROVAL,
        ]:
            raise serializers.ValidationError(
                {"status": [f"Invoices in '{instance.status}' status cannot be edited."]}
            )
        serializer.save()

    @extend_schema(
        summary="Delete supplier invoice (blocked — immutable AP history)",
        description=(
            "Hard deletion of captured supplier invoices is disallowed across all lifecycle states "
            "(including RECEIVED and EXCEPTION) to preserve financial audit trail (ASSUMP-039). "
            "Permitted roles (FINANCE_AP, SUPER_ADMIN) receive HTTP 400 INVALID_STATE and must "
            "use the reject or correction workflow instead; unauthorized roles receive HTTP 403."
        ),
        responses={
            400: OpenApiResponse(
                description=(
                    "INVALID_STATE — captured invoices (including EXCEPTION, RECEIVED, READY_FOR_PAYMENT, "
                    "and PAID) cannot be deleted; use the reject or correction workflow instead."
                )
            ),
            403: OpenApiResponse(description="Permission denied."),
            404: OpenApiResponse(description="Invoice not found."),
        },
    )
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        message = (
            f"Invoices in '{instance.status}' status cannot be deleted. "
            "Use the reject or correction workflow instead."
        )
        return Response(
            {
                "error": {
                    "code": "INVALID_STATE",
                    "message": message,
                    "details": {"status": [message]},
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    def perform_destroy(self, instance):
        raise serializers.ValidationError(
            {
                "status": [
                    f"Invoices in '{instance.status}' status cannot be deleted. "
                    "Use the reject or correction workflow instead."
                ]
            }
        )

    @extend_schema(
        request=InvoiceCreatePayloadSerializer,
        responses={201: SupplierInvoiceSerializer},
        summary="Create supplier invoice",
        description="Create a new supplier invoice against a purchase order with line items.",
    )
    @action(detail=False, methods=["post"], url_path="create-invoice")
    def create_invoice(self, request):
        if not isinstance(request.data, dict):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Request body must be a JSON object.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        vendor_id = request.data.get("vendor_id")
        po_id = request.data.get("po_id")
        invoice_number = request.data.get("invoice_number")
        invoice_date = request.data.get("invoice_date")
        due_date = request.data.get("due_date")
        line_items = request.data.get("line_items", [])
        notes = request.data.get("notes", "")

        if not vendor_id or not po_id or not invoice_number or not invoice_date:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "vendor_id, po_id, invoice_number, and invoice_date are required.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if due_date and invoice_date:
            try:
                import datetime

                inv_d = datetime.date.fromisoformat(str(invoice_date).split("T")[0])
                due_d = datetime.date.fromisoformat(str(due_date).split("T")[0])
                if due_d < inv_d:
                    return Response(
                        {
                            "error": {
                                "code": "VALIDATION_ERROR",
                                "message": "Invoice due date cannot be earlier than invoice date.",
                                "details": {
                                    "due_date": [
                                        "Invoice due date cannot be earlier than invoice date."
                                    ]
                                },
                            }
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except (ValueError, TypeError):
                pass

        if not isinstance(line_items, list) or not all(isinstance(i, dict) for i in line_items):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "line_items must be a list of JSON objects.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        scoped_vendors = scope_vendors_queryset(Vendor.objects.all(), request.user)
        user_role = getattr(request.user, "role_code", None) or (
            request.user.role.code if getattr(request.user, "role", None) else None
        )
        if getattr(request.user, "is_vendor", False) or user_role == Role.VENDOR_USER:
            scoped_vendors = scoped_vendors.filter(pk=getattr(request.user, "vendor_id", None))
        try:
            vendor = scoped_vendors.get(pk=vendor_id)
        except (Vendor.DoesNotExist, ValueError, ValidationError):
            return Response(
                {"error": {"code": "NOT_FOUND", "message": f"Vendor '{vendor_id}' not found."}},
                status=status.HTTP_404_NOT_FOUND,
            )

        scoped_pos = scope_purchase_orders_queryset(PurchaseOrder.objects.all(), request.user)
        scoped_org = (
            None
            if getattr(request.user, "is_superuser", False)
            else getattr(request.user, "effective_organization", None)
        )
        if scoped_org:
            scoped_pos = scoped_pos.filter(
                Q(cost_center__department__organization=scoped_org)
                | Q(requisition__department__organization=scoped_org)
                | Q(vendor__organization=scoped_org)
                | Q(cost_center__isnull=True, requisition__isnull=True, vendor=vendor)
            )
        try:
            po = scoped_pos.get(pk=po_id)
        except (PurchaseOrder.DoesNotExist, ValueError, ValidationError):
            return Response(
                {"error": {"code": "NOT_FOUND", "message": f"Purchase Order '{po_id}' not found."}},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            invoice = create_supplier_invoice_service(
                vendor=vendor,
                po=po,
                invoice_number=invoice_number,
                invoice_date=invoice_date,
                due_date=due_date,
                line_items=line_items,
                notes=notes,
                created_by_user=request.user,
            )
            return Response(SupplierInvoiceSerializer(invoice).data, status=status.HTTP_201_CREATED)
        except (ValidationError, ValueError) as e:
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": msg[0] if isinstance(msg, list) else str(e),
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="run-match")
    def run_match(self, request, pk=None):
        invoice = self.get_object()
        if invoice.status == SupplierInvoice.STATUS_PAID:
            raise serializers.ValidationError(
                {
                    "status": "Cannot re-run 3-way matching: Paid invoices are immutable and cannot be re-matched."
                }
            )
        if invoice.status in [
            SupplierInvoice.STATUS_PAID,
            SupplierInvoice.STATUS_READY_FOR_PAYMENT,
        ]:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": f"Cannot re-run 3-way matching on invoice in '{invoice.status}' status.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            updated_invoice, exceptions = run_3_way_match_service(
                invoice=invoice, user=request.user
            )
            return Response(
                {
                    "invoice": SupplierInvoiceSerializer(updated_invoice).data,
                    "exceptions_count": len(exceptions),
                },
                status=status.HTTP_200_OK,
            )
        except ValidationError as e:
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            first_msg = msg[0] if isinstance(msg, list) else str(e)
            if "permission denied" in first_msg.lower():
                return Response(
                    {"error": {"code": "PERMISSION_DENIED", "message": first_msg}},
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": first_msg,
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="pay")
    def pay_invoice(self, request, pk=None):
        try:
            data = request.data
        except Exception as parse_err:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Malformed JSON payload in request body.",
                        "details": str(parse_err),
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        invoice = self.get_object()
        payment_reference = data.get("payment_reference") if isinstance(data, dict) else None
        payment_method = (
            data.get("payment_method", "ACH_TRANSFER") if isinstance(data, dict) else "ACH_TRANSFER"
        )
        payment_date = data.get("payment_date") if isinstance(data, dict) else None
        try:
            paid_invoice = mark_invoice_paid_service(
                invoice=invoice,
                user=request.user,
                payment_reference=payment_reference,
                payment_method=payment_method,
                payment_date=payment_date,
            )
            return Response(SupplierInvoiceSerializer(paid_invoice).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            first_msg = msg[0] if isinstance(msg, list) else str(e)
            if "permission denied" in first_msg.lower():
                return Response(
                    {"error": {"code": "PERMISSION_DENIED", "message": first_msg}},
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": first_msg,
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


class MatchExceptionViewSet(viewsets.ModelViewSet):
    queryset = (
        MatchException.objects.select_related("invoice", "resolved_by")
        .all()
        .order_by("-created_at", "-id")
    )
    serializer_class = MatchExceptionSerializer
    permission_classes = [IsAuthenticated, CanManageSupplierInvoice]
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]
    search_fields = ["invoice__invoice_number", "exception_type", "status"]

    def perform_create(self, serializer):
        serializer.save(status=MatchException.STATUS_OPEN)

    def perform_update(self, serializer):
        instance = self.get_object()
        if instance.status != MatchException.STATUS_OPEN:
            raise serializers.ValidationError(
                {"status": [f"Match exceptions in '{instance.status}' status cannot be edited."]}
            )
        target_invoice = serializer.validated_data.get("invoice")
        if target_invoice is not None and target_invoice.pk != instance.invoice_id:
            raise serializers.ValidationError(
                {"invoice": ["Invoice cannot be reassigned on an existing match exception."]}
            )
        previous_state = {
            "exception_type": instance.exception_type,
            "description": instance.description,
            "variance_amount": str(instance.variance_amount),
        }
        updated = serializer.save()
        new_state = {
            "exception_type": updated.exception_type,
            "description": updated.description,
            "variance_amount": str(updated.variance_amount),
        }
        if new_state != previous_state:
            from apps.audit.models import AuditLog

            AuditLog.objects.create(
                actor=self.request.user,
                action=AuditLog.ACTION_UPDATE,
                target_model="MatchException",
                target_object_id=str(updated.id),
                previous_state=previous_state,
                new_state=new_state,
            )

    def get_queryset(self):
        user = self.request.user
        qs = self.queryset
        if not user or not user.is_authenticated:
            return qs.none()
        qs = qs.filter(invoice__in=scope_invoices_queryset(SupplierInvoice.objects.all(), user))
        if (
            getattr(user, "is_vendor", False)
            or getattr(user, "role_code", None) == Role.VENDOR_USER
        ):
            if getattr(user, "vendor_id", None):
                return qs.filter(invoice__vendor_id=user.vendor_id)
            return qs.none()

        from django.db.models import Q

        from apps.organization.models import CostCenter, Department

        raw_dept = (
            self.request.query_params.get("dept")
            or self.request.query_params.get("department")
            or self.request.query_params.get("department_id")
            or ""
        ).strip()
        if raw_dept:
            dept_obj = None
            import uuid

            is_uuid = False
            try:
                uuid.UUID(str(raw_dept))
                is_uuid = True
            except (ValueError, AttributeError, TypeError):
                is_uuid = False

            if is_uuid:
                dept_obj = Department.objects.filter(id=raw_dept).first()
            if not dept_obj:
                dept_obj = Department.objects.filter(
                    Q(code__iexact=raw_dept) | Q(name__iexact=raw_dept)
                ).first()

            if dept_obj:
                qs = qs.filter(
                    Q(invoice__po__cost_center__department_id=dept_obj.id)
                    | Q(invoice__po__requisition__department_id=dept_obj.id)
                    | Q(invoice__po__requisition__cost_center__department_id=dept_obj.id)
                ).distinct()
            else:
                qs = qs.none()

        raw_cc = (
            self.request.query_params.get("cost_center")
            or self.request.query_params.get("cost_center_id")
            or self.request.query_params.get("cc")
            or ""
        ).strip()
        if raw_cc:
            cc_obj = None
            import uuid

            is_uuid = False
            try:
                uuid.UUID(str(raw_cc))
                is_uuid = True
            except (ValueError, AttributeError, TypeError):
                is_uuid = False

            if is_uuid:
                cc_obj = CostCenter.objects.filter(id=raw_cc).first()
            if not cc_obj:
                cc_obj = CostCenter.objects.filter(
                    Q(code__iexact=raw_cc) | Q(name__iexact=raw_cc)
                ).first()

            if cc_obj:
                qs = qs.filter(
                    Q(invoice__po__cost_center_id=cc_obj.id)
                    | Q(invoice__po__requisition__cost_center_id=cc_obj.id)
                ).distinct()
            else:
                qs = qs.none()

        status_param = self.request.query_params.get("status")
        if status_param:
            qs = qs.filter(status=status_param.upper())

        return qs.order_by("-created_at")

    @action(detail=True, methods=["post"], url_path="resolve")
    def resolve_exception(self, request, pk=None):
        exception = self.get_object()
        notes = str(request.data.get("resolution_notes", "")).strip()
        if not notes:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Resolution notes / justification are required to resolve a match exception.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        action_type = request.data.get("action", "RESOLVE")
        try:
            resolved = resolve_match_exception_service(
                match_exception=exception,
                resolved_by_user=request.user,
                resolution_notes=notes,
                action=action_type,
            )
            return Response(MatchExceptionSerializer(resolved).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            first_msg = msg[0] if isinstance(msg, list) else str(e)
            if "permission denied" in first_msg.lower():
                return Response(
                    {"error": {"code": "PERMISSION_DENIED", "message": first_msg}},
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": first_msg,
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


router = DefaultRouter()
router.register(r"exceptions", MatchExceptionViewSet, basename="match-exception")
router.register(r"", SupplierInvoiceViewSet, basename="invoice")

urlpatterns = router.urls
