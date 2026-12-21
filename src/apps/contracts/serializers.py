from rest_framework import serializers

from apps.core.validators import validate_no_html_or_script

from .models import (
    Contract,
    ContractAlert,
    ContractDocument,
    ContractMilestone,
    ContractObligation,
    ContractVersion,
)


class ContractAmendSerializer(serializers.Serializer):
    amendment_summary = serializers.CharField(
        required=True,
        help_text="Summary of contract amendment changes.",
    )
    contract_value = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        required=True,
        help_text="Amended total contract value.",
    )
    start_date = serializers.DateField(required=True, help_text="Amended contract start date.")
    end_date = serializers.DateField(required=True, help_text="Amended contract end date.")


class ContractVersionSerializer(serializers.ModelSerializer):
    approved_by_email = serializers.CharField(source="approved_by.email", read_only=True)

    class Meta:
        model = ContractVersion
        fields = "__all__"


class ContractMilestoneSerializer(serializers.ModelSerializer):
    due_status = serializers.ReadOnlyField()
    is_overdue = serializers.ReadOnlyField()
    days_remaining = serializers.ReadOnlyField()

    class Meta:
        model = ContractMilestone
        fields = "__all__"


class ContractObligationSerializer(serializers.ModelSerializer):
    due_status = serializers.ReadOnlyField()
    is_overdue = serializers.ReadOnlyField()
    days_remaining = serializers.ReadOnlyField()

    class Meta:
        model = ContractObligation
        fields = "__all__"


class ContractDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_email = serializers.CharField(source="uploaded_by.email", read_only=True)

    class Meta:
        model = ContractDocument
        fields = "__all__"


class ContractAlertSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContractAlert
        fields = "__all__"


class ContractSerializer(serializers.ModelSerializer):
    milestones = ContractMilestoneSerializer(many=True, read_only=True)
    obligations = ContractObligationSerializer(many=True, read_only=True)
    documents = ContractDocumentSerializer(many=True, read_only=True)
    versions = ContractVersionSerializer(many=True, read_only=True)
    alerts = ContractAlertSerializer(many=True, read_only=True)
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    owner_email = serializers.CharField(source="contract_owner.email", read_only=True)
    termination_reason = serializers.SerializerMethodField()
    terminated_at = serializers.SerializerMethodField()

    class Meta:
        model = Contract
        fields = "__all__"
        read_only_fields = (
            "contract_number",
            "status",
            "version",
            "created_at",
            "updated_at",
            "contract_owner",
            "termination_reason",
            "terminated_at",
        )

    def validate_title(self, value):
        return validate_no_html_or_script(value, "Contract title")

    def _get_termination_audit_log(self, obj):
        if hasattr(obj, "_termination_audit_log_cache"):
            return obj._termination_audit_log_cache

        batch_map = (
            self.context.get("_termination_logs_by_id") if hasattr(self, "context") else None
        )
        if isinstance(batch_map, dict) and str(obj.id) in batch_map:
            obj._termination_audit_log_cache = batch_map[str(obj.id)]
            return obj._termination_audit_log_cache

        from apps.audit.models import AuditLog

        log = (
            AuditLog.objects.filter(
                target_model="Contract",
                target_object_id=str(obj.id),
                new_state__status=Contract.STATUS_TERMINATED,
            )
            .order_by("-timestamp")
            .first()
        )
        obj._termination_audit_log_cache = log
        return log

    def get_termination_reason(self, obj):
        if obj.status != Contract.STATUS_TERMINATED:
            return None
        log = self._get_termination_audit_log(obj)
        if log and isinstance(log.new_state, dict):
            return log.new_state.get("reason")
        return None

    def get_terminated_at(self, obj):
        if obj.status != Contract.STATUS_TERMINATED:
            return None
        log = self._get_termination_audit_log(obj)
        if log:
            return log.timestamp.isoformat()
        return obj.updated_at.isoformat()

    def validate(self, attrs):
        title = attrs.get("title", getattr(self.instance, "title", None))
        vendor = attrs.get("vendor", getattr(self.instance, "vendor", None))
        start_date = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end_date = attrs.get("end_date", getattr(self.instance, "end_date", None))
        contract_value = attrs.get("contract_value", getattr(self.instance, "contract_value", None))

        if start_date and end_date:
            sd_str = start_date.isoformat() if hasattr(start_date, "isoformat") else str(start_date)
            ed_str = end_date.isoformat() if hasattr(end_date, "isoformat") else str(end_date)
            if ed_str < sd_str:
                raise serializers.ValidationError(
                    {"end_date": ["End date cannot be earlier than start date."]}
                )

        if contract_value is not None:
            try:
                from decimal import Decimal

                if Decimal(str(contract_value)) < Decimal("0.00"):
                    raise serializers.ValidationError(
                        {"contract_value": ["Contract value cannot be negative."]}
                    )
            except (ValueError, TypeError):
                pass

        if self.instance is None and title and vendor and start_date and end_date:
            if (
                Contract.objects.filter(
                    vendor=vendor,
                    title__iexact=str(title).strip(),
                    start_date=start_date,
                    end_date=end_date,
                )
                .exclude(status=Contract.STATUS_TERMINATED)
                .exists()
            ):
                raise serializers.ValidationError(
                    {
                        "title": [
                            "A contract with the same title, vendor, and term dates already exists."
                        ]
                    }
                )
        return attrs
