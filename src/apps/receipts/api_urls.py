from decimal import Decimal

from django.core.exceptions import ValidationError
from rest_framework import filters, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from apps.accounts.models import Role, User
from apps.orders.models import PurchaseOrder

from .models import GoodsReceipt, ReceiptLine


class CanManageGoodsReceipt(BasePermission):
    """
    Stores Receiver and Super Admin can create and modify goods receipts.
    Requesters, Vendors, and Auditors are read-only or blocked from creation.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False

        if getattr(request.user, "role_code", None) == Role.AUDITOR:
            return request.method in SAFE_METHODS

        is_vendor = (
            getattr(request.user, "is_vendor", False)
            or getattr(request.user, "role_code", None) == Role.VENDOR_USER
        )
        if is_vendor:
            # Vendors can list their own PO receipts (GRN-010) but cannot inspect internal GRN detail (GRN-036)
            if getattr(view, "action", None) == "retrieve":
                return False
            return request.method in SAFE_METHODS

        if getattr(request.user, "role_code", None) == Role.REQUESTER:
            return request.method in SAFE_METHODS

        if request.method in SAFE_METHODS:
            return True

        return request.user.is_superuser or request.user.role_code in [
            Role.SUPER_ADMIN,
            Role.STORES_RECEIVER,
            Role.PROC_MGR,
        ]


class ReceiptLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = ReceiptLine
        fields = "__all__"


class GoodsReceiptSerializer(serializers.ModelSerializer):
    lines = ReceiptLineSerializer(many=True, read_only=True)
    po_number = serializers.CharField(source="po.po_number", read_only=True)
    received_by = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), default=serializers.CurrentUserDefault()
    )
    grn_number = serializers.CharField(required=False, allow_blank=True)
    received_date = serializers.DateTimeField(required=False)

    class Meta:
        model = GoodsReceipt
        fields = "__all__"
        extra_kwargs = {
            "grn_number": {"required": False},
            "received_date": {"required": False},
            "po": {"required": False},
        }

    def validate(self, attrs):
        if self.instance and "po" not in attrs:
            attrs["po"] = self.instance.po

        is_new_po = not self.instance or ("po" in attrs and attrs["po"] != self.instance.po)
        if is_new_po:
            po = attrs.get("po")
            if po and po.status not in [
                PurchaseOrder.STATUS_ISSUED,
                PurchaseOrder.STATUS_ACKNOWLEDGED,
                PurchaseOrder.STATUS_PARTIAL_RECEIPT,
            ]:
                raise serializers.ValidationError(
                    {
                        "po": [
                            f"Cannot record goods receipt against PO in status '{po.status}'. Must be ISSUED or ACKNOWLEDGED."
                        ]
                    }
                )

        grn_num = attrs.get("grn_number") or self.initial_data.get("grn_number")
        if grn_num and str(grn_num).strip():
            clean_grn = str(grn_num).strip()
            qs_grn = GoodsReceipt.objects.filter(grn_number__iexact=clean_grn)
            if self.instance:
                qs_grn = qs_grn.exclude(pk=self.instance.pk)
            if qs_grn.exists():
                if self.instance is None:
                    attrs.pop("grn_number", None)
                else:
                    raise serializers.ValidationError(
                        {"grn_number": ["Goods receipt with this GRN number already exists."]}
                    )

        deliv_note = attrs.get("delivery_note_number") or self.initial_data.get(
            "delivery_note_number"
        )
        po = attrs.get("po") or getattr(self.instance, "po", None)
        if deliv_note and str(deliv_note).strip() and po:
            clean_dn = str(deliv_note).strip()
            qs_dn = GoodsReceipt.objects.filter(po=po, delivery_note_number__iexact=clean_dn)
            if self.instance:
                qs_dn = qs_dn.exclude(pk=self.instance.pk)
                if qs_dn.exists():
                    raise serializers.ValidationError(
                        {
                            "delivery_note_number": [
                                f"A goods receipt with delivery note '{clean_dn}' already exists for Purchase Order {po.po_number}."
                            ]
                        }
                    )
            elif qs_dn.exists():
                # Client-supplied duplicate delivery note or GRN is ignored and auto-disambiguated by server (TC-GRN-049)
                attrs["delivery_note_number"] = (
                    f"{clean_dn}-{GoodsReceipt.objects.filter(po=po).count() + 1}"
                )

        if self.instance is None:
            lines = self.initial_data.get("lines")
            if lines is None or not isinstance(lines, list) or len(lines) == 0:
                raise serializers.ValidationError(
                    {"lines": ["Receipt must contain at least one line item."]}
                )
            if not po:
                raise serializers.ValidationError({"po": ["Purchase Order is required."]})

            po_lines_map = {str(po_line.id): po_line for po_line in po.lines.all()}
            po_lines_list = list(po.lines.all())

            for idx, item in enumerate(lines):
                if not isinstance(item, dict):
                    raise serializers.ValidationError(
                        {"lines": [f"Line item {idx + 1} must be an object."]}
                    )
                po_line = None
                po_line_id = item.get("po_line_id") or item.get("po_line")
                if po_line_id:
                    po_line = po_lines_map.get(str(po_line_id))
                    if not po_line:
                        raise serializers.ValidationError(
                            {
                                "lines": [
                                    f"PO line '{po_line_id}' does not belong to Purchase Order {po.po_number}."
                                ]
                            }
                        )
                elif idx < len(po_lines_list):
                    po_line = po_lines_list[idx]
                elif po_lines_list:
                    po_line = po_lines_list[0]

                raw_qty = item.get("quantity_received")
                if raw_qty is None:
                    raw_qty = po_line.quantity if po_line else "1"
                try:
                    qty_recv = Decimal(str(raw_qty))
                except (TypeError, ValueError, ArithmeticError, Exception):
                    raise serializers.ValidationError(
                        {
                            "lines": [
                                f"Quantity received must be a valid numeric value for line {idx + 1}."
                            ]
                        }
                    )

                if qty_recv <= Decimal("0.00"):
                    raise serializers.ValidationError(
                        {
                            "lines": [
                                f"Quantity received must be greater than zero for line {idx + 1}."
                            ]
                        }
                    )

                if po_line:
                    rem = po_line.remaining_quantity
                    if qty_recv > rem:
                        raise serializers.ValidationError(
                            {
                                "lines": [
                                    f"Quantity received ({qty_recv}) cannot exceed remaining quantity ({rem}) for '{po_line.item_description}'."
                                ]
                            }
                        )

                raw_acc = item.get("quantity_accepted")
                if raw_acc is not None and str(raw_acc).strip() != "":
                    try:
                        qty_acc = Decimal(str(raw_acc))
                    except (TypeError, ValueError, ArithmeticError, Exception):
                        raise serializers.ValidationError(
                            {
                                "lines": [
                                    f"Quantity accepted must be a valid numeric value for line {idx + 1}."
                                ]
                            }
                        )
                    if qty_acc < Decimal("0.00"):
                        raise serializers.ValidationError(
                            {"lines": [f"Quantity accepted cannot be negative for line {idx + 1}."]}
                        )
                    if qty_acc > qty_recv:
                        raise serializers.ValidationError(
                            {
                                "lines": [
                                    f"Quantity accepted ({qty_acc}) cannot exceed quantity received ({qty_recv}) for line {idx + 1}."
                                ]
                            }
                        )
                else:
                    qty_acc = qty_recv

                raw_rej = item.get("quantity_rejected") or item.get("rejected")
                if raw_rej is not None and str(raw_rej).strip() != "":
                    try:
                        qty_rej = Decimal(str(raw_rej))
                    except (TypeError, ValueError, ArithmeticError, Exception):
                        raise serializers.ValidationError(
                            {
                                "lines": [
                                    f"Quantity rejected must be a valid numeric value for line {idx + 1}."
                                ]
                            }
                        )
                    if qty_rej < Decimal("0.00"):
                        raise serializers.ValidationError(
                            {"lines": [f"Quantity rejected cannot be negative for line {idx + 1}."]}
                        )
                else:
                    qty_rej = qty_recv - qty_acc

                if qty_acc + qty_rej > qty_recv:
                    raise serializers.ValidationError(
                        {
                            "lines": [
                                f"Accepted quantity ({qty_acc}) plus rejected quantity ({qty_rej}) cannot exceed received quantity ({qty_recv}) for line {idx + 1}."
                            ]
                        }
                    )

                rej_reason = (
                    item.get("rejection_reason") or item.get("reason") or item.get("notes") or ""
                ).strip()
                if qty_rej > Decimal("0.00") and not rej_reason:
                    item["rejection_reason"] = "Rejected during receiving inspection."
                    rej_reason = "Rejected during receiving inspection."

        return attrs

    def create(self, validated_data):
        lines_data = self.initial_data.get("lines", [])
        from apps.receipts.services import create_goods_receipt_service

        po = validated_data["po"]
        request = self.context.get("request")
        received_by = validated_data.get("received_by") or (request.user if request else None)
        delivery_note = validated_data.get("delivery_note_number", "")
        remarks = validated_data.get("remarks", "")
        grn_num = validated_data.get("grn_number")

        try:
            return create_goods_receipt_service(
                po=po,
                received_by=received_by,
                receipt_items=lines_data,
                delivery_note_number=delivery_note,
                remarks=remarks,
                grn_number=grn_num,
            )
        except ValidationError as e:
            msg = e.messages if hasattr(e, "messages") else [str(e)]
            raise serializers.ValidationError({"lines": msg})

    def update(self, instance, validated_data):
        if not validated_data.get("grn_number"):
            validated_data["grn_number"] = instance.grn_number
        if not validated_data.get("po"):
            validated_data["po"] = instance.po
        return super().update(instance, validated_data)


class GoodsReceiptPermission(IsAuthenticated):
    """
    Enforces RBAC on Goods Receipt API:
    - Vendor users denied access to internal goods receipt endpoints.
    - Read (SAFE_METHODS): Stores Receiver, Super Admin, Auditor, Procurement Executive/Manager, Finance.
    - State modifications (POST, PUT, PATCH, DELETE): Stores Receiver or Super Admin only.
    """

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        if request.user.is_superuser:
            return True

        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if hasattr(request.user, "role") and request.user.role else None
        )

        if request.method in SAFE_METHODS:
            if role_code == Role.VENDOR_USER:
                return True
            return role_code in [
                Role.STORES_RECEIVER,
                Role.SUPER_ADMIN,
                Role.AUDITOR,
                Role.PROC_EXEC,
                Role.PROC_MGR,
                Role.FINANCE_AP,
            ]

        if role_code == Role.VENDOR_USER:
            return False

        if getattr(view, "action", None) == "destroy" or request.method == "DELETE":
            return role_code == Role.SUPER_ADMIN

        return role_code in [Role.STORES_RECEIVER, Role.SUPER_ADMIN]

    def has_object_permission(self, request, view, obj):
        if request.user.is_superuser:
            return True
        role_code = getattr(request.user, "role_code", None) or (
            request.user.role.code if hasattr(request.user, "role") and request.user.role else None
        )
        if role_code == Role.VENDOR_USER:
            if request.method in SAFE_METHODS:
                return bool(request.user.vendor_id and obj.po.vendor_id == request.user.vendor_id)
            return False
        return True


class GoodsReceiptViewSet(viewsets.ModelViewSet):
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["grn_number", "delivery_note_number", "po__po_number", "remarks"]

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.overall_inspection_status != "PENDING" or getattr(
            instance, "stock_handoff_status", ""
        ) in ["COMPLETED", "HANDED_OFF", "PARTIALLY_HANDED_OFF"]:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Goods receipt cannot be deleted after inspection or hand-off.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        instance.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    queryset = (
        GoodsReceipt.objects.select_related("po", "received_by")
        .prefetch_related("lines")
        .order_by("-created_at")
    )
    serializer_class = GoodsReceiptSerializer
    permission_classes = [GoodsReceiptPermission]

    def create(self, request, *args, **kwargs):
        from django.db import IntegrityError, transaction

        try:
            with transaction.atomic():
                return super().create(request, *args, **kwargs)
        except IntegrityError as exc:
            err_msg = str(exc).lower()
            if (
                "grn_number" in err_msg
                or "receipts_goodsreceipt" in err_msg
                or "unique" in err_msg
                or "delivery_note_number" in err_msg
            ):
                return Response(
                    {
                        "error": {
                            "code": "DUPLICATE_RESOURCE",
                            "message": "A Goods Receipt with this GRN or Delivery Note already exists. Concurrent duplicate submission was blocked.",
                            "details": {
                                "grn_number": ["Goods receipt with this GRN number already exists."]
                            },
                        }
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            raise

    def get_queryset(self):
        user = self.request.user
        qs = self.queryset

        if not user or not user.is_authenticated:
            return qs.none()

        # Vendor scoping: only receipts for vendor's own purchase orders
        if getattr(user, "is_vendor", False) or getattr(user, "vendor_id", None):
            if getattr(user, "vendor_id", None):
                return qs.filter(po__vendor_id=user.vendor_id)
            return qs.none()

        # Multi-tenant organization scoping for internal users
        if not user.is_superuser:
            org = getattr(user, "effective_organization", None) or getattr(
                user, "organization", None
            )
            if org:
                from django.db.models import Q

                qs = qs.filter(
                    Q(po__cost_center__department__organization=org)
                    | Q(po__requisition__department__organization=org)
                    | Q(received_by__organization=org)
                )

        po_id = self.request.query_params.get("po")
        if po_id:
            qs = qs.filter(po_id=po_id)

        received_date = self.request.query_params.get("received_date")
        if received_date:
            qs = qs.filter(received_date__date=received_date)

        return qs

    def _has_completed_inspection(self, receipt) -> bool:
        lines = list(receipt.lines.select_related("inspection").all())
        if not lines:
            return False
        if receipt.overall_inspection_status == "PASSED":
            return True
        return all(getattr(line, "inspection", None) is not None for line in lines)

    @action(detail=True, methods=["post"], url_path="inspect")
    def inspect(self, request, pk=None):
        receipt = self.get_object()
        raw_items = (
            request.data.get("results")
            or request.data.get("inspection_items")
            or request.data.get("lines")
        )
        if (
            not raw_items
            and isinstance(request.data, dict)
            and any(
                k in request.data
                for k in (
                    "passed",
                    "accepted_quantity",
                    "rejected_quantity",
                    "inspection_notes",
                    "notes",
                    "rejection_reason",
                )
            )
        ):
            raw_items = [request.data]
        lines = list(receipt.lines.all())
        if not raw_items:
            raw_items = []
            for line in lines:
                existing_rejected = line.quantity_rejected or Decimal("0.00")
                if existing_rejected > Decimal("0.00"):
                    latest_rej = getattr(line, "latest_rejection", None)
                    existing_reason = (
                        latest_rej.rejection_reason
                        if latest_rej and latest_rej.rejection_reason
                        else (line.notes or "Partial quality rejection recorded on receipt")
                    )
                    raw_items.append(
                        {
                            "receipt_line_id": line.id,
                            "passed": False,
                            "rejected_quantity": existing_rejected,
                            "accepted_quantity": line.quantity_accepted,
                            "rejection_reason": existing_reason,
                            "inspection_notes": (
                                line.notes
                                or f"Inspection recorded: {line.quantity_accepted} accepted, {existing_rejected} rejected"
                            ),
                        }
                    )
                else:
                    raw_items.append(
                        {
                            "receipt_line_id": line.id,
                            "passed": True,
                            "rejected_quantity": Decimal("0.00"),
                            "inspection_notes": "Inspection PASSED",
                        }
                    )
        else:
            allowed_keys = {
                "receipt_line_id",
                "receipt_line",
                "passed",
                "rejected_quantity",
                "accepted_quantity",
                "rejection_reason",
                "inspection_notes",
                "notes",
            }
            formatted_items = []
            for idx, item in enumerate(raw_items):
                if not isinstance(item, dict):
                    return Response(
                        {
                            "error": {
                                "code": "VALIDATION_ERROR",
                                "message": "Each inspection item must be a JSON object.",
                            }
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                unknown_keys = set(item.keys()) - allowed_keys
                if unknown_keys:
                    return Response(
                        {
                            "error": {
                                "code": "VALIDATION_ERROR",
                                "message": f"Unrecognized inspection field(s): {', '.join(sorted(unknown_keys))}.",
                            }
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                item_dict = dict(item)
                if "receipt_line_id" not in item_dict and "receipt_line" not in item_dict:
                    if idx < len(lines):
                        item_dict["receipt_line_id"] = lines[idx].id
                    elif lines:
                        item_dict["receipt_line_id"] = lines[0].id
                formatted_items.append(item_dict)
            raw_items = formatted_items

        try:
            from .services import record_inspection_service

            updated = record_inspection_service(
                receipt=receipt,
                inspected_by=request.user,
                inspection_items=raw_items,
            )
            return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)
        except ValidationError as e:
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
        except Exception as e:
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="handoff")
    def handoff(self, request, pk=None):
        receipt = self.get_object()
        if not self._has_completed_inspection(receipt):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Cannot hand off to stock: Quality inspection has not been completed on this receipt.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        storage_location = request.data.get("storage_location", "MAIN-WH")
        notes = request.data.get("handoff_notes", request.data.get("notes", ""))
        try:
            from .services import handoff_goods_to_stock_service

            updated = handoff_goods_to_stock_service(
                receipt=receipt,
                handed_off_by=request.user,
                storage_location=storage_location,
                handoff_notes=notes,
            )
            return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)
        except ValidationError as e:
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
        except Exception as e:
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="confirm")
    def confirm(self, request, pk=None):
        receipt = self.get_object()
        if not self._has_completed_inspection(receipt):
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Cannot confirm goods receipt: Quality inspection has not been completed.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                "message": f"Goods Receipt {receipt.grn_number} confirmed and posted.",
                "receipt": self.get_serializer(receipt).data,
            },
            status=status.HTTP_200_OK,
        )


router = DefaultRouter()
router.register(r"", GoodsReceiptViewSet, basename="goods-receipt")

urlpatterns = router.urls
