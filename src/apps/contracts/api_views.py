import logging
import mimetypes
import os

from django.core.exceptions import ValidationError
from django.db import models
from django.http import FileResponse
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.audit.models import AuditLog

from .models import Contract, ContractAlert, ContractDocument, ContractMilestone, ContractObligation
from .permissions import (
    CanBusinessApproveContract,
    CanManageContract,
    CanRenewOrTerminateContract,
    CanViewContract,
    IsLegalManager,
    IsNotAuditor,
)
from .selectors import get_contracts_qs
from .serializers import (
    ContractAlertSerializer,
    ContractAmendSerializer,
    ContractDocumentSerializer,
    ContractMilestoneSerializer,
    ContractObligationSerializer,
    ContractSerializer,
    ContractVersionSerializer,
)
from .services import (
    add_contract_milestone_service,
    add_contract_obligation_service,
    approve_business_service,
    approve_legal_review_service,
    complete_contract_milestone_service,
    create_contract_service,
    create_contract_version_service,
    fulfill_contract_obligation_service,
    reject_legal_review_service,
    renew_contract_service,
    submit_for_legal_review_service,
    terminate_contract_service,
    upload_contract_document_service,
)

logger = logging.getLogger(__name__)


def _clean_error_message(exc):
    if hasattr(exc, "messages") and exc.messages:
        return exc.messages[0]
    if hasattr(exc, "message_dict") and exc.message_dict:
        first_val = next(iter(exc.message_dict.values()))
        return first_val[0] if isinstance(first_val, list) and first_val else str(first_val)
    msg = str(exc)
    if (msg.startswith("['") and msg.endswith("']")) or (
        msg.startswith('["') and msg.endswith('"]')
    ):
        return msg[2:-2]
    return msg


class ContractViewSet(viewsets.ModelViewSet):
    serializer_class = ContractSerializer
    permission_classes = [IsAuthenticated, CanManageContract, CanViewContract]

    def get_serializer_class(self):
        if getattr(self, "action", None) == "amend":
            return ContractAmendSerializer
        return super().get_serializer_class()

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if getattr(self, "action", None) == "list":
            ctx["_termination_logs_by_id"] = {}
        return ctx

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        items = list(page) if page is not None else list(queryset)
        terminated_ids = [str(c.id) for c in items if c.status == Contract.STATUS_TERMINATED]
        term_logs = {}
        if terminated_ids:
            for log in AuditLog.objects.filter(
                target_model="Contract",
                target_object_id__in=terminated_ids,
                new_state__status=Contract.STATUS_TERMINATED,
            ).order_by("-timestamp"):
                term_logs.setdefault(log.target_object_id, log)
        ctx = self.get_serializer_context()
        ctx["_termination_logs_by_id"] = term_logs
        for cid in terminated_ids:
            ctx["_termination_logs_by_id"].setdefault(cid, None)
        serializer = self.get_serializer(items, many=True, context=ctx)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def get_queryset(self):
        status_param = self.request.query_params.get("status", "").strip().upper()
        if status_param:
            valid_statuses = [choice[0] for choice in Contract.STATUS_CHOICES]
            if status_param not in valid_statuses:
                raise serializers.ValidationError(
                    {
                        "status": [
                            f"Invalid status '{status_param}'. Valid choices are: {', '.join(valid_statuses)}"
                        ]
                    }
                )
        search_param = self.request.query_params.get("search", "").strip()
        return get_contracts_qs(
            user=self.request.user, status=status_param or None, search=search_param or None
        )

    def perform_create(self, serializer):
        role_code = getattr(self.request.user, "role_code", None) or (
            self.request.user.role.code if getattr(self.request.user, "role", None) else None
        )
        if role_code == "AUDITOR":
            raise PermissionDenied(
                "Permission Denied: Compliance Auditors hold strictly read-only permissions and cannot draft contracts."
            )
        data = serializer.validated_data
        contract = create_contract_service(
            title=data["title"],
            vendor=data["vendor"],
            contract_value=data.get("contract_value", 0),
            start_date=data["start_date"],
            end_date=data["end_date"],
            contract_owner=self.request.user,
            renewal_notice_days=data.get("renewal_notice_days", 30),
            sourcing_event=data.get("sourcing_event"),
            po=data.get("po"),
        )
        serializer.instance = contract

    def perform_update(self, serializer):
        instance = self.get_object()
        if instance.status != Contract.STATUS_DRAFT:
            raise serializers.ValidationError(
                {
                    "status": [
                        f"Contracts in '{instance.status}' status cannot be edited directly. Use contract amendment versioning."
                    ]
                }
            )
        serializer.save()

    def perform_destroy(self, instance):
        if getattr(self.request.user, "role", None) == "LEGAL_MANAGER":
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied(
                "Permission Denied: Legal Manager cannot delete contracts."
            )
        if instance.status != Contract.STATUS_DRAFT:
            raise serializers.ValidationError(
                {
                    "status": [
                        f"Contracts in '{instance.status}' status cannot be deleted. Terminate or archive the contract instead."
                    ]
                }
            )
        instance.delete()

    @action(detail=True, methods=["post"], url_path="submit-legal")
    def submit_legal(self, request, pk=None):
        contract = self.get_object()
        notes = request.data.get("notes", "")
        try:
            contract = submit_for_legal_review_service(
                contract=contract, user=request.user, notes=notes
            )
            return Response(ContractSerializer(contract).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_TRANSITION", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(
        detail=True,
        methods=["post"],
        url_path="legal-approve",
        permission_classes=[IsAuthenticated, IsLegalManager],
    )
    def legal_approve(self, request, pk=None):
        contract = self.get_object()
        notes = request.data.get("notes", "")
        try:
            contract = approve_legal_review_service(
                contract=contract, user=request.user, notes=notes
            )
            return Response(ContractSerializer(contract).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_TRANSITION", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(
        detail=True,
        methods=["post"],
        url_path="legal-reject",
        permission_classes=[IsAuthenticated, IsLegalManager],
    )
    def legal_reject(self, request, pk=None):
        contract = self.get_object()
        reason = request.data.get("reason", "")
        if not reason:
            return Response(
                {"error": {"code": "MISSING_PARAM", "message": "Rejection reason required"}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            contract = reject_legal_review_service(
                contract=contract, user=request.user, reason=reason
            )
            return Response(ContractSerializer(contract).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_TRANSITION", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(
        detail=True,
        methods=["post"],
        url_path="business-approve",
        permission_classes=[IsAuthenticated, CanBusinessApproveContract],
    )
    def business_approve(self, request, pk=None):
        contract = self.get_object()
        notes = request.data.get("notes", "")
        try:
            contract = approve_business_service(contract=contract, user=request.user, notes=notes)
            return Response(ContractSerializer(contract).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_TRANSITION", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @extend_schema(
        summary="Amend Contract",
        description="Creates a new versioned contract amendment without overwriting prior contract terms.",
        request=ContractAmendSerializer,
        responses={
            201: ContractVersionSerializer,
            400: OpenApiResponse(
                description="Missing required amendment fields or invalid contract status."
            ),
            403: OpenApiResponse(description="Permission denied."),
        },
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="amend",
        permission_classes=[IsAuthenticated, CanViewContract, IsNotAuditor, CanManageContract],
    )
    def amend(self, request, pk=None):
        contract = self.get_object()
        if contract.status in [
            Contract.STATUS_DRAFT,
            Contract.STATUS_TERMINATED,
            Contract.STATUS_EXPIRED,
        ]:
            return Response(
                {
                    "error": {
                        "code": "INVALID_AMENDMENT",
                        "message": f"Contracts in status '{contract.status}' cannot be amended.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        summary = (
            request.data.get("amendment_summary")
            or request.data.get("summary")
            or request.data.get("reason")
            or request.data.get("title")
        )
        value = request.data.get("contract_value")
        start_date = request.data.get("start_date")
        end_date = request.data.get("end_date")

        if (
            not summary
            or not str(summary).strip()
            or value in (None, "")
            or not start_date
            or not end_date
        ):
            return Response(
                {
                    "error": {
                        "code": "MISSING_PARAM",
                        "message": "All amendment fields are required",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        amend_serializer = ContractAmendSerializer(
            data={
                "amendment_summary": str(summary).strip(),
                "contract_value": value,
                "start_date": start_date,
                "end_date": end_date,
            }
        )
        if not amend_serializer.is_valid():
            return Response(
                {
                    "error": {
                        "code": "INVALID_AMENDMENT",
                        "message": _clean_error_message(
                            next(iter(amend_serializer.errors.values()))[0]
                            if isinstance(amend_serializer.errors, dict) and amend_serializer.errors
                            else "Invalid contract amendment payload."
                        ),
                        "details": amend_serializer.errors,
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated = amend_serializer.validated_data
        try:
            version = create_contract_version_service(
                contract=contract,
                user=request.user,
                amendment_summary=validated["amendment_summary"],
                contract_value=validated["contract_value"],
                start_date=validated["start_date"],
                end_date=validated["end_date"],
            )
            return Response(ContractVersionSerializer(version).data, status=status.HTTP_201_CREATED)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_AMENDMENT", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["get"], url_path="versions")
    def versions(self, request, pk=None):
        contract = self.get_object()
        version_records = contract.versions.all().order_by("-version_number")
        return Response(
            ContractVersionSerializer(version_records, many=True).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="add-milestone")
    def add_milestone(self, request, pk=None):
        contract = self.get_object()
        if contract.status in [Contract.STATUS_TERMINATED, Contract.STATUS_EXPIRED]:
            return Response(
                {
                    "error": {
                        "code": "INVALID_MILESTONE",
                        "message": f"Cannot add milestones to a {contract.status.lower()} contract.",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        title = request.data.get("title")
        due_date = request.data.get("due_date")
        amount = request.data.get("amount", 0)

        if not title or not due_date:
            return Response(
                {
                    "error": {
                        "code": "MISSING_PARAM",
                        "message": "Both title and due_date are required",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            milestone = add_contract_milestone_service(
                contract=contract, title=title, due_date=due_date, amount=amount, user=request.user
            )
            return Response(
                ContractMilestoneSerializer(milestone).data, status=status.HTTP_201_CREATED
            )
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_MILESTONE", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="complete-milestone/(?P<milestone_id>[^/.]+)")
    def complete_milestone(self, request, pk=None, milestone_id=None):
        contract = self.get_object()
        try:
            milestone = ContractMilestone.objects.get(id=milestone_id, contract=contract)
            milestone = complete_contract_milestone_service(milestone=milestone, user=request.user)
            return Response(ContractMilestoneSerializer(milestone).data, status=status.HTTP_200_OK)
        except ContractMilestone.DoesNotExist:
            return Response(
                {"error": {"code": "NOT_FOUND", "message": "Milestone record not found"}},
                status=status.HTTP_404_NOT_FOUND,
            )

    @action(detail=True, methods=["post"], url_path="add-obligation")
    def add_obligation(self, request, pk=None):
        contract = self.get_object()
        title = request.data.get("title")
        responsible_party = request.data.get("responsible_party", "VENDOR")
        due_date = request.data.get("due_date")

        if not title or not due_date:
            return Response(
                {
                    "error": {
                        "code": "MISSING_PARAM",
                        "message": "Both title and due_date are required",
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            obligation = add_contract_obligation_service(
                contract=contract,
                title=title,
                responsible_party=responsible_party,
                due_date=due_date,
                user=request.user,
            )
            return Response(
                ContractObligationSerializer(obligation).data, status=status.HTTP_201_CREATED
            )
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_OBLIGATION", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="fulfill-obligation/(?P<obligation_id>[^/.]+)")
    def fulfill_obligation(self, request, pk=None, obligation_id=None):
        contract = self.get_object()
        try:
            obligation = ContractObligation.objects.get(id=obligation_id, contract=contract)
            obligation = fulfill_contract_obligation_service(
                obligation=obligation, user=request.user
            )
            return Response(
                ContractObligationSerializer(obligation).data, status=status.HTTP_200_OK
            )
        except ContractObligation.DoesNotExist:
            return Response(
                {"error": {"code": "NOT_FOUND", "message": "Obligation record not found"}},
                status=status.HTTP_404_NOT_FOUND,
            )

    @action(detail=True, methods=["get"], url_path="milestones")
    def milestones(self, request, pk=None):
        contract = self.get_object()
        milestone_records = contract.milestones.all().order_by("due_date")
        return Response(
            ContractMilestoneSerializer(milestone_records, many=True).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="obligations")
    def obligations(self, request, pk=None):
        contract = self.get_object()
        obligation_records = contract.obligations.all().order_by("due_date")
        return Response(
            ContractObligationSerializer(obligation_records, many=True).data,
            status=status.HTTP_200_OK,
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="renew",
        permission_classes=[IsAuthenticated, CanRenewOrTerminateContract],
    )
    def renew(self, request, pk=None):
        contract = self.get_object()
        new_end_date = request.data.get("new_end_date")
        new_value = request.data.get("new_value")
        notes = request.data.get("notes", "")
        if not new_end_date:
            return Response(
                {"error": {"code": "MISSING_PARAM", "message": "new_end_date is required"}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            contract = renew_contract_service(
                contract=contract,
                user=request.user,
                new_end_date=new_end_date,
                new_value=new_value,
                notes=notes,
            )
            return Response(ContractSerializer(contract).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_RENEWAL", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(
        detail=True,
        methods=["post"],
        url_path="terminate",
        permission_classes=[IsAuthenticated, CanRenewOrTerminateContract],
    )
    def terminate(self, request, pk=None):
        contract = self.get_object()
        reason = request.data.get("reason", "")
        if not reason:
            return Response(
                {"error": {"code": "MISSING_PARAM", "message": "Termination reason is required"}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            contract = terminate_contract_service(
                contract=contract, user=request.user, reason=reason
            )
            return Response(ContractSerializer(contract).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_TERMINATION", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["post"], url_path="upload-document")
    def upload_document(self, request, pk=None):
        contract = self.get_object()
        title = request.data.get("title")
        file_obj = request.FILES.get("file") or request.data.get("file")

        if not title or not file_obj:
            return Response(
                {"error": {"code": "MISSING_PARAM", "message": "Both title and file are required"}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            document = upload_contract_document_service(
                contract=contract,
                user=request.user,
                title=title,
                file=file_obj,
            )
            return Response(
                ContractDocumentSerializer(document).data, status=status.HTTP_201_CREATED
            )
        except ValidationError as e:
            return Response(
                {"error": {"code": "INVALID_DOCUMENT", "message": _clean_error_message(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=True, methods=["get"], url_path="documents")
    def documents(self, request, pk=None):
        contract = self.get_object()
        documents = contract.documents.all().order_by("-created_at")
        return Response(
            ContractDocumentSerializer(documents, many=True).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="documents/(?P<document_id>[^/.]+)/download")
    def download_document(self, request, pk=None, document_id=None):
        contract = self.get_object()
        try:
            document = ContractDocument.objects.get(id=document_id, contract=contract)
        except (ContractDocument.DoesNotExist, ValueError):
            return Response(
                {"error": {"code": "NOT_FOUND", "message": "Contract document not found"}},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not document.file or not getattr(document.file, "name", ""):
            return Response(
                {
                    "error": {
                        "code": "FILE_NOT_FOUND",
                        "message": "Document file not found on storage",
                    }
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        safe_filename = (
            os.path.basename(document.file.name).replace("\r", "").replace("\n", "")
            or f"contract_document_{document.id}"
        )
        content_type, _ = mimetypes.guess_type(safe_filename)

        try:
            file_handle = document.file.open("rb")
        except (FileNotFoundError, ValueError):
            return Response(
                {
                    "error": {
                        "code": "FILE_NOT_FOUND",
                        "message": "Document file not found on storage",
                    }
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception:
            logger.error(
                "Storage error opening ContractDocument %s via API.",
                document.id,
                exc_info=True,
            )
            return Response(
                {
                    "error": {
                        "code": "STORAGE_ERROR",
                        "message": "Document storage is temporarily unavailable",
                    }
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            AuditLog.objects.create(
                actor=request.user,
                action=AuditLog.ACTION_EXPORT,
                target_model="ContractDocument",
                target_object_id=str(document.id),
                new_state={
                    "document_title": document.title,
                    "file_name": safe_filename,
                },
            )
        except Exception:
            file_handle.close()
            raise

        return FileResponse(
            file_handle,
            as_attachment=True,
            filename=safe_filename,
            content_type=content_type or "application/octet-stream",
        )

    @action(detail=False, methods=["get"], url_path="alerts")
    def alerts(self, request):
        """List all contract alerts across all contracts visible to the user."""
        contract_ids = self.get_queryset().values_list("id", flat=True)
        alerts_qs = ContractAlert.objects.filter(contract_id__in=contract_ids).order_by(
            "-triggered_at"
        )
        return Response(
            ContractAlertSerializer(alerts_qs, many=True).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["get"], url_path="renewals")
    def renewals(self, request):
        """List contracts in RENEWAL_DUE status or within their renewal notice window."""
        from django.utils import timezone

        today = timezone.now().date()
        qs = (
            self.get_queryset()
            .filter(
                models.Q(status=Contract.STATUS_RENEWAL_DUE)
                | models.Q(
                    status=Contract.STATUS_ACTIVE,
                    end_date__lte=today + timezone.timedelta(days=90),
                )
            )
            .order_by("end_date")
        )
        return Response(
            ContractSerializer(qs, many=True).data,
            status=status.HTTP_200_OK,
        )
