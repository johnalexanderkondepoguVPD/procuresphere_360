from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import (
    Case,
    Count,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.urls import path
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.views import APIView

from apps.core.pagination import StandardResultsSetPagination
from apps.core.validators import validate_no_html_or_script
from apps.orders.models import PurchaseOrder
from apps.scorecards.models import (
    PERFORMANCE_GOOD_THRESHOLD,
    PERFORMANCE_ISSUE_THRESHOLD,
    VendorScorecard,
)
from apps.vendors.filters import VendorFilter, annotate_governance
from apps.vendors.models import (
    Vendor,
    VendorCategory,
    VendorContact,
    VendorDocument,
    VendorRiskRecord,
)
from apps.vendors.permissions import (
    GovernanceOperatePermission,
    VendorAccessPermission,
    VendorRiskRecordAccessPermission,
    can_operate_governance,
    can_review_kyc,
    can_view_governance,
)
from apps.vendors.selectors import get_vendor_change_history, scope_vendors_queryset
from apps.vendors.services import (
    allowed_governance_transitions,
    approve_vendor_service,
    delete_vendor_service,
    record_vendor_risk_assessment_service,
    set_vendor_status_governance_service,
    submit_vendor_kyc_service,
    upload_vendor_document_service,
    verify_vendor_document_decision_service,
)


class VendorCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = VendorCategory
        fields = ["id", "name", "code", "description"]


def _clean_safe_api_text(value, field_label):
    try:
        return validate_no_html_or_script(value, field_label)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.messages[0])


class VendorContactSerializer(serializers.ModelSerializer):
    def validate_first_name(self, value):
        return _clean_safe_api_text(value, "First name")

    def validate_last_name(self, value):
        return _clean_safe_api_text(value, "Last name")

    def validate_designation(self, value):
        return _clean_safe_api_text(value, "Designation")

    class Meta:
        model = VendorContact
        fields = [
            "id",
            "first_name",
            "last_name",
            "email",
            "phone",
            "designation",
            "is_primary",
            "created_at",
        ]


class VendorDocumentSerializer(serializers.ModelSerializer):
    document_type_display = serializers.CharField(
        source="get_document_type_display", read_only=True
    )
    verified_by_email = serializers.CharField(source="verified_by.email", read_only=True)
    is_expired = serializers.SerializerMethodField()
    is_expiring_soon = serializers.SerializerMethodField()

    class Meta:
        model = VendorDocument
        fields = [
            "id",
            "vendor",
            "document_type",
            "document_type_display",
            "title",
            "expiry_date",
            "is_verified",
            "verified_by",
            "verified_by_email",
            "is_expired",
            "is_expiring_soon",
            "created_at",
            "updated_at",
        ]

    def get_is_expired(self, obj):
        if not obj.expiry_date:
            return False
        return obj.expiry_date < date.today()

    def get_is_expiring_soon(self, obj):
        if not obj.expiry_date:
            return False
        today = date.today()
        return today <= obj.expiry_date <= (today + timedelta(days=30))


class VendorDocumentUploadSerializer(serializers.Serializer):
    document_type = serializers.ChoiceField(choices=VendorDocument.DOC_TYPE_CHOICES, required=True)
    file = serializers.FileField(required=True, allow_empty_file=True)
    title = serializers.CharField(required=False, allow_blank=True, max_length=200)
    expiry_date = serializers.DateField(required=False, allow_null=True)
    replaces_document = serializers.UUIDField(required=False, allow_null=True)

    def validate_title(self, value):
        if value:
            return _clean_safe_api_text(value, "Title")
        return value


class VendorDocumentVerifySerializer(serializers.Serializer):
    document_id = serializers.UUIDField(required=True)
    decision = serializers.ChoiceField(
        choices=["VERIFY", "REJECT", "REQUEST_CORRECTION"],
        default="VERIFY",
        required=False,
    )
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class VendorRiskRecordSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    vendor_number = serializers.CharField(source="vendor.vendor_number", read_only=True)
    assessed_by_email = serializers.CharField(source="assessed_by.email", read_only=True)

    class Meta:
        model = VendorRiskRecord
        fields = [
            "id",
            "vendor",
            "vendor_name",
            "vendor_number",
            "risk_level",
            "risk_flags",
            "assessment_notes",
            "assessed_by",
            "assessed_by_email",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "assessed_by", "assessed_by_email", "created_at", "updated_at"]


class VendorSerializer(serializers.ModelSerializer):
    def validate_legal_name(self, value):
        val = (value or "").strip()
        if not val:
            raise serializers.ValidationError("This field may not be blank.")
        if len(val) > 255:
            raise serializers.ValidationError("Ensure this field has no more than 255 characters.")
        return _clean_safe_api_text(val, "Legal name")

    def validate_trade_name(self, value):
        return _clean_safe_api_text(value, "Trade name")

    def validate_registration_number(self, value):
        return _clean_safe_api_text(value, "Registration number")

    def validate_address(self, value):
        return _clean_safe_api_text(value, "Address")

    def validate_bank_name(self, value):
        return _clean_safe_api_text(value, "Bank name")

    def validate_phone(self, value):
        if not value:
            return value
        import re

        val = str(value).strip()
        if re.search(r"[a-zA-Z]", val) or not re.match(r"^[\d\+\-\(\)\s]{7,25}$", val):
            raise serializers.ValidationError(
                "Enter a valid phone number (digits and standard phone symbols only)."
            )
        return val

    def validate_tax_identification_number(self, value):
        if not value:
            return value
        val = value.strip()
        qs = Vendor.objects.filter(tax_identification_number__iexact=val)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                "A vendor with this tax identification number already exists (case-insensitive)."
            )
        return val

    def validate(self, attrs):
        pan = (
            (attrs.get("pan_number", getattr(self.instance, "pan_number", "")) or "")
            .strip()
            .upper()
        )
        gstin = (attrs.get("gstin", getattr(self.instance, "gstin", "")) or "").strip().upper()
        if pan and gstin:
            if len(gstin) >= 12 and gstin[2:12] != pan:
                raise serializers.ValidationError(
                    {
                        "gstin": f"GSTIN '{gstin}' does not match PAN '{pan}' (characters 3-12 must match PAN)."
                    }
                )
        return attrs

    category_name = serializers.CharField(source="category.name", read_only=True)
    category_code = serializers.CharField(source="category.code", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    vendor_code = serializers.CharField(source="vendor_number", read_only=True)

    documents = VendorDocumentSerializer(many=True, read_only=True)
    contacts = VendorContactSerializer(many=True, read_only=True)
    risk_records = VendorRiskRecordSerializer(many=True, read_only=True)

    current_risk_level = serializers.SerializerMethodField()
    risk_assessment_notes = serializers.SerializerMethodField()
    last_risk_assessment_date = serializers.SerializerMethodField()
    last_assessed_by_email = serializers.SerializerMethodField()

    performance_band = serializers.SerializerMethodField()
    latest_performance_score = serializers.SerializerMethodField()
    latest_performance_period = serializers.SerializerMethodField()

    def _cached_latest_scorecard(self, obj):
        cache = self._latest_scorecard_cache
        if obj.pk not in cache:
            if (
                hasattr(obj, "_prefetched_objects_cache")
                and "scorecards" in obj._prefetched_objects_cache
            ):
                scorecards = obj._prefetched_objects_cache["scorecards"]
                sorted_cards = sorted(scorecards, key=lambda c: c.created_at, reverse=True)
                cache[obj.pk] = sorted_cards[0] if sorted_cards else None
            else:
                cache[obj.pk] = (
                    obj.scorecards.only("composite_score", "evaluation_period")
                    .order_by("-created_at")
                    .first()
                )
        return cache[obj.pk]

    def get_performance_band(self, obj):
        card = self._cached_latest_scorecard(obj)
        if card is None or card.composite_score is None:
            return "NO_DATA"
        if card.composite_score >= PERFORMANCE_GOOD_THRESHOLD:
            return "GOOD"
        if card.composite_score >= PERFORMANCE_ISSUE_THRESHOLD:
            return "WATCH"
        return "ISSUE"

    def get_latest_performance_score(self, obj):
        card = self._cached_latest_scorecard(obj)
        return float(card.composite_score) if card and card.composite_score is not None else None

    def get_latest_performance_period(self, obj):
        card = self._cached_latest_scorecard(obj)
        return card.evaluation_period if card else None

    active_pos_count = serializers.SerializerMethodField()
    active_pos_total_amount = serializers.SerializerMethodField()
    total_pos_count = serializers.SerializerMethodField()
    total_po_spend = serializers.SerializerMethodField()
    documents_summary = serializers.SerializerMethodField()
    contacts_count = serializers.SerializerMethodField()

    class Meta:
        model = Vendor
        fields = [
            "id",
            "legal_name",
            "trade_name",
            "vendor_number",
            "vendor_code",
            "tax_identification_number",
            "pan_number",
            "gstin",
            "registration_number",
            "category",
            "category_name",
            "category_code",
            "status",
            "status_display",
            "status_notes",
            "email",
            "phone",
            "address",
            "bank_name",
            "bank_account_number",
            "bank_routing_code",
            "current_risk_level",
            "risk_assessment_notes",
            "last_risk_assessment_date",
            "last_assessed_by_email",
            "performance_band",
            "latest_performance_score",
            "latest_performance_period",
            "active_pos_count",
            "active_pos_total_amount",
            "total_pos_count",
            "total_po_spend",
            "documents_summary",
            "contacts_count",
            "documents",
            "contacts",
            "risk_records",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["status", "vendor_number", "vendor_code"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._latest_scorecard_cache = {}

    def _get_latest_risk(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "risk_records" in obj._prefetched_objects_cache
        ):
            records = obj._prefetched_objects_cache["risk_records"]
            if records:
                sorted_recs = sorted(records, key=lambda r: r.created_at, reverse=True)
                return sorted_recs[0]
            return None
        records = getattr(obj, "_prefetched_risk_records", None)
        if records is not None:
            return records[0] if records else None
        return obj.risk_records.order_by("-created_at").first()

    def get_current_risk_level(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.risk_level if latest else VendorRiskRecord.RISK_LEVEL_LOW

    def get_risk_assessment_notes(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.assessment_notes if latest else ""

    def get_last_risk_assessment_date(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.created_at.isoformat() if latest else None

    def get_last_assessed_by_email(self, obj):
        latest = self._get_latest_risk(obj)
        return latest.assessed_by.email if latest and latest.assessed_by else None

    def _get_all_pos(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "purchase_orders" in obj._prefetched_objects_cache
        ):
            return obj._prefetched_objects_cache["purchase_orders"]
        return list(obj.purchase_orders.all())

    def get_active_pos_count(self, obj):
        pos = self._get_all_pos(obj)
        active_statuses = {
            PurchaseOrder.STATUS_ISSUED,
            PurchaseOrder.STATUS_ACKNOWLEDGED,
            PurchaseOrder.STATUS_PARTIAL_RECEIPT,
        }
        return sum(1 for po in pos if po.status in active_statuses)

    def get_active_pos_total_amount(self, obj):
        pos = self._get_all_pos(obj)
        active_statuses = {
            PurchaseOrder.STATUS_ISSUED,
            PurchaseOrder.STATUS_ACKNOWLEDGED,
            PurchaseOrder.STATUS_PARTIAL_RECEIPT,
        }
        total = sum(
            (po.total_amount for po in pos if po.status in active_statuses), Decimal("0.00")
        )
        return float(total)

    def get_total_pos_count(self, obj):
        pos = self._get_all_pos(obj)
        return len(pos)

    def get_total_po_spend(self, obj):
        pos = self._get_all_pos(obj)
        total = sum(
            (po.total_amount for po in pos if po.status != PurchaseOrder.STATUS_CANCELLED),
            Decimal("0.00"),
        )
        return float(total)

    def get_contacts_count(self, obj):
        if hasattr(obj, "_contacts_count"):
            return int(obj._contacts_count or 0)
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "contacts" in obj._prefetched_objects_cache
        ):
            return len(obj._prefetched_objects_cache["contacts"])
        return obj.contacts.count()

    def get_documents_summary(self, obj):
        if (
            hasattr(obj, "_prefetched_objects_cache")
            and "documents" in obj._prefetched_objects_cache
        ):
            docs = obj._prefetched_objects_cache["documents"]
        else:
            docs = list(obj.documents.all())
        today = date.today()
        thirty_days = today + timedelta(days=30)

        total_docs = len(docs)
        verified_docs = sum(1 for d in docs if d.is_verified)
        expired_docs = sum(1 for d in docs if d.expiry_date and d.expiry_date < today)
        expiring_soon_docs = sum(
            1 for d in docs if d.expiry_date and today <= d.expiry_date <= thirty_days
        )

        doc_types = {d.document_type for d in docs}
        required_types = {
            VendorDocument.DOC_TYPE_CERT,
            VendorDocument.DOC_TYPE_TAX,
            VendorDocument.DOC_TYPE_BANK,
        }
        missing_required = list(required_types - doc_types)

        return {
            "total_documents": total_docs,
            "verified_documents": verified_docs,
            "expired_documents": expired_docs,
            "expiring_soon_documents": expiring_soon_docs,
            "missing_required_docs": missing_required,
            "is_fully_compliant": (
                total_docs >= 3
                and verified_docs >= 3
                and expired_docs == 0
                and len(missing_required) == 0
            ),
        }

    def create(self, validated_data):
        import random
        import time

        from django.db import IntegrityError, transaction

        from apps.core.services import generate_document_number

        for attempt in range(15):
            try:
                with transaction.atomic():
                    validated_data["vendor_number"] = generate_document_number(
                        Vendor, "vendor_number", "VND", offset=attempt
                    )
                    return super().create(validated_data)
            except IntegrityError:
                if attempt < 14:
                    time.sleep(random.uniform(0.01, 0.05))
                    continue
                raise


class VendorListSerializer(VendorSerializer):
    """Lightweight vendor list serializer omitting nested detail arrays (available on retrieve/dossier)."""

    documents = None
    contacts = None
    risk_records = None

    class Meta(VendorSerializer.Meta):
        fields = [
            f
            for f in VendorSerializer.Meta.fields
            if f not in ("documents", "contacts", "risk_records")
        ]


class VendorRiskAndHistoryPermission(BasePermission):
    """Restricts vendor risk and history to procurement roles, auditor and super admin."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        role = getattr(user, "role_code", None) or (
            user.role.code if getattr(user, "role", None) else None
        )
        from apps.accounts.models import Role

        if request.method in SAFE_METHODS:
            return role in {
                Role.SUPER_ADMIN,
                Role.PROC_EXEC,
                Role.PROC_MGR,
                Role.AUDITOR,
                Role.FINANCE_AP,
                Role.LEGAL_MGR,
            }
        return role in {Role.SUPER_ADMIN, Role.PROC_MGR, Role.PROC_EXEC}


class VendorDocumentAndSubmitPermission(BasePermission):
    """Allows KYC document upload & submission by governance operators or owning vendor user."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return bool(getattr(user, "is_vendor", False) or can_view_governance(user))
        if user.is_superuser or can_operate_governance(user):
            return True
        if getattr(user, "is_vendor", False) and getattr(user, "vendor_id", None):
            return True
        return False

    def has_object_permission(self, request, view, obj):
        user = request.user
        if user.is_superuser:
            return True
        if getattr(user, "is_vendor", False):
            return bool(getattr(user, "vendor_id", None) and obj.id == user.vendor_id)
        if request.method in SAFE_METHODS:
            return can_view_governance(user)
        return can_operate_governance(user)


class VendorKYCVerifyPermission(BasePermission):
    """Restricts KYC document review decisions (verify/reject/correction) to KYC reviewers."""

    def has_permission(self, request, view):
        return can_review_kyc(request.user)


class VendorViewSet(viewsets.ModelViewSet):
    pagination_class = StandardResultsSetPagination
    queryset = Vendor.objects.select_related("category").order_by("legal_name", "id")
    serializer_class = VendorSerializer
    permission_classes = [IsAuthenticated, VendorAccessPermission]
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    ordering_fields = ["created_at", "legal_name", "vendor_number", "status"]

    def get_serializer_class(self):
        if getattr(self, "action", None) == "list":
            include_details = self.request.query_params.get("include_details", "").lower()
            if include_details not in ("true", "1", "yes"):
                return VendorListSerializer
        return super().get_serializer_class()

    def get_permissions(self):
        if hasattr(self, "action") and self.action:
            action_func = getattr(self, self.action, None)
            if action_func:
                perms = None
                if hasattr(action_func, "kwargs"):
                    perms = action_func.kwargs.get("permission_classes")
                if perms is None and hasattr(action_func, "permission_classes"):
                    perms = action_func.permission_classes
                if perms is not None:
                    return [p() for p in perms]
        return super().get_permissions()

    def get_queryset(self):
        user = self.request.user
        action_name = getattr(self, "action", None)
        include_details = self.request.query_params.get("include_details", "").lower() in (
            "true",
            "1",
            "yes",
        )
        base_qs = Vendor.objects.select_related("category")
        if action_name == "list" and not include_details:
            contacts_count_sq = Subquery(
                VendorContact.objects.filter(vendor_id=OuterRef("pk"))
                .order_by()
                .values("vendor_id")
                .annotate(c=Count("id"))
                .values("c")[:1],
                output_field=IntegerField(),
            )
            base_qs = base_qs.annotate(
                _contacts_count=Coalesce(contacts_count_sq, Value(0))
            ).prefetch_related(
                Prefetch(
                    "documents",
                    queryset=VendorDocument.objects.only(
                        "id", "vendor_id", "document_type", "is_verified", "expiry_date"
                    ),
                ),
                Prefetch(
                    "risk_records",
                    queryset=VendorRiskRecord.objects.select_related("assessed_by")
                    .only(
                        "id",
                        "vendor_id",
                        "risk_level",
                        "assessment_notes",
                        "created_at",
                        "assessed_by__email",
                    )
                    .order_by("-created_at"),
                ),
                Prefetch(
                    "scorecards",
                    queryset=VendorScorecard.objects.only(
                        "id",
                        "vendor_id",
                        "composite_score",
                        "evaluation_period",
                        "created_at",
                    ).order_by("-created_at"),
                ),
                Prefetch(
                    "purchase_orders",
                    queryset=PurchaseOrder.objects.only(
                        "id", "vendor_id", "status", "total_amount"
                    ),
                ),
            )
        else:
            base_qs = base_qs.prefetch_related(
                "documents",
                "documents__verified_by",
                "contacts",
                "risk_records",
                "risk_records__assessed_by",
                "purchase_orders",
                "scorecards",
            )
        qs = scope_vendors_queryset(base_qs, user)

        # Multi-tenant organization scoping:
        user_org = getattr(user, "effective_organization", None) or getattr(
            user, "organization", None
        )
        if getattr(user, "is_vendor", False) or getattr(user, "vendor_id", None):
            if getattr(user, "vendor_id", None):
                qs = qs.filter(id=user.vendor_id)
            elif getattr(user, "vendor", None):
                qs = qs.filter(id=user.vendor.id)
            else:
                return qs.none()
        elif not user.is_superuser:
            if user_org:
                is_hpe_org = (
                    user_org.code in ["ORG-HPE-01", "HPE-GLOBAL"]
                    or "Hewlett Packard" in user_org.name
                )
                v_org_filter = Q(organization=user_org) | (
                    Q(organization__isnull=True) & Q(created_by__organization=user_org)
                )
                if is_hpe_org:
                    v_org_filter |= Q(organization__isnull=True, created_by__isnull=True)
                qs = qs.filter(v_org_filter)

        filter_param_keys = {
            "q",
            "category",
            "status",
            "approval_status",
            "operational_status",
            "risk_level",
            "restriction",
        }
        if any(self.request.query_params.get(k) not in (None, "") for k in filter_param_keys):
            if self.request.query_params.get("risk_level"):
                qs = annotate_governance(qs)
            filterset = VendorFilter(self.request.query_params, queryset=qs)
            if not filterset.is_valid():
                raise serializers.ValidationError(filterset.errors)
            qs = filterset.qs

        # Search query
        search_query = self.request.query_params.get("search", "").strip()
        if search_query:
            qs = qs.filter(
                Q(legal_name__icontains=search_query)
                | Q(trade_name__icontains=search_query)
                | Q(vendor_number__icontains=search_query)
                | Q(tax_identification_number__icontains=search_query)
                | Q(pan_number__icontains=search_query)
                | Q(gstin__icontains=search_query)
                | Q(email__icontains=search_query)
            )

        # Compliance Status filter
        compliance_param = self.request.query_params.get("compliance_status", "").strip().lower()
        today = date.today()
        thirty_days = today + timedelta(days=30)
        if compliance_param == "expiring_soon":
            qs = qs.filter(
                documents__expiry_date__gte=today,
                documents__expiry_date__lte=thirty_days,
            ).distinct()
        elif compliance_param == "expired_docs":
            qs = qs.filter(documents__expiry_date__lt=today).distinct()
        elif compliance_param == "missing_docs":
            qs = qs.annotate(doc_count=Count("documents")).filter(doc_count__lt=3)

        # Sorting
        sort_by = (
            self.request.query_params.get("sort_by")
            or self.request.query_params.get("ordering")
            or ""
        ).strip()
        if sort_by:
            allowed_sorts = [
                "created_at",
                "-created_at",
                "legal_name",
                "-legal_name",
                "vendor_number",
                "-vendor_number",
                "status",
                "-status",
            ]
            if sort_by in allowed_sorts:
                tie_breaker = "-id" if sort_by.startswith("-") else "id"
                qs = qs.order_by(sort_by, tie_breaker)
        else:
            qs = qs.annotate(
                is_test_vendor=Case(
                    When(legal_name__istartswith="QA ", then=Value(1)),
                    When(legal_name__istartswith="Test ", then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            ).order_by("is_test_vendor", "legal_name", "id")

        return qs

    def destroy(self, request, *args, **kwargs):
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
        from django.db.models import ProtectedError, RestrictedError

        vendor = self.get_object()
        try:
            delete_vendor_service(vendor=vendor, actor=request.user)
        except DjangoPermissionDenied as exc:
            return Response(
                {"error": {"code": "FORBIDDEN", "message": str(exc), "details": {}}},
                status=status.HTTP_403_FORBIDDEN,
            )
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except (ProtectedError, RestrictedError):
            return Response(
                {
                    "error": {
                        "code": "CONFLICT",
                        "message": "Vendor cannot be deleted because linked records still reference it.",
                        "details": {},
                    }
                },
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_create(self, serializer):
        user = self.request.user if self.request.user.is_authenticated else None
        scoped_org = (
            getattr(user, "effective_organization", None)
            if user and not user.is_superuser
            else None
        )
        vendor = serializer.save(created_by=user, organization=scoped_org)
        from apps.audit.models import AuditLog

        AuditLog.objects.create(
            actor=self.request.user if self.request.user.is_authenticated else None,
            action=AuditLog.ACTION_CREATE,
            target_model="Vendor",
            target_object_id=str(vendor.id),
            previous_state={},
            new_state={
                "vendor_number": vendor.vendor_number,
                "legal_name": vendor.legal_name,
                "status": vendor.status,
            },
            ip_address=self.request.META.get("REMOTE_ADDR", ""),
        )

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="risk",
        permission_classes=[IsAuthenticated, VendorRiskAndHistoryPermission],
    )
    def risk(self, request, pk=None):
        vendor = self.get_object()
        if request.method == "GET":
            records = vendor.risk_records.select_related("assessed_by").order_by("-created_at")
            return Response(
                VendorRiskRecordSerializer(records, many=True).data, status=status.HTTP_200_OK
            )

        risk_level = str(request.data.get("risk_level", "")).upper()
        risk_flags = request.data.get("risk_flags", [])
        notes = str(request.data.get("notes", request.data.get("assessment_notes", ""))).strip()
        if not notes:
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": "Assessment notes are mandatory.",
                        "details": {"notes": ["This field is required."]},
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            record = record_vendor_risk_assessment_service(
                vendor=vendor,
                assessor=request.user,
                risk_level=risk_level,
                risk_flags=risk_flags,
                notes=notes,
            )
            return Response(VendorRiskRecordSerializer(record).data, status=status.HTTP_201_CREATED)
        except (DjangoValidationError, DRFValidationError) as exc:
            msg = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response(
                {
                    "error": {
                        "code": "VALIDATION_ERROR",
                        "message": msg[0] if isinstance(msg, list) else str(exc),
                        "details": (
                            {"notes": msg} if "notes" in str(msg).lower() else {"risk_level": msg}
                        ),
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(
        detail=True,
        methods=["post"],
        url_path="set-status",
        permission_classes=[IsAuthenticated, GovernanceOperatePermission],
    )
    def set_status(self, request, pk=None):
        vendor = self.get_object()
        new_status = str(request.data.get("status", "")).upper()
        notes = str(request.data.get("notes", request.data.get("reason", ""))).strip()
        if new_status in (Vendor.STATUS_SUBMITTED, Vendor.STATUS_KYC_REVIEW) and not notes:
            notes = "Submitted for KYC review."
        try:
            vendor = set_vendor_status_governance_service(
                vendor=vendor,
                actor=request.user,
                new_status=new_status,
                notes=notes,
            )
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "INVALID", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(vendor).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="allowed-transitions")
    def allowed_transitions(self, request, pk=None):
        vendor = self.get_object()
        allowed = allowed_governance_transitions(vendor, request.user)
        return Response({"allowed": allowed}, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=["get"],
        url_path="history",
        permission_classes=[IsAuthenticated, VendorRiskAndHistoryPermission],
    )
    def history(self, request, pk=None):
        vendor = self.get_object()
        entries = get_vendor_change_history(vendor)
        data = [
            {
                "id": str(entry.id),
                "action": entry.action,
                "object": entry.target_model,
                "target_object_id": entry.target_object_id,
                "actor_email": entry.actor.email if entry.actor else None,
                "actor_role": entry.actor_role or "SYSTEM",
                "timestamp": entry.timestamp.isoformat(),
                "previous_state": entry.previous_state,
                "new_state": entry.new_state,
            }
            for entry in entries
        ]
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        methods=["GET"],
        summary="List Vendor KYC Documents",
        responses={200: VendorDocumentSerializer(many=True)},
    )
    @extend_schema(
        methods=["POST"],
        summary="Upload Vendor KYC Document",
        description="Uploads and validates a KYC/compliance document for the vendor.",
        request={"multipart/form-data": VendorDocumentUploadSerializer},
        responses={
            201: VendorDocumentSerializer,
            400: OpenApiResponse(description="Invalid file type, size, or document metadata."),
            403: OpenApiResponse(description="Permission denied."),
        },
    )
    @action(
        detail=True,
        methods=["get", "post"],
        url_path="documents",
        permission_classes=[IsAuthenticated, VendorDocumentAndSubmitPermission],
        parser_classes=[MultiPartParser, FormParser, JSONParser],
    )
    def documents(self, request, pk=None):
        vendor = self.get_object()
        if request.method == "GET":
            docs = vendor.documents.all().order_by("-created_at")
            return Response(
                VendorDocumentSerializer(docs, many=True).data, status=status.HTTP_200_OK
            )

        upload_ser = VendorDocumentUploadSerializer(data=request.data)
        upload_ser.is_valid(raise_exception=True)
        validated = upload_ser.validated_data
        try:
            doc = upload_vendor_document_service(
                vendor=vendor,
                user=request.user,
                file=validated["file"],
                document_type=validated["document_type"],
                title=validated.get("title", ""),
                expiry_date=validated.get("expiry_date"),
                replaces_document_id=validated.get("replaces_document"),
            )
            return Response(VendorDocumentSerializer(doc).data, status=status.HTTP_201_CREATED)
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @extend_schema(
        summary="Submit Vendor for KYC Review",
        description="Transitions a DRAFT or CHANGES_REQUIRED vendor to SUBMITTED after KYC document upload.",
        request=None,
        responses={
            200: VendorSerializer,
            400: OpenApiResponse(description="Missing KYC document or invalid vendor status."),
            403: OpenApiResponse(description="Permission denied."),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="submit",
        permission_classes=[IsAuthenticated, VendorDocumentAndSubmitPermission],
    )
    def submit(self, request, pk=None):
        vendor = self.get_object()
        try:
            vendor = submit_vendor_kyc_service(vendor=vendor, user=request.user)
            return Response(self.get_serializer(vendor).data, status=status.HTTP_200_OK)
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @extend_schema(
        summary="Verify or Reject Vendor KYC Document",
        request=VendorDocumentVerifySerializer,
        responses={
            200: VendorDocumentSerializer,
            400: OpenApiResponse(description="Invalid decision, missing notes, or vendor status."),
            403: OpenApiResponse(description="Permission denied."),
            404: OpenApiResponse(description="Document not found for this vendor."),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="verify-document",
        permission_classes=[IsAuthenticated, VendorKYCVerifyPermission],
    )
    def verify_document(self, request, pk=None):
        from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

        vendor = self.get_object()
        ser = VendorDocumentVerifySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        vdata = ser.validated_data
        doc = get_object_or_404(VendorDocument, pk=vdata["document_id"], vendor=vendor)
        try:
            updated_doc = verify_vendor_document_decision_service(
                document=doc,
                reviewer=request.user,
                decision=vdata.get("decision", "VERIFY"),
                notes=vdata.get("notes", ""),
            )
            return Response(VendorDocumentSerializer(updated_doc).data, status=status.HTTP_200_OK)
        except DjangoPermissionDenied as exc:
            raise DRFPermissionDenied(str(exc))
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") and exc.messages else str(exc)
            return Response(
                {"error": {"code": "VALIDATION_ERROR", "message": msg, "details": {}}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["get"], url_path=r"documents/(?P<doc_id>[^/.]+)/download")
    def download_document(self, request, pk=None, doc_id=None):
        import io
        import os

        from django.utils import timezone

        vendor = self.get_object()
        doc = get_object_or_404(VendorDocument, id=doc_id, vendor=vendor)
        if doc.file:
            try:
                file_handle = doc.file.open("rb")
                return FileResponse(
                    file_handle, as_attachment=True, filename=doc.title or "document"
                )
            except (FileNotFoundError, OSError, ValueError):
                pass

        # Controlled PDF archive notice fallback when physical file is missing on ephemeral storage
        buf = io.BytesIO()
        doc_title = doc.title or f"vendor_document_{doc.id}"
        original_name = os.path.basename(getattr(doc.file, "name", "") or doc_title)
        retrieved_at = timezone.now().strftime("%Y-%m-%d %H:%M UTC")
        retriever_email = getattr(request.user, "email", "Authenticated User")
        try:
            from reportlab.lib.pagesizes import letter
            from reportlab.lib.styles import getSampleStyleSheet
            from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

            pdf_doc = SimpleDocTemplate(
                buf, pagesize=letter, leftMargin=40, rightMargin=40, topMargin=40, bottomMargin=40
            )
            styles = getSampleStyleSheet()
            story = [
                Paragraph("ProcureSphere 360 — Vendor Document Archive Notice", styles["Heading1"]),
                Spacer(1, 12),
                Paragraph(
                    f"<b>Vendor:</b> {vendor.legal_name} ({vendor.vendor_code})", styles["Normal"]
                ),
                Paragraph(f"<b>Document:</b> {doc_title}", styles["Normal"]),
                Paragraph(f"<b>Original File:</b> {original_name}", styles["Normal"]),
                Paragraph(f"<b>Status:</b> {doc.verification_status}", styles["Normal"]),
                Paragraph(
                    f"<b>Retrieved By:</b> {retriever_email} at {retrieved_at}", styles["Normal"]
                ),
                Spacer(1, 12),
                Paragraph(
                    "The original binary file is not present on ephemeral storage. "
                    "This controlled archive notice confirms the document record exists in the database.",
                    styles["Normal"],
                ),
            ]
            pdf_doc.build(story)
        except Exception:
            buf = io.BytesIO(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
        buf.seek(0)
        archive_stem = os.path.splitext(original_name)[0] or f"vendor_document_{doc.id}"
        return FileResponse(
            buf,
            as_attachment=True,
            filename=f"{archive_stem}_archive_record.pdf",
            content_type="application/pdf",
        )

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """
        GET /api/v1/vendors/summary/
        Returns comprehensive KPI metrics for the Vendor Risk & Governance Desk.
        """
        qs = self.get_queryset()

        total_vendors = qs.count()
        status_counts = dict(qs.order_by().values_list("status").annotate(count=Count("id")))
        active_vendors = status_counts.get(Vendor.STATUS_ACTIVE, 0)
        on_hold_vendors = status_counts.get(Vendor.STATUS_ON_HOLD, 0)
        suspended_vendors = status_counts.get(Vendor.STATUS_SUSPENDED, 0)
        kyc_review_vendors = status_counts.get(Vendor.STATUS_KYC_REVIEW, 0) + status_counts.get(
            Vendor.STATUS_SUBMITTED, 0
        )
        draft_vendors = status_counts.get(Vendor.STATUS_DRAFT, 0)
        rejected_vendors = status_counts.get(Vendor.STATUS_REJECTED, 0)

        high_risk_count = (
            qs.filter(risk_records__risk_level=VendorRiskRecord.RISK_LEVEL_HIGH).distinct().count()
        )
        medium_risk_count = (
            qs.filter(risk_records__risk_level=VendorRiskRecord.RISK_LEVEL_MEDIUM)
            .exclude(risk_records__risk_level=VendorRiskRecord.RISK_LEVEL_HIGH)
            .distinct()
            .count()
        )
        low_risk_count = max(0, total_vendors - high_risk_count - medium_risk_count)

        today = date.today()
        thirty_days = today + timedelta(days=30)
        expiring_docs_count = (
            qs.filter(
                Q(documents__expiry_date__lt=today)
                | Q(documents__expiry_date__gte=today, documents__expiry_date__lte=thirty_days)
            )
            .distinct()
            .count()
        )
        missing_docs_count = (
            qs.annotate(doc_count=Count("documents")).filter(doc_count__lt=3).count()
        )

        return Response(
            {
                "total_vendors": total_vendors,
                "monitored_operational_vendors": active_vendors
                + on_hold_vendors
                + suspended_vendors,
                "active_vendors": active_vendors,
                "on_hold_vendors": on_hold_vendors,
                "suspended_vendors": suspended_vendors,
                "draft_vendors": draft_vendors,
                "rejected_vendors": rejected_vendors,
                "high_risk_vendors": high_risk_count,
                "medium_risk_vendors": medium_risk_count,
                "low_risk_vendors": low_risk_count,
                "kyc_reviews_count": kyc_review_vendors,
                "expiring_docs_vendors": expiring_docs_count,
                "missing_docs_vendors": missing_docs_count,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="dossier")
    def dossier(self, request, pk=None):
        """
        GET /api/v1/vendors/<uuid:pk>/dossier/
        Returns complete supplier compliance dossier for governance audits.
        """
        vendor = self.get_object()
        serializer = self.get_serializer(vendor)

        pos = (
            PurchaseOrder.objects.filter(vendor=vendor)
            .select_related("cost_center")
            .order_by("-created_at")[:10]
        )
        recent_pos_data = [
            {
                "id": str(po.id),
                "po_number": po.po_number,
                "version": po.version,
                "status": po.status,
                "status_display": po.get_status_display(),
                "total_amount": float(po.total_amount),
                "cost_center_code": po.cost_center.code if po.cost_center else None,
                "created_at": po.created_at.isoformat(),
            }
            for po in pos
        ]

        from .selectors import get_vendor_open_transactions
        from .services import allowed_governance_transitions

        exposure_data = get_vendor_open_transactions(vendor)
        data = serializer.data
        data["recent_purchase_orders"] = recent_pos_data
        data["exposure"] = exposure_data["summary"]
        data["allowed_transitions"] = allowed_governance_transitions(vendor, request.user)
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="exposure")
    def exposure(self, request, pk=None):
        """
        GET /api/v1/vendors/<uuid:pk>/exposure/
        Returns open transaction counts and allowed transitions for governance status changes.
        """
        vendor = self.get_object()
        from .selectors import get_vendor_open_transactions
        from .services import allowed_governance_transitions

        exposure_data = get_vendor_open_transactions(vendor)
        return Response(
            {
                "vendor_id": str(vendor.id),
                "legal_name": vendor.legal_name,
                "vendor_number": vendor.vendor_number,
                "status": vendor.status,
                "status_display": vendor.get_status_display(),
                "status_notes": vendor.status_notes,
                "exposure": exposure_data["summary"],
                "allowed_transitions": allowed_governance_transitions(vendor, request.user),
            },
            status=status.HTTP_200_OK,
        )


class VendorCategoryViewSet(viewsets.ModelViewSet):
    queryset = VendorCategory.objects.order_by("name")
    serializer_class = VendorCategorySerializer
    permission_classes = [IsAuthenticated, VendorAccessPermission]
    http_method_names = ["get", "post", "put", "patch", "head", "options"]
    search_fields = ["name", "code", "description"]

    def get_queryset(self):
        qs = super().get_queryset()
        search_param = (
            self.request.query_params.get("search", "").strip()
            or self.request.query_params.get("q", "").strip()
        )
        if search_param:
            from django.db.models import Q

            terms = search_param.split()
            for term in terms:
                qs = qs.filter(
                    Q(name__icontains=term)
                    | Q(code__icontains=term)
                    | Q(description__icontains=term)
                )
        return qs


class VendorRiskRecordViewSet(viewsets.ModelViewSet):
    queryset = VendorRiskRecord.objects.select_related("vendor", "assessed_by").order_by(
        "-created_at"
    )
    serializer_class = VendorRiskRecordSerializer
    permission_classes = [IsAuthenticated, VendorRiskRecordAccessPermission]
    search_fields = ["vendor__legal_name", "risk_level", "assessment_notes"]

    def perform_create(self, serializer):
        serializer.save(
            assessed_by=self.request.user if self.request.user.is_authenticated else None
        )

    def get_queryset(self):
        qs = self.queryset
        user = self.request.user
        if getattr(user, "is_vendor", False) or getattr(user, "vendor_id", None):
            if getattr(user, "vendor_id", None):
                qs = qs.filter(vendor_id=user.vendor_id)
            elif getattr(user, "vendor", None):
                qs = qs.filter(vendor=user.vendor)
            else:
                return qs.none()
        risk_level = self.request.query_params.get("risk_level")
        vendor_id = self.request.query_params.get("vendor_id")
        if risk_level:
            qs = qs.filter(risk_level=risk_level.upper())
        if vendor_id:
            qs = qs.filter(vendor_id=vendor_id)
        return qs


class VendorAssessRiskAPIView(APIView):
    """
    POST /api/v1/vendors/<uuid:pk>/assess-risk/
    Records a new VendorRiskRecord and optionally updates vendor status (ACTIVE, ON_HOLD, SUSPENDED).
    Allowed for Procurement Executives, Procurement Managers, and Super Admins (resolves DEF-014).
    Maintained for compatibility with Procurement Manager frontend (vendor_risk.html) and test suites.
    """

    permission_classes = [IsAuthenticated, GovernanceOperatePermission]

    def post(self, request, pk):
        vendor = get_object_or_404(Vendor, pk=pk)

        risk_level = str(request.data.get("risk_level", VendorRiskRecord.RISK_LEVEL_LOW)).upper()
        assessment_notes = str(
            request.data.get("notes", request.data.get("assessment_notes", ""))
        ).strip()
        risk_flags = request.data.get("risk_flags", [])
        governance_status = request.data.get("governance_status")

        valid_levels = [
            VendorRiskRecord.RISK_LEVEL_LOW,
            VendorRiskRecord.RISK_LEVEL_MEDIUM,
            VendorRiskRecord.RISK_LEVEL_HIGH,
            getattr(VendorRiskRecord, "RISK_LEVEL_CRITICAL", "CRITICAL"),
        ]
        if risk_level not in valid_levels:
            return Response(
                {"detail": f"Invalid risk level '{risk_level}'. Allowed: {valid_levels}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not assessment_notes:
            return Response(
                {
                    "detail": "Assessment notes / justification is required when recording vendor risk."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        risk_record = record_vendor_risk_assessment_service(
            vendor=vendor,
            assessor=request.user,
            risk_level=risk_level,
            risk_flags=risk_flags,
            notes=assessment_notes,
        )

        if governance_status:
            gov_status_upper = str(governance_status).upper()
            if gov_status_upper in [
                Vendor.STATUS_ACTIVE,
                Vendor.STATUS_ON_HOLD,
                Vendor.STATUS_SUSPENDED,
                Vendor.STATUS_REJECTED,
            ]:
                try:
                    if gov_status_upper == Vendor.STATUS_ACTIVE:
                        # Activation is only possible through the KYC-gated service.
                        approve_vendor_service(
                            vendor=vendor, manager=request.user, notes=assessment_notes
                        )
                    else:
                        set_vendor_status_governance_service(
                            vendor=vendor,
                            actor=request.user,
                            new_status=gov_status_upper,
                            notes=assessment_notes,
                        )
                    vendor.refresh_from_db()
                except DjangoValidationError as exc:
                    msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
                    return Response(
                        {"detail": f"Governance status change failed: {msg}"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        return Response(
            {
                "message": f"Risk assessment recorded for {vendor.legal_name}: {risk_level} Risk.",
                "risk_record_id": str(risk_record.id),
                "vendor_id": str(vendor.id),
                "risk_level": risk_level,
                "vendor_status": vendor.status,
            },
            status=status.HTTP_200_OK,
        )


class VendorGovernanceStatusAPIView(APIView):
    """
    POST /api/v1/vendors/<uuid:pk>/governance-status/
    Manager governance action to set vendor status to ACTIVE, ON_HOLD, SUSPENDED, or REJECTED.
    Note: VendorViewSet.set_status (POST /api/v1/vendors/<uuid:pk>/set-status/) provides equivalent
    functionality on the ViewSet. This standalone route is maintained for compatibility
    with the Procurement Manager frontend (vendor_suspension.html) and existing test suites.
    """

    permission_classes = [IsAuthenticated, GovernanceOperatePermission]

    def post(self, request, pk):
        vendor = get_object_or_404(Vendor, pk=pk)

        new_status = str(request.data.get("status", "")).upper()
        notes = str(request.data.get("notes", request.data.get("reason", ""))).strip()

        if not notes:
            return Response(
                {"detail": "Governance notes are mandatory when modifying vendor status."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if new_status == Vendor.STATUS_ACTIVE and vendor.status in [
                Vendor.STATUS_SUBMITTED,
                Vendor.STATUS_KYC_REVIEW,
                Vendor.STATUS_CHANGES_REQUIRED,
            ]:
                # Activation from initial KYC onboarding
                approve_vendor_service(vendor=vendor, manager=request.user, notes=notes)
                vendor.refresh_from_db()
            else:
                # Governance status change (hold, suspend, reinstate, reject)
                set_vendor_status_governance_service(
                    vendor=vendor, actor=request.user, new_status=new_status, notes=notes
                )
                vendor.refresh_from_db()

            if new_status == Vendor.STATUS_SUSPENDED:
                resp_message = "Vendor is suspended"
            else:
                resp_message = f"Vendor {vendor.legal_name} status updated to {new_status}."

            return Response(
                {
                    "message": resp_message,
                    "vendor_id": str(vendor.id),
                    "status": vendor.status,
                    "status_notes": vendor.status_notes,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            msg = e.messages[0] if hasattr(e, "messages") and e.messages else str(e)
            if msg.startswith("['") and msg.endswith("']"):
                msg = msg[2:-2]
            return Response(
                {
                    "error": {"code": "GOVERNANCE_ERROR", "message": msg, "details": {}},
                    "detail": msg,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


router = DefaultRouter()
router.register(r"categories", VendorCategoryViewSet, basename="vendor-category")
router.register(r"risk-records", VendorRiskRecordViewSet, basename="vendor-risk-record")
router.register(r"", VendorViewSet, basename="vendor")

urlpatterns = [
    path(
        "<uuid:pk>/assess-risk/", VendorAssessRiskAPIView.as_view(), name="vendor-assess-risk-api"
    ),
    path(
        "<uuid:pk>/governance-status/",
        VendorGovernanceStatusAPIView.as_view(),
        name="vendor-governance-status-api",
    ),
] + router.urls
