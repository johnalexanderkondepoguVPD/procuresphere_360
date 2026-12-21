from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from apps.accounts.models import Role
from apps.audit.permissions import AuditorReadOnlyPermission

from .models import Notification
from .selectors import scope_notifications_for_user

HIGH_PRIORITY_TYPES = [
    Notification.TYPE_APPROVAL_REQUIRED,
    Notification.TYPE_EXCEPTION_RAISED,
    Notification.TYPE_BID_DEADLINE,
    Notification.TYPE_KYC_REQUEST,
    Notification.TYPE_CONTRACT_EXPIRATION,
    Notification.TYPE_CONTRACT_MILESTONE,
    Notification.TYPE_CONTRACT_OBLIGATION,
]


class NotificationSerializer(serializers.ModelSerializer):
    def validate_target_url(self, value):
        if not value:
            return ""
        val = value.strip()
        if "://" in val or not val.startswith("/"):
            raise serializers.ValidationError(
                "Target URL must be a relative internal URL path starting with '/'."
            )
        return val

    def validate(self, attrs):
        if self.instance and "recipient" in attrs:
            if attrs["recipient"] != self.instance.recipient:
                raise serializers.ValidationError(
                    {"recipient": "Notification recipient cannot be changed once assigned."}
                )
        return attrs

    recipient = serializers.PrimaryKeyRelatedField(
        queryset=Notification._meta.get_field("recipient").remote_field.model.objects.all(),
        required=False,
        allow_null=True,
    )
    recipient_email = serializers.CharField(source="recipient.email", read_only=True)
    notification_type_display = serializers.CharField(
        source="get_notification_type_display", read_only=True
    )
    is_high_priority = serializers.SerializerMethodField()
    read = serializers.BooleanField(source="is_read", required=False)
    read_at = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = [
            "id",
            "recipient",
            "recipient_email",
            "notification_type",
            "notification_type_display",
            "title",
            "message",
            "is_read",
            "read",
            "read_at",
            "target_url",
            "is_high_priority",
            "created_at",
            "updated_at",
        ]

    def get_read_at(self, obj):
        if not obj.is_read:
            return None
        return obj.created_at.isoformat()

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        if isinstance(ret.get("title"), str):
            ret["title"] = ret["title"].replace("$", "₹")
        if isinstance(ret.get("message"), str):
            ret["message"] = ret["message"].replace("$", "₹")
        return ret

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "Invalid payload format. Expected a JSON object of key-value pairs, but received a list."
                    ]
                }
            )
        allowed_fields = {
            "recipient",
            "notification_type",
            "type",
            "title",
            "message",
            "is_read",
            "read",
            "target_url",
            "is_high_priority",
            "read_at",
        }
        unknown_fields = [k for k in data.keys() if k not in allowed_fields]
        if unknown_fields:
            raise serializers.ValidationError(
                {field: f"Unknown or disallowed field: {field}." for field in unknown_fields}
            )

        data_copy = data.copy() if hasattr(data, "copy") else dict(data)
        if "type" in data_copy and "notification_type" not in data_copy:
            data_copy["notification_type"] = data_copy["type"]
        if "read" in data_copy and "is_read" not in data_copy:
            data_copy["is_read"] = data_copy["read"]
        if "recipient" in data_copy and str(data_copy["recipient"]).lower() == "self":
            request = self.context.get("request")
            if request and request.user:
                data_copy["recipient"] = request.user.pk
        return super().to_internal_value(data_copy)

    def get_is_high_priority(self, obj):
        return obj.notification_type in HIGH_PRIORITY_TYPES


class NotificationViewSet(viewsets.ModelViewSet):
    queryset = Notification.objects.select_related("recipient").all()
    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated, AuditorReadOnlyPermission]
    search_fields = ["title", "message"]
    ordering_fields = ["created_at", "is_read", "notification_type"]

    def perform_create(self, serializer):
        role_code = getattr(self.request.user, "role_code", None) or (
            self.request.user.role.code if getattr(self.request.user, "role", None) else None
        )
        if role_code == Role.AUDITOR and not getattr(self.request.user, "is_superuser", False):
            raise PermissionDenied(
                "Permission Denied: Read-only Compliance Auditors cannot create notifications."
            )
        recipient = serializer.validated_data.get("recipient")
        if recipient and recipient != self.request.user:
            raise PermissionDenied(
                "Permission Denied: Users cannot push notifications to other recipients."
            )
        serializer.save(recipient=recipient or self.request.user)

    def get_queryset(self):
        user = self.request.user
        qs = scope_notifications_for_user(self.queryset.filter(recipient=user), user).order_by(
            "-created_at"
        )

        # Filter by read status
        is_read_param = (
            (
                self.request.query_params.get("is_read")
                or self.request.query_params.get("read")
                or ""
            )
            .strip()
            .lower()
        )
        if is_read_param in ["true", "1", "yes"]:
            qs = qs.filter(is_read=True)
        elif is_read_param in ["false", "0", "no"]:
            qs = qs.filter(is_read=False)

        # Filter by notification type
        type_param = self.request.query_params.get("type") or self.request.query_params.get(
            "notification_type"
        )
        if type_param:
            qs = qs.filter(notification_type=type_param.strip().upper())

        # Filter by priority
        priority_param = self.request.query_params.get("priority", "").strip().upper()
        if priority_param == "HIGH":
            qs = qs.filter(notification_type__in=HIGH_PRIORITY_TYPES)
        elif priority_param == "NORMAL":
            qs = qs.exclude(notification_type__in=HIGH_PRIORITY_TYPES)

        # Filter by search query
        search_query = self.request.query_params.get("search", "").strip()
        if search_query:
            qs = qs.filter(Q(title__icontains=search_query) | Q(message__icontains=search_query))

        # Sort
        sort_by = self.request.query_params.get("sort_by", "").strip()
        if sort_by in ["created_at", "-created_at", "is_read", "-is_read"]:
            qs = qs.order_by(sort_by)

        return qs

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """
        GET /api/v1/notifications/summary/
        Returns live KPI counters for the user's notification inbox.
        """
        user = request.user
        base_qs = scope_notifications_for_user(Notification.objects.filter(recipient=user), user)

        agg = base_qs.aggregate(
            total=Count("id"),
            unread=Count("id", filter=Q(is_read=False)),
            read=Count("id", filter=Q(is_read=True)),
            high_priority=Count(
                "id", filter=Q(notification_type__in=HIGH_PRIORITY_TYPES, is_read=False)
            ),
            actionable=Count("id", filter=~Q(target_url="")),
        )
        total_count = agg["total"] or 0
        unread_count = agg["unread"] or 0
        read_count = agg["read"] or 0
        high_priority_count = agg["high_priority"] or 0
        actionable_count = agg["actionable"] or 0

        type_counts = dict(base_qs.values_list("notification_type").annotate(c=Count("id")))

        return Response(
            {
                "total_count": total_count,
                "unread_count": unread_count,
                "read_count": read_count,
                "high_priority_count": high_priority_count,
                "actionable_count": actionable_count,
                "type_distribution": type_counts,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True, methods=["post"], url_path="mark-read", permission_classes=[IsAuthenticated]
    )
    def mark_read(self, request, pk=None):
        """
        POST /api/v1/notifications/<uuid:pk>/mark-read/
        Marks a specific notification as read.
        """
        notification = self.get_object()
        notification.is_read = True
        notification.save(update_fields=["is_read", "updated_at"])
        return Response(
            {
                "message": "Notification marked as read.",
                "id": str(notification.id),
                "is_read": True,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True, methods=["post"], url_path="mark-unread", permission_classes=[IsAuthenticated]
    )
    def mark_unread(self, request, pk=None):
        """
        POST /api/v1/notifications/<uuid:pk>/mark-unread/
        Marks a specific notification as unread.
        """
        notification = self.get_object()
        notification.is_read = False
        notification.save(update_fields=["is_read", "updated_at"])
        return Response(
            {
                "message": "Notification marked as unread.",
                "id": str(notification.id),
                "is_read": False,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["post"],
        url_path="mark-all-read",
        permission_classes=[IsAuthenticated],
    )
    def mark_all_read(self, request):
        """
        POST /api/v1/notifications/mark-all-read/
        Marks all notifications for the authenticated user as read.
        """
        updated_count = scope_notifications_for_user(
            Notification.objects.filter(recipient=request.user, is_read=False),
            request.user,
        ).update(is_read=True, updated_at=timezone.now())
        return Response(
            {"message": f"Successfully marked {updated_count} notification(s) as read."},
            status=status.HTTP_200_OK,
        )


router = DefaultRouter()
router.register(r"", NotificationViewSet, basename="notification")

urlpatterns = router.urls
