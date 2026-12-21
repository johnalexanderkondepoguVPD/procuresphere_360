from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import Role

from .models import Vendor, VendorDocument


def scope_vendors_queryset(qs, user=None):
    if not user:
        return qs
    role_code = getattr(user, "role_code", None) or (
        user.role.code if getattr(user, "role", None) else None
    )
    if role_code == Role.VENDOR_USER:
        # Vendor portal users are scoped by their own vendor record in vendor_dashboard_views
        return qs
    if getattr(user, "is_superuser", False):
        return qs
    scoped_org = getattr(user, "effective_organization", None)
    if scoped_org:
        # Multi-tenant isolation: organizations only see their own vendors.
        # Primary HPE tenant also sees legacy unassigned vendors (organization=None, created_by=None).
        is_hpe_org = getattr(scoped_org, "code", "") in [
            "ORG-HPE-01",
            "HPE-GLOBAL",
        ] or "Hewlett Packard" in getattr(scoped_org, "name", "")
        org_filter = Q(organization=scoped_org) | (
            Q(organization__isnull=True) & Q(created_by__organization=scoped_org)
        )
        if is_hpe_org:
            org_filter |= Q(organization__isnull=True, created_by__isnull=True)
        return qs.filter(org_filter)
    if getattr(user, "is_staff", False):
        return qs
    if role_code in [
        Role.PROC_MGR,
        Role.PROC_EXEC,
        Role.AUDITOR,
        Role.SUPER_ADMIN,
        Role.FINANCE_AP,
        Role.LEGAL_MGR,
    ]:
        return qs
    return qs.none()


def get_all_vendors(user=None):
    qs = Vendor.objects.select_related("category").order_by("-created_at")
    return scope_vendors_queryset(qs, user)


def get_all_active_vendors(user=None):
    qs = (
        Vendor.objects.select_related("category")
        .filter(status=Vendor.STATUS_ACTIVE)
        .order_by("legal_name")
    )
    return scope_vendors_queryset(qs, user)


def get_vendor_by_id(vendor_id, user=None):
    qs = (
        Vendor.objects.select_related("category")
        .prefetch_related("documents", "contacts", "risk_records")
        .filter(id=vendor_id)
    )
    return scope_vendors_queryset(qs, user).first()


def get_vendors_by_status(status_code, user=None):
    qs = (
        Vendor.objects.select_related("category").filter(status=status_code).order_by("-created_at")
    )
    return scope_vendors_queryset(qs, user)


def get_vendor_documents(vendor_id):
    return (
        VendorDocument.objects.select_related("verified_by")
        .filter(vendor_id=vendor_id)
        .order_by("-created_at")
    )


def _vendor_subq_count(qs):
    from django.db.models import Count, IntegerField, Subquery, Value
    from django.db.models.functions import Coalesce

    return Coalesce(
        Subquery(
            qs.order_by()
            .annotate(_g=Value(1))
            .values("_g")
            .annotate(_c=Count("pk"))
            .values("_c")[:1],
            output_field=IntegerField(),
        ),
        Value(0),
    )


def get_vendor_dashboard_metrics(
    vendor, user=None, *, sync_windows=True, include_onboarding_counts=False
):
    """
    Computes real backend metrics for the Vendor Dashboard.
    Zero hardcoded values.
    """
    from apps.notifications.models import Notification
    from apps.orders.models import PurchaseOrder
    from apps.sourcing.models import BidInvite, Clarification, SourcingEvent, VendorBid
    from apps.sourcing.services import sync_all_event_windows

    if not vendor:
        result = {
            "active_rfq_invitations": 0,
            "bids_in_draft": 0,
            "submitted_bids": 0,
            "upcoming_deadlines": 0,
            "pending_clarifications": 0,
            "pos_requiring_ack": 0,
            "active_pos": 0,
            "kyc_compliance_status": "DRAFT",
            "unread_notifications": 0,
        }
        if include_onboarding_counts:
            result["_onboarding_counts"] = {
                "contacts_count": 0,
                "docs_count": 0,
                "verified_docs_count": 0,
            }
        return result

    now = timezone.now()
    if sync_windows:
        try:
            sync_all_event_windows(now=now)
        except Exception:
            pass

    from django.db.models import IntegerField, OuterRef, Value

    active_invite_qs = BidInvite.objects.filter(
        vendor_id=OuterRef("pk"),
        event__status__in=[SourcingEvent.STATUS_BID_WINDOW, SourcingEvent.STATUS_PUBLISHED],
        event__bid_end_date__gte=now,
    )
    upcoming_invite_qs = BidInvite.objects.filter(
        vendor_id=OuterRef("pk"),
        event__status__in=[SourcingEvent.STATUS_BID_WINDOW, SourcingEvent.STATUS_PUBLISHED],
        event__bid_end_date__gte=now,
        event__bid_end_date__lte=now + timedelta(days=7),
    )
    draft_bids_qs = VendorBid.objects.filter(
        vendor_id=OuterRef("pk"),
        status=VendorBid.STATUS_DRAFT,
    )
    submitted_bids_qs = VendorBid.objects.filter(
        vendor_id=OuterRef("pk"),
        status__in=[
            VendorBid.STATUS_SUBMITTED,
            VendorBid.STATUS_AMENDED,
            VendorBid.STATUS_AWARDED,
            VendorBid.STATUS_NOT_AWARDED,
        ],
    )
    clarif_qs = Clarification.objects.filter(
        vendor_id=OuterRef("pk"),
        status="PENDING",
    )
    po_ack_qs = PurchaseOrder.objects.filter(
        vendor_id=OuterRef("pk"),
        status=PurchaseOrder.STATUS_ISSUED,
    )
    po_active_qs = PurchaseOrder.objects.filter(
        vendor_id=OuterRef("pk"),
        status__in=[
            PurchaseOrder.STATUS_ISSUED,
            PurchaseOrder.STATUS_ACKNOWLEDGED,
            PurchaseOrder.STATUS_PARTIAL_RECEIPT,
        ],
    )
    notif_expr = (
        _vendor_subq_count(Notification.objects.filter(recipient=user, is_read=False))
        if (user and user.is_authenticated)
        else Value(0, output_field=IntegerField())
    )

    annotations = {
        "active_rfq_invitations": _vendor_subq_count(active_invite_qs),
        "bids_in_draft": _vendor_subq_count(draft_bids_qs),
        "submitted_bids": _vendor_subq_count(submitted_bids_qs),
        "upcoming_deadlines": _vendor_subq_count(upcoming_invite_qs),
        "pending_clarifications": _vendor_subq_count(clarif_qs),
        "pos_requiring_ack": _vendor_subq_count(po_ack_qs),
        "active_pos": _vendor_subq_count(po_active_qs),
        "unread_notifications": notif_expr,
    }
    if include_onboarding_counts:
        from .models import VendorContact, VendorDocument

        annotations["contacts_count"] = _vendor_subq_count(
            VendorContact.objects.filter(vendor_id=OuterRef("pk"))
        )
        annotations["docs_count"] = _vendor_subq_count(
            VendorDocument.objects.filter(vendor_id=OuterRef("pk"))
        )
        annotations["verified_docs_count"] = _vendor_subq_count(
            VendorDocument.objects.filter(vendor_id=OuterRef("pk"), is_verified=True)
        )

    stats = Vendor.objects.filter(pk=vendor.pk).values("pk").annotate(**annotations).first() or {}

    result = {
        "active_rfq_invitations": stats.get("active_rfq_invitations", 0),
        "bids_in_draft": stats.get("bids_in_draft", 0),
        "submitted_bids": stats.get("submitted_bids", 0),
        "upcoming_deadlines": stats.get("upcoming_deadlines", 0),
        "pending_clarifications": stats.get("pending_clarifications", 0),
        "pos_requiring_ack": stats.get("pos_requiring_ack", 0),
        "active_pos": stats.get("active_pos", 0),
        "kyc_compliance_status": vendor.status,
        "unread_notifications": stats.get("unread_notifications", 0),
    }
    if include_onboarding_counts:
        result["_onboarding_counts"] = {
            "contacts_count": stats.get("contacts_count", 0),
            "docs_count": stats.get("docs_count", 0),
            "verified_docs_count": stats.get("verified_docs_count", 0),
        }
    return result


# ==============================================================================
# VENDOR GOVERNANCE (internal procurement view)
# ==============================================================================


def get_governance_vendor_queryset(user=None):
    from .filters import annotate_governance

    qs = annotate_governance(Vendor.objects.select_related("category")).order_by("-updated_at")
    return scope_vendors_queryset(qs, user)


def get_governance_metrics(user=None) -> dict:
    """Database-backed governance KPIs (single aggregate query + two subquery counts)."""
    from .filters import PERFORMANCE_ISSUE_THRESHOLD, annotate_governance
    from .models import VendorRiskRecord

    base_qs = scope_vendors_queryset(Vendor.objects.all(), user)

    from django.db.models import Exists, OuterRef

    from .models import VendorDocument

    today = timezone.now().date()
    rows = list(
        annotate_governance(base_qs)
        .annotate(
            has_expired_doc=Exists(
                VendorDocument.objects.filter(vendor=OuterRef("pk"), expiry_date__lt=today)
            )
        )
        .values_list("status", "latest_risk_level", "latest_composite_score", "has_expired_doc")
    )

    pending_statuses = {Vendor.STATUS_SUBMITTED, Vendor.STATUS_KYC_REVIEW, Vendor.STATUS_APPROVED}
    total = len(rows)
    active = 0
    pending_review = 0
    on_hold = 0
    suspended = 0
    high_risk = 0
    performance_issues = 0
    requiring_attention = 0

    for st, risk, score, has_exp in rows:
        if st == Vendor.STATUS_ACTIVE:
            active += 1
        elif st in pending_statuses:
            pending_review += 1
        elif st == Vendor.STATUS_ON_HOLD:
            on_hold += 1
        elif st == Vendor.STATUS_SUSPENDED:
            suspended += 1

        is_hr = risk == VendorRiskRecord.RISK_LEVEL_HIGH
        is_perf = score is not None and score < PERFORMANCE_ISSUE_THRESHOLD
        if is_hr:
            high_risk += 1
        if is_perf:
            performance_issues += 1
        if (
            is_hr
            or is_perf
            or (st == Vendor.STATUS_ACTIVE and has_exp)
            or st == Vendor.STATUS_ON_HOLD
        ):
            requiring_attention += 1

    return {
        "total": total,
        "active": active,
        "pending_review": pending_review,
        "on_hold": on_hold,
        "suspended": suspended,
        "high_risk": high_risk,
        "performance_issues": performance_issues,
        "requiring_attention": requiring_attention,
    }


def get_vendor_open_transactions(vendor) -> dict:
    """
    Open sourcing / bid / PO exposure for a vendor; shown before hold/suspension
    (PRD 4.2 edge case: suspension while open sourcing or PO transactions exist).
    """
    from apps.orders.models import PurchaseOrder
    from apps.sourcing.models import BidInvite, SourcingEvent, VendorBid

    open_event_statuses = [
        SourcingEvent.STATUS_DRAFT,
        SourcingEvent.STATUS_PUBLISHED,
        SourcingEvent.STATUS_BID_WINDOW,
        SourcingEvent.STATUS_TECHNICAL_REVIEW,
        SourcingEvent.STATUS_COMMERCIAL_REVIEW,
        SourcingEvent.STATUS_AWARD_APPROVAL,
    ]
    invites = BidInvite.objects.filter(
        vendor=vendor, event__status__in=open_event_statuses
    ).select_related("event")
    bids = VendorBid.objects.filter(
        vendor=vendor,
        event__status__in=open_event_statuses,
        status__in=[VendorBid.STATUS_DRAFT, VendorBid.STATUS_SUBMITTED, VendorBid.STATUS_AMENDED],
    ).select_related("event")
    pending_awards = SourcingEvent.objects.filter(
        status=SourcingEvent.STATUS_AWARD_APPROVAL,
        award_decisions__status="PENDING",
        award_decisions__winning_bid__vendor=vendor,
    )
    open_pos = PurchaseOrder.objects.filter(
        vendor=vendor,
        status__in=[
            PurchaseOrder.STATUS_DRAFT,
            PurchaseOrder.STATUS_APPROVAL,
            PurchaseOrder.STATUS_ISSUED,
            PurchaseOrder.STATUS_ACKNOWLEDGED,
            PurchaseOrder.STATUS_PARTIAL_RECEIPT,
        ],
    )
    return {
        "open_invitations": list(invites),
        "open_bids": list(bids),
        "pending_awards": list(pending_awards),
        "open_pos": list(open_pos),
        "summary": {
            "open_invitations": invites.count(),
            "open_bids": bids.count(),
            "pending_awards": pending_awards.count(),
            "open_pos": open_pos.count(),
        },
    }


def get_vendor_change_history(vendor, limit=100):
    """AuditLog entries for the vendor and its documents / risk records / scorecards / contacts."""
    from django.db.models import Q

    from apps.audit.models import AuditLog

    doc_ids = [str(i) for i in vendor.documents.values_list("id", flat=True)]
    risk_ids = [str(i) for i in vendor.risk_records.values_list("id", flat=True)]
    score_ids = [str(i) for i in vendor.scorecards.values_list("id", flat=True)]
    contact_ids = [str(i) for i in vendor.contacts.values_list("id", flat=True)]
    return (
        AuditLog.objects.filter(
            Q(target_model="Vendor", target_object_id=str(vendor.id))
            | Q(target_model="VendorDocument", target_object_id__in=doc_ids)
            | Q(target_model="VendorRiskRecord", target_object_id__in=risk_ids)
            | Q(target_model="VendorScorecard", target_object_id__in=score_ids)
            | Q(target_model="VendorContact", target_object_id__in=contact_ids)
        )
        .select_related("actor", "actor__role")
        .order_by("-timestamp")[:limit]
    )


def get_vendor_risk_history(vendor, limit=None):
    """Chronological risk assessment history for a vendor (newest first)."""
    qs = vendor.risk_records.select_related("assessed_by").order_by("-created_at")
    if limit:
        qs = qs[:limit]
    return qs


def get_vendor_sourcing_history(vendor, limit=20):
    from apps.sourcing.models import BidInvite

    return (
        BidInvite.objects.filter(vendor=vendor)
        .select_related("event")
        .order_by("-created_at")[:limit]
    )


def get_vendor_purchase_orders(vendor, limit=20):
    from apps.orders.models import PurchaseOrder

    return PurchaseOrder.objects.filter(vendor=vendor).order_by("-created_at")[:limit]


def get_vendor_onboarding_progress(vendor, precomputed_counts=None):
    """
    Computes step-by-step onboarding progress for restricted self-service vendor onboarding.
    Returns checklist items, completed count, total count, progress percentage, and current stage.
    """
    if not vendor:
        return {
            "steps": [],
            "completed_count": 0,
            "total_count": 5,
            "percentage": 0,
            "is_complete": False,
            "status": "DRAFT",
            "can_submit": False,
        }

    # Step 1: Corporate Profile
    step1_done = bool(vendor.legal_name and vendor.address and vendor.phone)
    step1 = {
        "id": "profile",
        "step_number": 1,
        "title": "Corporate Profile",
        "description": "Company registration, legal address, and verified phone contact (+91).",
        "is_complete": step1_done,
        "url": "/vendor/profile/#company-info",
        "icon": "fa-building",
    }

    # Step 2: Banking & Remittance Settlement
    step2_done = bool(vendor.bank_name and vendor.bank_account_number and vendor.bank_routing_code)
    step2 = {
        "id": "banking",
        "step_number": 2,
        "title": "Bank Settlement Details",
        "description": "Remittance bank name, account number/IBAN, and routing code/IFSC.",
        "is_complete": step2_done,
        "url": "/vendor/profile/#bank-info",
        "icon": "fa-landmark",
    }

    # Step 3 & Step 4: Contacts and KYC Documents (single scalar-subquery DB round-trip unless precomputed)
    if precomputed_counts is not None:
        onboarding_counts = precomputed_counts
    else:
        from django.db.models import OuterRef

        from .models import VendorContact, VendorDocument

        onboarding_counts = (
            Vendor.objects.filter(pk=vendor.pk)
            .values("pk")
            .annotate(
                contacts_count=_vendor_subq_count(
                    VendorContact.objects.filter(vendor_id=OuterRef("pk"))
                ),
                docs_count=_vendor_subq_count(
                    VendorDocument.objects.filter(vendor_id=OuterRef("pk"))
                ),
                verified_docs_count=_vendor_subq_count(
                    VendorDocument.objects.filter(vendor_id=OuterRef("pk"), is_verified=True)
                ),
            )
            .first()
            or {}
        )
    contacts_count = onboarding_counts.get("contacts_count", 0)
    step3_done = contacts_count > 0
    step3 = {
        "id": "contacts",
        "step_number": 3,
        "title": "Authorized Contacts",
        "description": f"{contacts_count} contact(s) registered. Primary and secondary contact management.",
        "is_complete": step3_done,
        "url": "/vendor/profile/#contacts",
        "icon": "fa-address-book",
    }

    docs_count = onboarding_counts.get("docs_count", 0)
    verified_docs_count = onboarding_counts.get("verified_docs_count", 0)
    step4_done = docs_count > 0
    step4 = {
        "id": "documents",
        "step_number": 4,
        "title": "KYC Verification Documents",
        "description": f"{docs_count} document(s) uploaded ({verified_docs_count} verified).",
        "is_complete": step4_done,
        "url": "/vendor/profile/#kyc-docs",
        "icon": "fa-folder-open",
    }

    # Step 5: Procurement Review & Activation
    is_active = vendor.status == Vendor.STATUS_ACTIVE
    step5_done = is_active
    step5_label = (
        "Active & Approved"
        if is_active
        else (
            "Under Review"
            if vendor.status in (Vendor.STATUS_SUBMITTED, Vendor.STATUS_KYC_REVIEW)
            else (
                "Changes Required"
                if vendor.status == Vendor.STATUS_CHANGES_REQUIRED
                else (
                    "Rejected" if vendor.status == Vendor.STATUS_REJECTED else "Pending Submission"
                )
            )
        )
    )
    step5 = {
        "id": "review",
        "step_number": 5,
        "title": "Procurement Review & Activation",
        "description": f"Status: {step5_label}.",
        "is_complete": step5_done,
        "in_progress": vendor.status in (Vendor.STATUS_SUBMITTED, Vendor.STATUS_KYC_REVIEW),
        "changes_required": vendor.status == Vendor.STATUS_CHANGES_REQUIRED,
        "url": "/vendor/profile/",
        "icon": "fa-shield-halved",
    }

    steps = [step1, step2, step3, step4, step5]
    completed_count = sum(1 for s in steps if s["is_complete"])
    percentage = int((completed_count / len(steps)) * 100)
    can_submit = (
        vendor.status in (Vendor.STATUS_DRAFT, Vendor.STATUS_CHANGES_REQUIRED)
        and step1_done
        and step4_done
    )

    return {
        "steps": steps,
        "completed_count": completed_count,
        "total_count": len(steps),
        "percentage": percentage,
        "is_complete": is_active,
        "status": vendor.status,
        "status_display": vendor.get_status_display(),
        "status_notes": vendor.status_notes,
        "changes_required": vendor.status == Vendor.STATUS_CHANGES_REQUIRED,
        "can_submit": can_submit,
    }


PRE_ACTIVATION_STATUSES = (Vendor.STATUS_SUBMITTED, Vendor.STATUS_KYC_REVIEW)


def get_current_kyc_documents(vendor):
    """
    The latest document per document_type. Older documents of the same type stay on file
    (history is never deleted) but a replacement supersedes a rejected/stale one for gating.
    """
    latest = {}
    for doc in vendor.documents.order_by("created_at"):
        latest[doc.document_type] = doc
    return list(latest.values())


def get_vendor_kyc_summary(vendor) -> dict:
    """
    Single source of truth for the KYC / activation state shown in the UI and enforced by
    approve_vendor_service. Derived from the database on every call (nothing is hardcoded).
    """
    from django.conf import settings
    from django.utils import timezone

    today = timezone.localdate()
    docs = get_current_kyc_documents(vendor)
    verified = [d for d in docs if d.review_status == VendorDocument.REVIEW_VERIFIED]
    valid_verified = [d for d in verified if not (d.expiry_date and d.expiry_date < today)]
    expired_docs = [d for d in docs if d.expiry_date and d.expiry_date < today]
    rejected = [d for d in docs if d.review_status == VendorDocument.REVIEW_REJECTED]
    pending = [d for d in docs if d.review_status == VendorDocument.REVIEW_PENDING]
    from .kyc_policy import ProvisionalKYCPolicy as KYCPolicy

    mandatory = list(getattr(settings, "VENDOR_MANDATORY_KYC_DOC_TYPES", []) or [])
    if not mandatory:
        mandatory = KYCPolicy.get_mandatory_doc_types(vendor)
    present_types = {d.document_type for d in docs}
    present_valid_verified_types = {d.document_type for d in valid_verified}
    expired_types = {d.document_type for d in expired_docs}
    missing_mandatory = []
    expired_mandatory = []
    unverified_mandatory = []
    for req_type in mandatory:
        allowed_group = KYCPolicy.EQUIVALENCE_GROUPS.get(req_type, {req_type})
        if not (allowed_group & present_types):
            missing_mandatory.append(req_type)
        elif (allowed_group & expired_types) and not (allowed_group & present_valid_verified_types):
            has_unexpired_in_group = any(
                d.document_type in allowed_group and not (d.expiry_date and d.expiry_date < today)
                for d in docs
            )
            if not has_unexpired_in_group:
                expired_mandatory.append(req_type)
            else:
                unverified_mandatory.append(req_type)
        elif not (allowed_group & present_valid_verified_types):
            unverified_mandatory.append(req_type)
    labels = dict(VendorDocument.DOC_TYPE_CHOICES)

    status = vendor.status
    submitted = status not in (Vendor.STATUS_DRAFT, Vendor.STATUS_CHANGES_REQUIRED)
    if status == Vendor.STATUS_DRAFT:
        submission = "Pending"
    elif status == Vendor.STATUS_CHANGES_REQUIRED:
        submission = "Corrections requested"
    else:
        submission = "Submitted"

    if status == Vendor.STATUS_CHANGES_REQUIRED:
        legal = "Changes requested"
    elif rejected:
        legal = "Rejected"
    elif docs and len(valid_verified) == len(docs):
        legal = "Approved"
    elif valid_verified:
        legal = "In progress"
    else:
        legal = "Pending"

    blockers = []
    if status not in PRE_ACTIVATION_STATUSES:
        if status == Vendor.STATUS_ACTIVE:
            blockers.append("Vendor is already active.")
        elif status == Vendor.STATUS_DRAFT:
            blockers.append("Vendor has not submitted KYC documents for review.")
        elif status == Vendor.STATUS_CHANGES_REQUIRED:
            blockers.append("Corrections were requested; the vendor must resubmit.")
        else:
            blockers.append(
                f"Vendor cannot be activated from status {vendor.get_status_display()}."
            )
    if not docs:
        blockers.append("No KYC documents have been uploaded.")
    if missing_mandatory:
        blockers.append(
            "Mandatory documents missing: " + ", ".join(labels.get(t, t) for t in missing_mandatory)
        )
    if expired_mandatory:
        blockers.append(
            "Mandatory documents expired: " + ", ".join(labels.get(t, t) for t in expired_mandatory)
        )
    elif expired_docs:
        blockers.append(f"{len(expired_docs)} KYC document(s) have expired and must be replaced.")
    if rejected:
        blockers.append(f"{len(rejected)} document(s) rejected - vendor must upload a replacement.")
    if pending:
        blockers.append(f"{len(pending)} document(s) awaiting verification.")
    if unverified_mandatory and not (rejected or pending or expired_mandatory):
        blockers.append("Mandatory documents are not verified.")

    can_activate = not blockers
    if status == Vendor.STATUS_ACTIVE:
        activation, next_action = "Active", "No action required."
    elif status in (Vendor.STATUS_ON_HOLD, Vendor.STATUS_SUSPENDED, Vendor.STATUS_REJECTED):
        activation, next_action = "Not active", f"Vendor is {vendor.get_status_display()}."
    elif not submitted:
        activation = "Not active"
        next_action = (
            "Awaiting corrected documents from the vendor."
            if status == Vendor.STATUS_CHANGES_REQUIRED
            else "Awaiting vendor documents and KYC submission."
        )
    elif rejected:
        activation, next_action = "Not active", "Awaiting replacement of rejected document(s)."
    elif pending or not docs:
        activation, next_action = "Not active", "Awaiting Legal review of submitted documents."
    elif can_activate:
        activation, next_action = "Pending", "Ready for activation by Procurement."
    else:
        activation, next_action = "Not active", "Awaiting required verification."

    return {
        "submission": submission,
        "legal_review": legal,
        "other_checks": "Not required",
        "activation": activation,
        "next_action": next_action,
        "blockers": blockers,
        "can_activate": can_activate,
        "documents_total": len(docs),
        "documents_verified": len(verified),
        "documents_pending": len(pending),
        "documents_rejected": len(rejected),
    }
