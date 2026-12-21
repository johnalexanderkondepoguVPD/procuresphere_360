from django.db.models import Q
from rest_framework import serializers

from apps.audit.models import AuditLog

from .models import (
    AwardDecision,
    BidAttachment,
    BidEvaluation,
    BidInvite,
    BidLine,
    Clarification,
    NegotiationNote,
    SourcingEvent,
    VendorBid,
)


class SourcingEventSerializer(serializers.ModelSerializer):
    invite_count = serializers.SerializerMethodField()
    submitted_bid_count = serializers.SerializerMethodField()
    bid_count = serializers.SerializerMethodField()
    award_readiness = serializers.SerializerMethodField()
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    published_at = serializers.SerializerMethodField()
    pr_id = serializers.SerializerMethodField()
    lines = serializers.SerializerMethodField()

    class Meta:
        model = SourcingEvent
        fields = [
            "id",
            "event_number",
            "title",
            "event_type",
            "status",
            "status_display",
            "requisition",
            "pr_id",
            "lines",
            "bid_start_date",
            "bid_end_date",
            "is_sealed",
            "description",
            "technical_requirements",
            "commercial_requirements",
            "required_documents",
            "technical_weight",
            "commercial_weight",
            "invite_count",
            "submitted_bid_count",
            "bid_count",
            "award_readiness",
            "published_at",
            "created_at",
            "updated_at",
        ]
        # Status only changes through explicit action endpoints (publish/close/...).
        read_only_fields = [
            "id",
            "event_number",
            "status",
            "is_sealed",
            "published_at",
            "created_at",
            "updated_at",
        ]

    def get_published_at(self, obj):
        if obj.status == SourcingEvent.STATUS_DRAFT:
            return None
        batch_map = self.context.get("_published_at_by_id") if hasattr(self, "context") else None
        if isinstance(batch_map, dict) and str(obj.id) in batch_map:
            log = batch_map[str(obj.id)]
            return log.timestamp.isoformat() if log else obj.created_at.isoformat()
        log = (
            AuditLog.objects.filter(
                target_model="SourcingEvent",
                target_object_id=str(obj.id),
            )
            .filter(Q(action="PUBLISH") | Q(new_state__status__in=["PUBLISHED", "BID_WINDOW"]))
            .order_by("timestamp")
            .first()
        )
        if log:
            return log.timestamp.isoformat()
        return obj.created_at.isoformat()

    def get_pr_id(self, obj):
        return obj.requisition.pr_number if obj.requisition else None

    def get_lines(self, obj):
        if not obj.requisition:
            return []
        return [
            {
                "id": str(line.id),
                "item_description": line.item_description,
                "quantity": line.quantity,
                "unit_of_measure": getattr(line, "unit_of_measure", "EA"),
                "estimated_unit_price": line.estimated_unit_price,
                "estimated_total": line.estimated_total,
            }
            for line in obj.requisition.lines.all()
        ]

    def get_invite_count(self, obj) -> int:
        count = getattr(obj, "invite_count", None)
        return count if count is not None else obj.invitations.count()

    def get_submitted_bid_count(self, obj) -> int:
        count = getattr(obj, "submitted_bid_count", None)
        if count is not None:
            return count
        from .services import POST_SUBMISSION_BID_STATUSES

        return obj.bids.filter(status__in=POST_SUBMISSION_BID_STATUSES).count()

    def get_bid_count(self, obj) -> int:
        count = getattr(obj, "total_bid_count", None)
        return count if count is not None else obj.bids.count()

    def get_award_readiness(self, obj) -> str:
        if obj.status == SourcingEvent.STATUS_BID_WINDOW:
            return "BIDDING_OPEN"
        if obj.status == SourcingEvent.STATUS_TECHNICAL_REVIEW:
            return "TECHNICAL_REVIEW"
        if obj.status == SourcingEvent.STATUS_COMMERCIAL_REVIEW:
            return "COMMERCIAL_REVIEW"
        if obj.status == SourcingEvent.STATUS_AWARD_APPROVAL:
            bids_cnt = self.get_submitted_bid_count(obj)
            return "READY_FOR_AWARD" if bids_cnt > 0 else "NO_BIDS"
        if obj.status == SourcingEvent.STATUS_CANCELLED:
            bids_cnt = self.get_submitted_bid_count(obj)
            return "NO_BIDS" if bids_cnt == 0 else "CANCELLED"
        return obj.status


class BidInviteSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    vendor_number = serializers.CharField(source="vendor.vendor_number", read_only=True)
    vendor_status = serializers.CharField(source="vendor.status", read_only=True)

    class Meta:
        model = BidInvite
        fields = [
            "id",
            "event",
            "vendor",
            "vendor_name",
            "vendor_number",
            "vendor_status",
            "is_responded",
            "created_at",
        ]


class BidLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = BidLine
        fields = ["id", "item_description", "quantity", "quoted_unit_price", "quoted_total_price"]


class BidAttachmentSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = BidAttachment
        fields = ["id", "title", "document_type", "file_size", "created_at", "download_url"]

    def get_download_url(self, obj) -> str:
        request = self.context.get("request")
        if request and request.user.is_vendor:
            return f"/vendor/documents/bid/{obj.id}/download/"
        return f"/sourcing-events/{obj.bid.event_id}/attachments/{obj.id}/download/"


COMMERCIAL_FIELDS = ("total_bid_amount", "commercial_proposal", "lines")


class VendorBidSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    event_number = serializers.CharField(source="event.event_number", read_only=True)
    lines = BidLineSerializer(many=True, read_only=True)

    class Meta:
        model = VendorBid
        fields = [
            "id",
            "bid_number",
            "event",
            "event_number",
            "vendor",
            "vendor_name",
            "version",
            "status",
            "proposal_summary",
            "technical_proposal",
            "commercial_proposal",
            "total_bid_amount",
            "lines",
            "submitted_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        is_vendor = bool(request and request.user.is_vendor)
        # Commercial envelope stays sealed for evaluators until COMMERCIAL_REVIEW.
        if not is_vendor and not instance.event.commercial_visible_to_evaluators:
            for field in COMMERCIAL_FIELDS:
                data.pop(field, None)
        return data


class BidEvaluationSerializer(serializers.ModelSerializer):
    evaluator_email = serializers.CharField(source="evaluator.email", read_only=True)
    bid_number = serializers.CharField(source="bid.bid_number", read_only=True)

    class Meta:
        model = BidEvaluation
        fields = [
            "id",
            "event",
            "bid",
            "bid_number",
            "evaluator_email",
            "technical_score",
            "commercial_score",
            "weighted_total_score",
            "technical_evaluated_at",
            "commercial_evaluated_at",
            "comments",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.event.commercial_visible_to_evaluators:
            for field in ("commercial_score", "weighted_total_score", "commercial_evaluated_at"):
                data.pop(field, None)
        return data


class ClarificationSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(source="vendor.legal_name", read_only=True)
    event_number = serializers.CharField(source="event.event_number", read_only=True)

    class Meta:
        model = Clarification
        fields = [
            "id",
            "event",
            "event_number",
            "vendor",
            "vendor_name",
            "question",
            "answer",
            "status",
            "answered_at",
            "created_at",
        ]
        read_only_fields = fields


class NegotiationNoteSerializer(serializers.ModelSerializer):
    author_email = serializers.CharField(source="author.email", read_only=True)

    class Meta:
        model = NegotiationNote
        fields = ["id", "event", "bid", "author_email", "note", "created_at"]
        read_only_fields = fields


class AwardDecisionSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(source="winning_bid.vendor.legal_name", read_only=True)

    class Meta:
        model = AwardDecision
        fields = [
            "id",
            "event",
            "winning_bid",
            "vendor_name",
            "award_reason",
            "status",
            "recommended_by",
            "approved_by",
            "decided_at",
            "decision_comments",
            "created_at",
        ]
        read_only_fields = fields


# ----- action payloads -------------------------------------------------------------------


class InvitePayload(serializers.Serializer):
    vendor_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)


class ReasonPayload(serializers.Serializer):
    reason = serializers.CharField()


class AmendBidPayload(serializers.Serializer):
    amendment_reason = serializers.CharField()
    line_items = serializers.ListField(child=serializers.DictField(), allow_empty=False)
    proposal_summary = serializers.CharField(required=False, allow_blank=True, default="")
    technical_proposal = serializers.CharField(required=False, allow_blank=True, default="")
    commercial_proposal = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_line_items(self, value):
        from decimal import Decimal, InvalidOperation

        for idx, item in enumerate(value):
            price = item.get("quoted_unit_price")
            if price is None:
                raise serializers.ValidationError(
                    f"Line item {idx + 1} is missing quoted_unit_price."
                )
            try:
                d_price = Decimal(str(price))
                if d_price < Decimal("0.00"):
                    raise serializers.ValidationError(
                        f"Quoted unit price cannot be negative for line item {idx + 1}."
                    )
            except (InvalidOperation, TypeError, ValueError):
                raise serializers.ValidationError(
                    f"Invalid quoted unit price for line item {idx + 1}."
                )
            qty = item.get("quantity")
            if qty is not None:
                try:
                    d_qty = Decimal(str(qty))
                    if d_qty <= Decimal("0.00"):
                        raise serializers.ValidationError(
                            f"Quantity must be greater than zero for line item {idx + 1}."
                        )
                except (InvalidOperation, TypeError, ValueError):
                    raise serializers.ValidationError(f"Invalid quantity for line item {idx + 1}.")
        return value


class CommentsPayload(serializers.Serializer):
    comments = serializers.CharField(required=False, allow_blank=True, default="")


class EvaluationPayload(serializers.Serializer):
    bid_id = serializers.UUIDField()
    score = serializers.DecimalField(max_digits=5, decimal_places=2)
    comments = serializers.CharField(required=False, allow_blank=True, default="")


class RecommendAwardPayload(serializers.Serializer):
    bid_id = serializers.UUIDField()
    award_reason = serializers.CharField()


class NegotiationPayload(serializers.Serializer):
    bid_id = serializers.UUIDField()
    note = serializers.CharField()


class GeneratePOPayload(serializers.Serializer):
    cost_center_id = serializers.UUIDField(required=False, allow_null=True)


class AnswerPayload(serializers.Serializer):
    answer = serializers.CharField()
