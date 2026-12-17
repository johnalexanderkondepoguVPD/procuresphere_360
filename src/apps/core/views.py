from decimal import Decimal
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models import Avg, Count, Q, Sum
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods
from redis import Redis
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from apps.accounts.models import Role, User
from apps.orders.models import PurchaseOrder
from apps.requisitions.models import PurchaseRequisition
from apps.scorecards.models import VendorScorecard
from apps.sourcing.models import Clarification, SourcingEvent
from apps.vendors.models import Vendor

_REDIS_CLIENT = None


def _get_pooled_redis():
    global _REDIS_CLIENT
    if _REDIS_CLIENT is None:
        redis_url = getattr(settings, "REDIS_URL", "redis://127.0.0.1:6379/0")
        if redis_url.startswith("rediss://") and "ssl_cert_reqs" not in redis_url:
            delimiter = "&" if "?" in redis_url else "?"
            redis_url = f"{redis_url}{delimiter}ssl_cert_reqs=none"
        _REDIS_CLIENT = Redis.from_url(
            redis_url,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
            retry_on_timeout=False,
            health_check_interval=30,
        )
    return _REDIS_CLIENT


def health_check_view(request):
    """
    Health check endpoint returning DB and Redis status.
    Uses pooled Redis client with strict 1s timeout to ensure sub-second response (DEF-001 / SMK-PLT-005).
    """
    health_status = {
        "status": "healthy",
        "service": "ProcureSphere 360",
        "database": "unknown",
        "redis": "unknown",
    }

    # Check Database connection
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            health_status["database"] = "ok"
    except Exception:
        health_status["database"] = "disconnected"
        health_status["status"] = "unhealthy"

    # Check Redis connection safely with pooled client & strict 1s timeout (DEF-001 / SMK-PLT-005)
    try:
        redis_client = _get_pooled_redis()
        if redis_client.ping():
            health_status["redis"] = "ok"
        else:
            health_status["redis"] = "disconnected"
            health_status["status"] = "degraded"
    except Exception:
        health_status["redis"] = "disconnected"
        health_status["status"] = "degraded"

    http_status = 200 if health_status["status"] == "healthy" else 503
    return JsonResponse(health_status, status=http_status)


class HealthAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return health_check_view(request)


def get_dashboard_url_for_user(user):
    """
    Returns the canonical URL slug for the user's role-specific dashboard.
    """
    if not user or not user.is_authenticated:
        return "/login/"

    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )

    # Platform Admin (Django Admin superuser with no organization) -> /admin/
    if user.is_superuser and not getattr(user, "organization_id", None):
        return "/admin/"

    role_url_map = {
        Role.SUPER_ADMIN: "/superadmin/",
        Role.REQUESTER: "/requester/",
        Role.DEPT_APPROVER: "/approver/",
        Role.PROC_EXEC: "/procurement/",
        Role.PROC_MGR: "/manager/",
        Role.FINANCE_AP: "/finance/",
        Role.STORES_RECEIVER: "/stores/",
        Role.LEGAL_MGR: "/legal/",
        Role.AUDITOR: "/audit/",
        Role.VENDOR_USER: "/vendor/",
    }
    return role_url_map.get(role_code, "/requester/")


def dashboard_role_required(allowed_roles):
    """
    Enforces backend RBAC on dashboard direct URLs (resolves DEF-005).
    Raises PermissionDenied (HTTP 403) if authenticated user's role is not permitted.
    """

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user or not request.user.is_authenticated:
                return redirect("/login/")
            if request.user.is_superuser:
                return view_func(request, *args, **kwargs)
            role_code = getattr(request.user, "role_code", None) or (
                request.user.role.code
                if hasattr(request.user, "role") and request.user.role
                else None
            )
            if role_code not in allowed_roles:
                raise PermissionDenied(f"Access restricted to {', '.join(allowed_roles)} role(s).")
            return view_func(request, *args, **kwargs)

        return _wrapped

    return decorator


@login_required(login_url="/login/")
def dashboard_redirect_view(request):
    """
    GET /dashboard/
    Redirects authenticated user to their role's canonical dashboard slug.
    """
    return redirect(get_dashboard_url_for_user(request.user))


@login_required(login_url="/login/")
@dashboard_role_required([Role.REQUESTER, Role.SUPER_ADMIN])
def requester_dashboard_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_superuser and role_code not in [Role.REQUESTER, Role.SUPER_ADMIN]:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Permission Denied: Requester access required.")

    base_prs = PurchaseRequisition.objects.filter(requester=user)
    pr_counts = base_prs.aggregate(
        total=Count("id"),
        pending=Count(
            "id",
            filter=Q(status__in=["SUBMITTED", "MANAGER_REVIEW", "BUDGET_REVIEW"]),
        ),
        approved=Count("id", filter=Q(status="APPROVED")),
    )
    my_recent_prs = base_prs.prefetch_related("purchase_orders", "sourcing_events").order_by(
        "-created_at"
    )[:10]
    context = {
        "metrics": {
            "total_my_prs": pr_counts["total"] or 0,
            "pending_prs": pr_counts["pending"] or 0,
            "approved_prs": pr_counts["approved"] or 0,
        },
        "my_recent_prs": my_recent_prs,
    }
    return render(request, "pages/dashboards/requester_dashboard.html", context)


@login_required(login_url="/login/")
@dashboard_role_required([Role.PROC_MGR, Role.SUPER_ADMIN])
def manager_dashboard_view(request):
    from apps.core.manager_views import manager_dashboard_view as mgr_view

    return mgr_view(request)


@login_required(login_url="/login/")
@dashboard_role_required([Role.STORES_RECEIVER, Role.SUPER_ADMIN])
def stores_dashboard_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_superuser and role_code not in [Role.STORES_RECEIVER, Role.SUPER_ADMIN]:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Permission Denied: Stores & Receiving Desk access required.")

    from apps.receipts.views import get_stores_dashboard_data

    data = get_stores_dashboard_data(user)
    return render(
        request,
        "pages/dashboards/stores_dashboard.html",
        {
            "metrics": data["metrics"],
            "recent_grns": data["recent_grns"],
            "pending_deliveries": data.get("pending_deliveries", []),
            "pending_inspections": data.get("pending_inspections", []),
            "pending_handoffs": data.get("pending_handoffs", []),
            "pending_rejections": data.get("pending_rejections", []),
        },
    )


@login_required(login_url="/login/")
@dashboard_role_required([Role.VENDOR_USER, Role.SUPER_ADMIN])
def vendor_dashboard_view(request):
    from apps.vendors.vendor_dashboard_views import vendor_dashboard_overview_view

    return vendor_dashboard_overview_view(request)


@login_required(login_url="/login/")
@dashboard_role_required([Role.FINANCE_AP, Role.SUPER_ADMIN])
def finance_dashboard_view(request):
    import time

    if hasattr(request, "session") and request.session:
        request.session["_last_activity_ts"] = time.time()

    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_superuser and role_code not in [Role.FINANCE_AP, Role.SUPER_ADMIN]:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Permission Denied: Finance & AP Workspace access required.")

    from apps.budgets.models import SpendLedger
    from apps.invoices.models import MatchException, SupplierInvoice
    from apps.notifications.context_processors import notifications_processor
    from apps.organization.models import CostCenter, Department

    raw_dept = (
        request.GET.get("dept")
        or request.GET.get("department")
        or request.GET.get("department_id")
        or ""
    ).strip()
    raw_cc = (
        request.GET.get("cost_center")
        or request.GET.get("cost_center_id")
        or request.GET.get("cc")
        or ""
    ).strip()

    scoped_org = (
        getattr(request.user, "effective_organization", None)
        if not (request.user.is_superuser and not request.user.organization_id)
        else None
    )

    departments = Department.objects.all().order_by("name")
    cost_centers = CostCenter.objects.select_related("department").all().order_by("code")

    if scoped_org:
        departments = departments.filter(organization=scoped_org)
        cost_centers = cost_centers.filter(department__organization=scoped_org)

    # Resolve department identifier (UUID, code, or name)
    selected_dept_obj = None
    selected_dept_id = ""
    if raw_dept:
        import uuid

        is_dept_uuid = False
        try:
            uuid.UUID(str(raw_dept))
            is_dept_uuid = True
        except (ValueError, AttributeError, TypeError):
            is_dept_uuid = False

        if is_dept_uuid:
            selected_dept_obj = departments.filter(id=raw_dept).first()
        if not selected_dept_obj:
            selected_dept_obj = departments.filter(
                Q(code__iexact=raw_dept) | Q(name__iexact=raw_dept)
            ).first()

        if selected_dept_obj:
            selected_dept_id = str(selected_dept_obj.id)
        else:
            selected_dept_id = "00000000-0000-0000-0000-000000000000"

    # Resolve cost center identifier (UUID, code, or name)
    selected_cc_obj = None
    selected_cc_id = ""
    if raw_cc:
        import uuid

        is_cc_uuid = False
        try:
            uuid.UUID(str(raw_cc))
            is_cc_uuid = True
        except (ValueError, AttributeError, TypeError):
            is_cc_uuid = False

        if is_cc_uuid:
            selected_cc_obj = cost_centers.filter(id=raw_cc).first()
        if not selected_cc_obj:
            selected_cc_obj = cost_centers.filter(
                Q(code__iexact=raw_cc) | Q(name__iexact=raw_cc)
            ).first()

        if selected_cc_obj:
            selected_cc_id = str(selected_cc_obj.id)
        else:
            selected_cc_id = "00000000-0000-0000-0000-000000000000"

    open_match_exceptions = (
        MatchException.objects.filter(status=MatchException.STATUS_OPEN)
        .select_related(
            "invoice__vendor",
            "invoice__po__cost_center__department",
            "invoice__po__requisition__department",
            "invoice__po__requisition__cost_center",
        )
        .order_by("-created_at")
    )
    open_budget_exceptions = (
        PurchaseRequisition.objects.filter(status=PurchaseRequisition.STATUS_BUDGET_REVIEW)
        .select_related("department", "cost_center", "requester")
        .order_by("-updated_at")
    )
    from apps.approvals.models import ApprovalAction, ApprovalPolicy, ApprovalStep
    from apps.approvals.services import evaluate_approval_chain, load_active_policies_for_module

    user_approved_pr_ids = ApprovalAction.objects.filter(
        actor=request.user,
        target_model_name="PurchaseRequisition",
        action=ApprovalAction.ACTION_APPROVE,
    ).values_list("target_object_id", flat=True)

    pending_finance_prs = (
        PurchaseRequisition.objects.filter(
            status__in=[
                PurchaseRequisition.STATUS_MANAGER_REVIEW,
                PurchaseRequisition.STATUS_SUBMITTED,
            ]
        )
        .exclude(id__in=user_approved_pr_ids)
        .select_related(
            "department",
            "department__organization",
            "cost_center",
            "cost_center__department__organization",
            "requester",
        )
        .order_by("-updated_at")
    )

    ready_for_payment_qs = SupplierInvoice.objects.filter(
        status=SupplierInvoice.STATUS_READY_FOR_PAYMENT
    )
    committed_spend_qs = SpendLedger.objects.filter(entry_type=SpendLedger.ENTRY_COMMITMENT)
    actual_spend_qs = SpendLedger.objects.filter(entry_type=SpendLedger.ENTRY_ACTUAL)

    # Apply organizational scoping before any chain evaluation (all filters traverse ManyToOne FKs)
    if scoped_org:
        open_match_exceptions = open_match_exceptions.filter(
            Q(invoice__po__cost_center__department__organization=scoped_org)
            | Q(invoice__po__requisition__department__organization=scoped_org)
            | Q(invoice__vendor__organization=scoped_org)
        )
        open_budget_exceptions = open_budget_exceptions.filter(
            Q(department__organization=scoped_org)
            | Q(cost_center__department__organization=scoped_org)
        )
        pending_finance_prs = pending_finance_prs.filter(
            Q(department__organization=scoped_org)
            | Q(cost_center__department__organization=scoped_org)
        )
        ready_for_payment_qs = ready_for_payment_qs.filter(
            Q(po__cost_center__department__organization=scoped_org)
            | Q(po__requisition__department__organization=scoped_org)
            | Q(vendor__organization=scoped_org)
        )
        committed_spend_qs = committed_spend_qs.filter(
            budget__cost_center__department__organization=scoped_org
        )
        actual_spend_qs = actual_spend_qs.filter(
            budget__cost_center__department__organization=scoped_org
        )

    all_cost_centers = list(cost_centers)
    if selected_dept_obj:
        filtered_cost_centers = [
            cc for cc in all_cost_centers if cc.department_id == selected_dept_obj.id
        ]
    else:
        filtered_cost_centers = all_cost_centers

    if selected_dept_id:
        open_budget_exceptions = open_budget_exceptions.filter(
            Q(department_id=selected_dept_id) | Q(cost_center__department_id=selected_dept_id)
        )
        pending_finance_prs = pending_finance_prs.filter(
            Q(department_id=selected_dept_id) | Q(cost_center__department_id=selected_dept_id)
        )
        open_match_exceptions = open_match_exceptions.filter(
            Q(invoice__po__cost_center__department_id=selected_dept_id)
            | Q(invoice__po__requisition__department_id=selected_dept_id)
            | Q(invoice__po__requisition__cost_center__department_id=selected_dept_id)
        )
        ready_for_payment_qs = ready_for_payment_qs.filter(
            Q(po__cost_center__department_id=selected_dept_id)
            | Q(po__requisition__department_id=selected_dept_id)
            | Q(po__requisition__cost_center__department_id=selected_dept_id)
        )
        committed_spend_qs = committed_spend_qs.filter(
            budget__cost_center__department_id=selected_dept_id
        )
        actual_spend_qs = actual_spend_qs.filter(
            budget__cost_center__department_id=selected_dept_id
        )

    if selected_cc_id:
        open_budget_exceptions = open_budget_exceptions.filter(cost_center_id=selected_cc_id)
        pending_finance_prs = pending_finance_prs.filter(cost_center_id=selected_cc_id)
        open_match_exceptions = open_match_exceptions.filter(
            Q(invoice__po__cost_center_id=selected_cc_id)
            | Q(invoice__po__requisition__cost_center_id=selected_cc_id)
        )
        ready_for_payment_qs = ready_for_payment_qs.filter(
            Q(po__cost_center_id=selected_cc_id) | Q(po__requisition__cost_center_id=selected_cc_id)
        )
        committed_spend_qs = committed_spend_qs.filter(budget__cost_center_id=selected_cc_id)
        actual_spend_qs = actual_spend_qs.filter(budget__cost_center_id=selected_cc_id)

    # Evaluate approval chain eligibility for pending_finance_prs efficiently
    has_finance_step = ApprovalStep.objects.filter(
        policy__module=ApprovalPolicy.MODULE_PR,
        policy__is_active=True,
        approver_role__code=Role.FINANCE_AP,
    ).exists()

    if not has_finance_step:
        pending_pr_approvals_count = 0
        pending_finance_prs_list = []
    else:
        candidate_prs = list(pending_finance_prs[:50])
        candidate_pr_ids = [cand.id for cand in candidate_prs]
        finance_pr_ids = []
        if candidate_pr_ids:
            step_counts = {
                str(k): v
                for k, v in ApprovalAction.objects.filter(
                    target_object_id__in=[str(pid) for pid in candidate_pr_ids],
                    target_model_name="PurchaseRequisition",
                    action=ApprovalAction.ACTION_APPROVE,
                )
                .values("target_object_id")
                .annotate(cnt=Count("id"))
                .values_list("target_object_id", "cnt")
            }
            preloaded_policies = load_active_policies_for_module(ApprovalPolicy.MODULE_PR)
            delegate_cache = {}
            for cand in candidate_prs:
                cand_org = (
                    getattr(getattr(cand, "department", None), "organization", None)
                    or getattr(
                        getattr(getattr(cand, "cost_center", None), "department", None),
                        "organization",
                        None,
                    )
                    or getattr(cand.requester, "effective_organization", None)
                )
                chain = evaluate_approval_chain(
                    module=ApprovalPolicy.MODULE_PR,
                    amount=cand.total_amount,
                    department=cand.department,
                    cost_center=cand.cost_center,
                    organization=cand_org,
                    preloaded_policies=preloaded_policies,
                    delegate_cache=delegate_cache,
                )
                idx = step_counts.get(str(cand.id), 0)
                if chain and idx < len(chain):
                    if chain[idx]["approver_role"].code == Role.FINANCE_AP:
                        finance_pr_ids.append(cand.id)
        if len(candidate_prs) < 50:
            finance_id_set = set(finance_pr_ids)
            matching_prs = [cand for cand in candidate_prs if cand.id in finance_id_set]
            pending_pr_approvals_count = len(matching_prs)
            pending_finance_prs_list = matching_prs[:10]
        else:
            filtered_prs = pending_finance_prs.filter(id__in=finance_pr_ids)
            pending_pr_approvals_count = filtered_prs.count()
            pending_finance_prs_list = list(filtered_prs[:10])

    ledger_base = SpendLedger.objects.filter(
        entry_type__in=[SpendLedger.ENTRY_COMMITMENT, SpendLedger.ENTRY_ACTUAL]
    )
    if scoped_org:
        ledger_base = ledger_base.filter(budget__cost_center__department__organization=scoped_org)
    if selected_dept_id:
        ledger_base = ledger_base.filter(budget__cost_center__department_id=selected_dept_id)
    if selected_cc_id:
        ledger_base = ledger_base.filter(budget__cost_center_id=selected_cc_id)
    spend_totals = ledger_base.aggregate(
        committed=Sum("amount", filter=Q(entry_type=SpendLedger.ENTRY_COMMITMENT)),
        actual=Sum("amount", filter=Q(entry_type=SpendLedger.ENTRY_ACTUAL)),
    )
    committed_spend = spend_totals["committed"] or 0
    actual_spend = spend_totals["actual"] or 0

    user_org_name = (
        scoped_org.name
        if scoped_org
        else ("Global Enterprise" if request.user.is_superuser else "")
    )
    from django.core.paginator import Paginator

    exceptions_paginator = Paginator(open_match_exceptions, 10)
    page_num = request.GET.get("page", 1)
    exceptions_page = exceptions_paginator.get_page(page_num)
    total_pending_exceptions = exceptions_paginator.count

    open_budget_exceptions_list = list(open_budget_exceptions[:10])
    pending_budget_exceptions_count = (
        len(open_budget_exceptions_list)
        if len(open_budget_exceptions_list) < 10
        else open_budget_exceptions.count()
    )

    context = {
        "metrics": {
            "pending_match_exceptions": total_pending_exceptions,
            "pending_budget_exceptions": pending_budget_exceptions_count,
            "pending_pr_approvals": pending_pr_approvals_count,
            "ready_for_payment": ready_for_payment_qs.count(),
            "committed_spend": float(committed_spend),
            "actual_spend": float(actual_spend),
        },
        "open_match_exceptions": exceptions_page,
        "match_exceptions_page": exceptions_page,
        "open_budget_exceptions": open_budget_exceptions_list,
        "pending_finance_prs": pending_finance_prs_list,
        "departments": list(departments),
        "cost_centers": filtered_cost_centers,
        "all_cost_centers": all_cost_centers,
        "selected_dept_id": selected_dept_id if selected_dept_obj else "",
        "selected_cc_id": selected_cc_id if selected_cc_obj else "",
        "selected_dept_obj": selected_dept_obj,
        "selected_cc_obj": selected_cc_obj,
        "user_org_name": user_org_name,
        "unread_notifications_count": notifications_processor(request)[
            "unread_notifications_count"
        ],
    }
    return render(request, "pages/dashboards/finance_dashboard.html", context)


@login_required(login_url="/login/")
@dashboard_role_required([Role.PROC_EXEC, Role.SUPER_ADMIN])
def procurement_dashboard_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_superuser and role_code not in [Role.PROC_EXEC, Role.SUPER_ADMIN]:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Permission Denied: Procurement Executive access required.")

    from django.core.cache import cache

    from apps.core.cache import is_test_runtime
    from apps.notifications.context_processors import notifications_processor
    from apps.sourcing.selectors import get_sourcing_dashboard_metrics
    from apps.sourcing.services import sync_all_event_windows
    from apps.vendors.selectors import get_governance_metrics, get_governance_vendor_queryset

    if is_test_runtime() or cache.add("ps360:sync_bid_windows_lock", "1", 30):
        sync_all_event_windows()
    now = timezone.now()
    _proc_org = getattr(user, "effective_organization", None)
    _event_org_filter = (
        (
            Q(requisition__department__organization=_proc_org)
            | Q(requisition__isnull=True, created_by__organization=_proc_org)
        )
        if _proc_org and not getattr(user, "is_superuser", False)
        else Q()
    )
    sourcing_metrics = get_sourcing_dashboard_metrics(user=user)
    governance_metrics = get_governance_metrics()

    if sourcing_metrics.get("closing_soon", 0) == 0:
        closing_soon = []
    else:
        closing_soon = list(
            SourcingEvent.objects.filter(
                _event_org_filter,
                status=SourcingEvent.STATUS_BID_WINDOW,
                bid_end_date__gt=now,
                bid_end_date__lte=now + timezone.timedelta(days=3),
            )
            .annotate(invite_count=Count("invitations"))
            .order_by("bid_end_date")[:8]
        )

    action_queue_count = (
        sourcing_metrics.get("draft", 0)
        + sourcing_metrics.get("awaiting_evaluation", 0)
        + sourcing_metrics.get("awaiting_award", 0)
    )
    if action_queue_count == 0:
        action_queue = []
    else:
        action_queue = list(
            SourcingEvent.objects.filter(
                _event_org_filter,
                status__in=[
                    SourcingEvent.STATUS_DRAFT,
                    SourcingEvent.STATUS_TECHNICAL_REVIEW,
                    SourcingEvent.STATUS_COMMERCIAL_REVIEW,
                    SourcingEvent.STATUS_AWARD_APPROVAL,
                ],
            ).order_by("-updated_at")[:10]
        )

    if (
        governance_metrics.get("on_hold", 0) == 0
        and governance_metrics.get("high_risk", 0) == 0
        and governance_metrics.get("performance_issues", 0) == 0
    ):
        attention_vendors = []
    else:
        attention_vendors = list(
            get_governance_vendor_queryset(user=request.user)
            .filter(
                Q(status=Vendor.STATUS_ON_HOLD)
                | Q(latest_risk_level="HIGH")
                | Q(latest_composite_score__lt=70)
            )
            .order_by("-updated_at")[:8]
        )

    if sourcing_metrics.get("awarded", 0) == 0:
        awarded_without_po = []
    else:
        awarded_without_po = list(
            SourcingEvent.objects.filter(_event_org_filter, status=SourcingEvent.STATUS_AWARDED)
            .exclude(
                purchase_orders__status__in=[
                    PurchaseOrder.STATUS_DRAFT,
                    PurchaseOrder.STATUS_APPROVAL,
                    PurchaseOrder.STATUS_ISSUED,
                    PurchaseOrder.STATUS_ACKNOWLEDGED,
                    PurchaseOrder.STATUS_PARTIAL_RECEIPT,
                    PurchaseOrder.STATUS_COMPLETED,
                ]
            )
            .order_by("-updated_at")[:8]
        )
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import FloatField, IntegerField, Subquery, Value
    from django.db.models.functions import Coalesce

    def _subq_count(qs):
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

    _prs_org_filter = (
        (
            Q(department__organization=_proc_org)
            | Q(cost_center__department__organization=_proc_org)
            | Q(requester__organization=_proc_org)
        )
        if _proc_org and not getattr(user, "is_superuser", False)
        else Q()
    )
    avg_subq = Subquery(
        VendorScorecard.objects.order_by()
        .annotate(_g=Value(1))
        .values("_g")
        .annotate(_a=Avg("composite_score"))
        .values("_a")[:1],
        output_field=FloatField(),
    )
    kpis = (
        ContentType.objects.order_by("id")
        .values("id")
        .annotate(
            ready_prs_count=_subq_count(
                PurchaseRequisition.objects.filter(
                    _prs_org_filter,
                    status=PurchaseRequisition.STATUS_APPROVED,
                )
            ),
            open_pos=_subq_count(
                PurchaseOrder.objects.filter(
                    status__in=[
                        PurchaseOrder.STATUS_ISSUED,
                        PurchaseOrder.STATUS_ACKNOWLEDGED,
                        PurchaseOrder.STATUS_PARTIAL_RECEIPT,
                    ]
                )
            ),
            pending_clarifications=_subq_count(
                Clarification.objects.filter(status="PENDING").exclude(
                    event__status__in=["AWARDED", "CANCELLED"]
                )
            ),
            avg_scorecard=avg_subq,
        )
        .first()
        or {}
    )
    avg_scorecard = kpis.get("avg_scorecard")
    context = {
        "sourcing": sourcing_metrics,
        "governance": governance_metrics,
        "ready_prs_count": kpis.get("ready_prs_count", 0),
        "open_pos": kpis.get("open_pos", 0),
        "pending_clarifications": kpis.get("pending_clarifications", 0),
        "avg_scorecard": round(float(avg_scorecard), 1) if avg_scorecard is not None else None,
        "unread_notifications": notifications_processor(request)["unread_notifications_count"],
        "closing_soon": closing_soon,
        "action_queue": action_queue,
        "attention_vendors": attention_vendors,
        "awarded_without_po": awarded_without_po,
    }
    return render(request, "pages/dashboards/procurement_dashboard.html", context)


@login_required(login_url="/login/")
@dashboard_role_required([Role.LEGAL_MGR, Role.SUPER_ADMIN])
def legal_dashboard_view(request):
    from apps.contracts.views import dashboard_view as contract_dashboard_view

    return contract_dashboard_view(request)


@login_required(login_url="/login/")
@dashboard_role_required([Role.DEPT_APPROVER, Role.SUPER_ADMIN])
def approver_dashboard_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_superuser and role_code not in [Role.DEPT_APPROVER, Role.SUPER_ADMIN]:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied("Permission Denied: Department Approver access required.")

    user_department = getattr(user, "department", None)
    from apps.budgets.models import Budget
    from apps.organization.models import CostCenter, Department, FiscalPeriod

    if not user_department:
        managed_cc = CostCenter.objects.filter(manager=user).select_related("department").first()
        if managed_cc and managed_cc.department:
            user_department = managed_cc.department
        elif getattr(user, "organization", None):
            user_department = Department.objects.filter(organization=user.organization).first()

    if not user_department:
        messages.warning(
            request,
            "Your account is not linked to a department or organization. "
            "Dashboard figures are limited until an administrator assigns your scope.",
        )

    user_org = getattr(user, "organization", None) or (
        user_department.organization if user_department else None
    )
    if user_department:
        from django.db.models import Subquery

        depts_with_approvers = Department.objects.filter(
            organization=user_org,
            users__role__code=Role.DEPT_APPROVER,
            users__is_active=True,
        ).exclude(id=user_department.id)

        dept_prs = PurchaseRequisition.objects.filter(
            Q(department=user_department)
            | Q(cost_center__manager=user)
            | (
                Q(department__organization=user_org)
                & ~Q(department_id__in=Subquery(depts_with_approvers.values("id")))
            )
        ).exclude(status=PurchaseRequisition.STATUS_DRAFT)
    elif user_org:
        dept_prs = PurchaseRequisition.objects.filter(
            Q(department__organization=user_org) | Q(cost_center__manager=user)
        ).exclude(status=PurchaseRequisition.STATUS_DRAFT)
    else:
        dept_prs = PurchaseRequisition.objects.none()

    from django.db.models import Subquery as _Subquery

    from apps.approvals.models import ApprovalAction

    user_approved_pr_ids = ApprovalAction.objects.filter(
        actor=user,
        target_model_name="PurchaseRequisition",
        action__in=[ApprovalAction.ACTION_APPROVE, ApprovalAction.ACTION_REJECT],
    ).values_list("target_object_id", flat=True)

    pending_statuses = ["SUBMITTED", "MANAGER_REVIEW", "BUDGET_REVIEW"]
    pending_prs_qs = (
        dept_prs.filter(status__in=pending_statuses)
        .exclude(id__in=_Subquery(user_approved_pr_ids))
        .select_related("requester", "department", "cost_center")
        .order_by("-updated_at")
        .prefetch_related("attachments")
    )
    pr_metrics = dept_prs.aggregate(
        total_prs_count=Count("id"),
        approved_count=Count("id", filter=Q(status="APPROVED")),
        pending_count=Count(
            "id",
            filter=Q(status__in=pending_statuses) & ~Q(id__in=_Subquery(user_approved_pr_ids)),
        ),
        budget_overrun_count=Count(
            "id",
            filter=Q(status=PurchaseRequisition.STATUS_BUDGET_REVIEW)
            & ~Q(id__in=_Subquery(user_approved_pr_ids)),
        ),
    )
    budget_overrun_count = pr_metrics["budget_overrun_count"] or 0
    has_budget_overrun = budget_overrun_count > 0

    now = timezone.now()
    today_date = now.date()
    user_org = getattr(user, "organization", None) or (
        user_department.organization if user_department else None
    )
    if user_department:
        dept_ccs = CostCenter.objects.filter(
            Q(department=user_department)
            | Q(manager=user)
            | (
                Q(department__organization=user_org)
                & ~Q(department_id__in=Subquery(depts_with_approvers.values("id")))
            )
        )
    elif user_org:
        dept_ccs = CostCenter.objects.filter(department__organization=user_org)
    else:
        dept_ccs = CostCenter.objects.filter(manager=user)

    # Query active budgets directly for department cost centers (single query, current period preferred).
    all_open_budgets = list(
        Budget.objects.filter(
            cost_center__in=dept_ccs,
            fiscal_period__is_closed=False,
        ).select_related("fiscal_period")
    )
    current_budgets = [
        b
        for b in all_open_budgets
        if b.fiscal_period.start_date <= today_date <= b.fiscal_period.end_date
    ]
    budgets = current_budgets or all_open_budgets
    if current_budgets:
        has_open_period = True
    else:
        period_filter = Q(start_date__lte=today_date, end_date__gte=today_date, is_closed=False)
        if user_org:
            has_open_period = FiscalPeriod.objects.filter(
                period_filter, organization=user_org
            ).exists()
        else:
            has_open_period = FiscalPeriod.objects.filter(period_filter).exists()
        if not has_open_period:
            has_open_period = bool(budgets) or FiscalPeriod.objects.filter(is_closed=False).exists()

    raw_available_budget = sum((b.available_amount for b in budgets), Decimal("0.00"))
    available_budget = max(Decimal("0.00"), raw_available_budget)

    is_budget_overdrawn = raw_available_budget < Decimal("0.00")
    budget_overrun_amount = abs(raw_available_budget) if is_budget_overdrawn else Decimal("0.00")

    # Budget validation for pending PR queue to prevent unauthorized approval of over-budget or unfunded PRs
    pending_list = list(pending_prs_qs[:10]) if (pr_metrics["pending_count"] or 0) > 0 else []
    cc_ids = [pr.cost_center_id for pr in pending_list if pr.cost_center_id]
    active_budgets = {}
    if cc_ids:
        cc_budgets = Budget.objects.filter(
            cost_center_id__in=cc_ids,
            fiscal_period__start_date__lte=today_date,
            fiscal_period__end_date__gte=today_date,
            fiscal_period__is_closed=False,
        ).order_by("-fiscal_period__start_date")
        for b in cc_budgets:
            active_budgets.setdefault(b.cost_center_id, b)
        missing_cc_ids = [cid for cid in cc_ids if cid not in active_budgets]
        if missing_cc_ids:
            fallback_cc_budgets = Budget.objects.filter(
                cost_center_id__in=missing_cc_ids,
                fiscal_period__is_closed=False,
            ).order_by("-fiscal_period__start_date")
            for b in fallback_cc_budgets:
                active_budgets.setdefault(b.cost_center_id, b)

    for pr in pending_list:
        b = active_budgets.get(pr.cost_center_id)
        if pr.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
            pr.is_over_budget = True
        elif b and (b.available_amount <= 0 or pr.total_amount > b.available_amount):
            pr.is_over_budget = True
        elif (
            b is None
            and raw_available_budget <= 0
            and has_open_period
            and (user_department or getattr(user, "organization", None))
        ):
            pr.is_over_budget = True
        else:
            pr.is_over_budget = False

    over_budget_in_pending = sum(1 for pr in pending_list if getattr(pr, "is_over_budget", False))
    if over_budget_in_pending > budget_overrun_count:
        budget_overrun_count = over_budget_in_pending
    if budget_overrun_count > 0:
        has_budget_overrun = True

    context = {
        "user_department": user_department,
        "has_budget_overrun": has_budget_overrun,
        "budget_overrun_count": budget_overrun_count,
        "metrics": {
            "total_prs_count": pr_metrics["total_prs_count"] or 0,
            "pending_count": pr_metrics["pending_count"] or 0,
            "approved_count": pr_metrics["approved_count"] or 0,
            "available_budget": float(available_budget),
            "is_budget_overdrawn": is_budget_overdrawn,
            "budget_overrun_amount": float(budget_overrun_amount),
            "budget_overrun_count": budget_overrun_count,
        },
        "pending_prs": pending_list,
    }
    return render(request, "pages/dashboards/approver_dashboard.html", context)


@login_required(login_url="/login/")
@dashboard_role_required([Role.SUPER_ADMIN])
def superadmin_dashboard_view(request):
    user = request.user
    from apps.audit.models import AuditLog
    from apps.budgets.models import Budget
    from apps.core.superadmin_views import get_user_scoped_org
    from apps.invoices.models import MatchException
    from apps.organization.models import Organization

    scoped_org = get_user_scoped_org(user)
    is_global_superadmin = bool(not scoped_org and user.is_superuser)

    today = timezone.now().date()
    users_qs = User.objects.all()
    budgets_qs = Budget.objects.all()
    prs_qs = PurchaseRequisition.objects.filter(
        status__in=[
            PurchaseRequisition.STATUS_SUBMITTED,
            PurchaseRequisition.STATUS_MANAGER_REVIEW,
            PurchaseRequisition.STATUS_BUDGET_REVIEW,
        ]
    )
    exceptions_qs = MatchException.objects.filter(status=MatchException.STATUS_OPEN)
    audits_qs = AuditLog.objects.filter(timestamp__date=today)
    orgs_qs = Organization.objects.select_related("admin_user").order_by("code")

    if scoped_org:
        users_qs = users_qs.filter(
            Q(organization=scoped_org) | Q(department__organization=scoped_org)
        )
        budgets_qs = budgets_qs.filter(cost_center__department__organization=scoped_org)
        prs_qs = prs_qs.filter(department__organization=scoped_org)
        exceptions_qs = exceptions_qs.filter(
            invoice__po__requisition__department__organization=scoped_org
        )
        audits_qs = audits_qs.filter(
            Q(actor__organization=scoped_org) | Q(actor__department__organization=scoped_org)
        )
        orgs_qs = orgs_qs.filter(id=scoped_org.id)

    total_users = users_qs.count()
    budget_agg = budgets_qs.aggregate(total=Sum("allocated_amount"))["total"]
    allocated_budget = budget_agg if budget_agg is not None else Decimal("0.00")
    pending_pr_count = prs_qs.count()
    pending_exceptions = exceptions_qs.count()
    audits_today = audits_qs.count()

    # is_global_superadmin and can_add_organization are computed above based on get_user_scoped_org and user.is_superuser

    context = {
        "organizations": orgs_qs,
        "scoped_org": scoped_org,
        "is_global_superadmin": is_global_superadmin,
        "can_add_organization": is_global_superadmin,
        "total_organizations": (
            Organization.objects.count() if is_global_superadmin else (1 if scoped_org else 0)
        ),
        "active_organizations": (
            Organization.objects.filter(is_active=True).count()
            if is_global_superadmin
            else (1 if (scoped_org and scoped_org.is_active) else 0)
        ),
        "inactive_organizations": (
            Organization.objects.filter(is_active=False).count()
            if is_global_superadmin
            else (1 if (scoped_org and not scoped_org.is_active) else 0)
        ),
        "deactivated_organizations": (
            Organization.objects.filter(is_active=False).count()
            if is_global_superadmin
            else (1 if (scoped_org and not scoped_org.is_active) else 0)
        ),
        "provisioned_admins": (
            Organization.objects.filter(admin_user__isnull=False).count()
            if is_global_superadmin
            else (1 if (scoped_org and scoped_org.admin_user) else 0)
        ),
        "metrics": {
            "total_users": total_users,
            "allocated_budget": allocated_budget,
            "pending_pr_count": pending_pr_count,
            "pending_exceptions": pending_exceptions,
            "audits_today": audits_today,
        },
        "kpi_total_users": total_users,
        "kpi_total_budget": allocated_budget,
        "kpi_pending_transactions": pending_pr_count + pending_exceptions,
        "kpi_audit_logs_today": audits_today,
    }
    return render(request, "pages/dashboards/superadmin_dashboard.html", context)


@login_required(login_url="/login/")
@dashboard_role_required([Role.AUDITOR, Role.SUPER_ADMIN])
def auditor_dashboard_view(request):
    from apps.audit.views import auditor_dashboard_view as aud_view

    return aud_view(request)


@login_required(login_url="/login/")
def home_view(request):  # noqa: C901
    """
    Role-tailored Dashboard page view with live aggregated ERP metrics.
    Dispatches to custom workspace per user role (Requester, Approver, Procurement, Finance, Vendor, Legal, Auditor, Admin).
    """
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )

    # Platform Admin landing on home view redirects directly to Django Admin
    if user.is_superuser and not getattr(user, "organization_id", None):
        return redirect("/admin/")

    if role_code is None and not user.is_superuser:
        return render(request, "pages/dashboards/no_role.html", status=403)

    dispatch_map = {
        Role.REQUESTER: requester_dashboard_view,
        Role.PROC_MGR: manager_dashboard_view,
        Role.STORES_RECEIVER: stores_dashboard_view,
        Role.VENDOR_USER: vendor_dashboard_view,
        Role.FINANCE_AP: finance_dashboard_view,
        Role.PROC_EXEC: procurement_dashboard_view,
        Role.LEGAL_MGR: legal_dashboard_view,
        Role.DEPT_APPROVER: approver_dashboard_view,
        Role.SUPER_ADMIN: superadmin_dashboard_view,
        Role.AUDITOR: auditor_dashboard_view,
    }

    handler = dispatch_map.get(role_code)
    if handler:
        return handler(request)

    # Fallback for all other unknown roles
    return requester_dashboard_view(request)


def _is_api_request(request):
    accept = request.headers.get("Accept", "").lower()
    return request.path.startswith("/api/") or "application/json" in accept or "json" in accept


@require_http_methods(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def custom_api_404_view(request, *args, **kwargs):
    return JsonResponse(
        {
            "error": {
                "code": "NOT_FOUND",
                "message": "The requested API endpoint was not found.",
                "details": {"path": request.path},
            }
        },
        status=404,
    )


def custom_404_view(request, exception=None):
    if request.path == "/favicon.ico":
        from django.shortcuts import redirect

        return redirect("/static/icons/favicon.ico")

    if request.path.lower() in ("/quit", "/quit/"):
        from django.shortcuts import redirect

        return redirect("/")

    # Auto-redirect non-slash URLs if the slashed path resolves (replaces default CommonMiddleware behavior bypassed by catch-all)
    if not request.path.endswith("/") and not _is_api_request(request):
        slash_path = request.path + "/"
        from django.shortcuts import redirect
        from django.urls import Resolver404, resolve

        try:
            match = resolve(slash_path)
            if match.url_name != "custom_404_fallback":
                query = request.META.get("QUERY_STRING", "")
                return redirect(slash_path + ("?" + query if query else ""), permanent=False)
        except Resolver404:
            pass

    if _is_api_request(request):
        return JsonResponse(
            {
                "error": {
                    "code": "NOT_FOUND",
                    "message": "The requested resource was not found.",
                    "details": {"path": request.path},
                }
            },
            status=404,
        )
    user = getattr(request, "user", None)
    role_code = None
    target_dashboard_url = "/dashboard/"
    if user and user.is_authenticated:
        from apps.accounts.models import Role

        role_code = getattr(user, "role_code", None) or (
            user.role.code if getattr(user, "role", None) else None
        )
        if role_code == Role.LEGAL_MGR:
            target_dashboard_url = "/legal/"
        else:
            try:
                target_dashboard_url = get_dashboard_url_for_user(user)
            except Exception:
                target_dashboard_url = "/dashboard/"
    else:
        target_dashboard_url = "/login/"

    context = {
        "role_code": role_code,
        "target_dashboard_url": target_dashboard_url,
    }
    return render(request, "404.html", context, status=404)


def custom_500_view(request):
    if _is_api_request(request):
        return JsonResponse(
            {
                "error": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "An unexpected server error occurred.",
                    "details": {},
                }
            },
            status=500,
        )
    return render(request, "500.html", status=500)


def custom_403_view(request, exception=None):
    if _is_api_request(request):
        return JsonResponse(
            {
                "error": {
                    "code": "PERMISSION_DENIED",
                    "message": "You do not have permission to access this resource.",
                    "details": {"detail": str(exception) if exception else "Permission denied."},
                }
            },
            status=403,
        )
    return render(request, "403.html", status=403)


def protected_media_view(request, file_path):
    """
    Secure media delivery endpoint enforcing authentication, directory traversal
    protection, and object-level/role-based access control (DEF-002).
    """
    import mimetypes
    import os

    from django.conf import settings
    from django.http import FileResponse, Http404, HttpResponseForbidden

    if not request.user or not request.user.is_authenticated:
        if _is_api_request(request):
            return JsonResponse(
                {
                    "error": {
                        "code": "AUTHENTICATION_REQUIRED",
                        "message": "Authentication required to access media documents.",
                    }
                },
                status=401,
            )
        return HttpResponseForbidden("Authentication required to access media documents.")

    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )

    # 1. Path traversal hardening
    normalized_path = os.path.normpath(file_path).lstrip("/\\")
    if normalized_path.startswith("..") or ".." in normalized_path.split(os.path.sep):
        return HttpResponseForbidden("Access denied: Invalid file path.")

    # 2. RBAC and Ownership Enforcement (evaluated before file existence to prevent enumeration & redirects)
    user_org = getattr(user, "effective_organization", None) or getattr(user, "organization", None)
    if user.is_superuser and not getattr(user, "effective_organization", None):
        pass  # Global platform superuser has full administrative access
    elif role_code == Role.VENDOR_USER:
        vendor = getattr(user, "vendor", None)
        if not vendor:
            return HttpResponseForbidden("Access denied: No linked vendor profile.")

        from apps.sourcing.models import BidAttachment
        from apps.vendors.models import VendorDocument

        is_vendor_doc = VendorDocument.objects.filter(
            vendor=vendor, file__endswith=os.path.basename(normalized_path)
        ).exists()
        is_bid_att = BidAttachment.objects.filter(
            bid__vendor=vendor, file__endswith=os.path.basename(normalized_path)
        ).exists()

        if not (is_vendor_doc or is_bid_att or str(vendor.id) in normalized_path):
            return HttpResponseForbidden(
                "Access denied: Vendors may only access their own documents."
            )
    elif role_code in [Role.REQUESTER, Role.DEPT_APPROVER, Role.STORES_RECEIVER]:
        norm_lower = normalized_path.lower()
        if "contracts" in norm_lower:
            return HttpResponseForbidden(
                "Access denied: Legal contracts are restricted to Legal and Procurement."
            )
        if "vendor_docs" in norm_lower or "vendor_documents" in norm_lower or "kyc" in norm_lower:
            return HttpResponseForbidden(
                "Access denied: Vendor KYC records are restricted to Procurement and Legal."
            )
    elif role_code in [
        Role.SUPER_ADMIN,
        "SUPER_ADMIN",
        "ADMIN",
        Role.PROC_EXEC,
        Role.PROC_MGR,
        Role.LEGAL_MGR,
        Role.FINANCE_AP,
        Role.AUDITOR,
    ]:
        if user_org:
            from apps.contracts.models import ContractDocument
            from apps.requisitions.models import PRAttachment
            from apps.sourcing.models import BidAttachment
            from apps.vendors.models import VendorDocument

            fname = os.path.basename(normalized_path)
            other_org_doc = (
                VendorDocument.objects.filter(file__endswith=fname)
                .exclude(vendor__organization=user_org)
                .filter(vendor__organization__isnull=False)
                .exists()
                or ContractDocument.objects.filter(file__endswith=fname)
                .exclude(contract__vendor__organization=user_org)
                .filter(contract__vendor__organization__isnull=False)
                .exists()
                or PRAttachment.objects.filter(file__endswith=fname)
                .exclude(requisition__department__organization=user_org)
                .filter(requisition__department__organization__isnull=False)
                .exists()
                or BidAttachment.objects.filter(file__endswith=fname)
                .exclude(bid__vendor__organization=user_org)
                .filter(bid__vendor__organization__isnull=False)
                .exists()
            )
            if other_org_doc:
                return HttpResponseForbidden(
                    "Access denied: Cross-tenant media access is forbidden."
                )
            # Also block explicit cross-org path prefixes (e.g., org_b_secret.txt) if not owned by user_org
            norm_lower = normalized_path.lower()
            if "org_" in norm_lower and user_org.code.lower() not in norm_lower:
                return HttpResponseForbidden(
                    "Access denied: Cross-tenant media access is forbidden."
                )

    full_path = os.path.join(settings.MEDIA_ROOT, normalized_path)
    if not os.path.exists(full_path) or not os.path.isfile(full_path):
        base_name = os.path.basename(normalized_path)
        # Resilient fallback: Check if file belongs to a VendorDocument and stream directly
        if "vendor" in normalized_path.lower() or "kyc" in normalized_path.lower():
            try:
                from apps.vendors.models import VendorDocument

                doc = (
                    VendorDocument.objects.filter(file__endswith=base_name)
                    .select_related("vendor")
                    .first()
                    or VendorDocument.objects.filter(file__icontains=base_name)
                    .select_related("vendor")
                    .first()
                )
                if doc:
                    from apps.vendors.views import vendor_document_download_view

                    return vendor_document_download_view(request, doc.vendor.id, doc.id)
            except Exception:
                pass
        raise Http404("Document not found.")

    content_type, _ = mimetypes.guess_type(full_path)
    filename = os.path.basename(full_path)
    response = FileResponse(
        open(full_path, "rb"), content_type=content_type or "application/octet-stream"
    )
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response


def protected_vendor_document_view(request, file_path):
    """Alias for backwards compatibility with vendor_docs and vendor_documents specific routes."""
    import os

    from django.conf import settings

    norm_path = os.path.normpath(file_path).lstrip("/\\")
    if norm_path.startswith("vendor_docs") or norm_path.startswith("vendor_documents"):
        return protected_media_view(request, norm_path)

    req_path = getattr(request, "path", "") or ""
    preferred_dir = "vendor_docs" if "vendor_docs" in req_path else "vendor_documents"
    alternate_dir = "vendor_documents" if preferred_dir == "vendor_docs" else "vendor_docs"

    path_preferred = os.path.join(preferred_dir, norm_path)
    path_alternate = os.path.join(alternate_dir, norm_path)

    if os.path.exists(os.path.join(settings.MEDIA_ROOT, path_preferred)):
        return protected_media_view(request, path_preferred)
    if os.path.exists(os.path.join(settings.MEDIA_ROOT, path_alternate)):
        return protected_media_view(request, path_alternate)

    return protected_media_view(request, path_preferred)
