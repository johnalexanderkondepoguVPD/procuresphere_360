from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.models import Role
from apps.orders.models import POAmendment, PurchaseOrder
from apps.orders.selectors import scope_purchase_orders_queryset

from .forms import POAmendForm, PODraftEditForm

RECEIVABLE_PO_STATUSES = [
    PurchaseOrder.STATUS_ISSUED,
    PurchaseOrder.STATUS_ACKNOWLEDGED,
    PurchaseOrder.STATUS_PARTIAL_RECEIPT,
]


@login_required(login_url="/login/")
def list_view(request):
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )

    if role_code == Role.VENDOR_USER:
        raise PermissionDenied(
            "Vendors must access purchase orders via the Vendor Portal (/vendor/purchase-orders/)."
        )

    if role_code in (Role.REQUESTER, "REQUESTER"):
        messages.info(request, "Purchase Requesters manage procurement via the Requisitions desk.")
        return redirect("requisitions_list")

    scoped_qs = scope_purchase_orders_queryset(PurchaseOrder.objects.all(), user)
    active_tab = request.GET.get("tab", "receive").strip().lower()
    if active_tab != "deliveries":
        active_tab = "receive"

    if role_code == Role.STORES_RECEIVER:
        # Stores / Receiver sees POs eligible for receiving; prefetch receipts for delivery tracking
        items = (
            scoped_qs.filter(status__in=RECEIVABLE_PO_STATUSES)
            .select_related("vendor", "cost_center")
            .prefetch_related("lines", "receipts")
            .order_by("-created_at", "-po_number")
        )
    else:
        items = (
            scoped_qs.select_related("vendor", "cost_center")
            .prefetch_related("lines")
            .order_by("-created_at", "-po_number")
        )

    paginator = Paginator(items, 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    query_params = request.GET.copy()
    query_params.pop("page", None)
    querystring = query_params.urlencode()

    context = {
        "items": page_obj,
        "page_obj": page_obj,
        "paginator": paginator,
        "querystring": querystring,
        "role_code": role_code,
        "is_stores_receiver": role_code == Role.STORES_RECEIVER,
        "active_tab": active_tab,
        "receivable_statuses": RECEIVABLE_PO_STATUSES,
        "can_generate_po": getattr(user, "is_superuser", False)
        or role_code in (Role.PROC_EXEC, Role.PROC_MGR, Role.SUPER_ADMIN),
    }
    if role_code in [Role.PROC_MGR, "PROC_MGR"]:
        context["base_layout"] = "manager/base_manager.html"
    elif role_code in (Role.SUPER_ADMIN, "SUPER_ADMIN") or getattr(user, "is_superuser", False):
        context["base_layout"] = "layouts/superadmin_base.html"

    return render(
        request,
        "pages/orders/list.html",
        context,
    )


@login_required(login_url="/login/")
def detail_view(request, pk):
    from django.core.exceptions import PermissionDenied

    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )

    if role_code is None and not user.is_superuser:
        raise PermissionDenied("No role assigned. Contact your administrator.")

    po = get_object_or_404(
        scope_purchase_orders_queryset(PurchaseOrder.objects.all(), user)
        .select_related("vendor", "cost_center", "requisition", "acknowledged_by")
        .prefetch_related(
            "lines",
            "delivery_schedules",
            "amendments",
            "receipts__received_by",
            "receipts__lines__inspection",
        ),
        pk=pk,
    )

    # Scoping check: Stores Receiver only views receivable POs
    if role_code == Role.STORES_RECEIVER and po.status not in RECEIVABLE_PO_STATUSES:
        messages.warning(
            request,
            f"Purchase Order {po.po_number} is in '{po.get_status_display()}' status and is not currently eligible for goods receiving.",
        )
        return redirect("orders_list")

    if role_code == Role.VENDOR_USER:
        raise PermissionDenied(
            "Vendors must access purchase orders via the Vendor Portal (/vendor/purchase-orders/)."
        )

    lines = po.lines.all()
    delivery_schedules = po.delivery_schedules.select_related("po_line").all()
    amendments = po.amendments.select_related("requested_by").order_by("-amendment_number")
    can_amend = role_code in (Role.PROC_EXEC, Role.PROC_MGR, Role.SUPER_ADMIN) or (
        user.is_superuser
    )

    return render(
        request,
        "pages/orders/detail.html",
        {
            "po": po,
            "lines": lines,
            "delivery_schedules": delivery_schedules,
            "amendments": amendments,
            "can_amend": can_amend,
            "amend_form": POAmendForm(po=po) if can_amend else None,
            "role_code": role_code,
            "is_stores_receiver": role_code in (Role.STORES_RECEIVER, Role.SUPER_ADMIN)
            or user.is_superuser,
            "is_receivable": po.status in RECEIVABLE_PO_STATUSES,
            "base_layout": {
                Role.FINANCE_AP: "layouts/finance_base.html",
                Role.STORES_RECEIVER: "layouts/stores_base.html",
                Role.REQUESTER: "layouts/requester_base.html",
                Role.DEPT_APPROVER: "layouts/approver_base.html",
                Role.LEGAL_MGR: "layouts/legal_base.html",
                Role.PROC_MGR: "manager/base_manager.html",
                Role.AUDITOR: "audit/base_auditor.html",
                Role.SUPER_ADMIN: "layouts/superadmin_base.html",
                "FINANCE_AP": "layouts/finance_base.html",
                "STORES_RECEIVER": "layouts/stores_base.html",
                "REQUESTER": "layouts/requester_base.html",
                "DEPT_APPROVER": "layouts/approver_base.html",
                "LEGAL_MGR": "layouts/legal_base.html",
                "PROC_MGR": "manager/base_manager.html",
                "AUDITOR": "audit/base_auditor.html",
                "SUPER_ADMIN": "layouts/superadmin_base.html",
            }.get(
                role_code,
                (
                    "layouts/superadmin_base.html"
                    if getattr(user, "is_superuser", False)
                    else "base.html"
                ),
            ),
        },
    )


def _require_po_execute(user):
    """Procurement Executive PO execution RBAC (backend enforcement).

    PROC_EXEC owns PO execution; PROC_MGR governs amendments; SUPER_ADMIN retains
    full access. Vendor, Stores, Finance, Legal and Auditor roles are denied.
    """
    role_code = getattr(user, "role_code", None)
    if user.is_superuser:
        return
    if role_code not in (Role.PROC_EXEC, Role.PROC_MGR, Role.SUPER_ADMIN):
        raise PermissionDenied("Purchase order execution is restricted to procurement roles.")


def _is_htmx(request):
    return request.headers.get("HX-Request") == "true"


def _scoped_po_or_404(user, pk, queryset=None):
    """Fetches a Purchase Order under the caller's RBAC/organization scope (anti-IDOR)."""
    qs = queryset if queryset is not None else PurchaseOrder.objects.all()
    return get_object_or_404(scope_purchase_orders_queryset(qs, user), pk=pk)


@login_required(login_url="/login/")
def awards_pending_po_tab_view(request):
    """Pillar 4 HTMX tab: approved awards awaiting PO generation (real DB rows)."""
    _require_po_execute(request.user)
    from apps.sourcing.models import SourcingEvent

    pending = (
        SourcingEvent.objects.filter(
            status=SourcingEvent.STATUS_AWARDED,
            award_decisions__status="APPROVED",
        )
        .exclude(
            Q(
                purchase_orders__status__in=[
                    PurchaseOrder.STATUS_DRAFT,
                    PurchaseOrder.STATUS_APPROVAL,
                    PurchaseOrder.STATUS_APPROVED,
                    PurchaseOrder.STATUS_ISSUED,
                    PurchaseOrder.STATUS_ACKNOWLEDGED,
                    PurchaseOrder.STATUS_PARTIAL_RECEIPT,
                    PurchaseOrder.STATUS_COMPLETED,
                ]
            )
            | Q(
                award_decisions__purchase_orders__status__in=[
                    PurchaseOrder.STATUS_DRAFT,
                    PurchaseOrder.STATUS_APPROVAL,
                    PurchaseOrder.STATUS_APPROVED,
                    PurchaseOrder.STATUS_ISSUED,
                    PurchaseOrder.STATUS_ACKNOWLEDGED,
                    PurchaseOrder.STATUS_PARTIAL_RECEIPT,
                    PurchaseOrder.STATUS_COMPLETED,
                ]
            )
        )
        .select_related("requisition", "requisition__department")
        .prefetch_related("award_decisions__winning_bid__vendor")
        .order_by("-updated_at")
    )

    from apps.organization.models import CostCenter
    from apps.organization.selectors import resolve_user_scope_organization

    cost_centers = CostCenter.objects.select_related("department").order_by("code")
    scoped_org = resolve_user_scope_organization(request.user)
    if scoped_org:
        pending = pending.filter(requisition__department__organization=scoped_org)
        cost_centers = cost_centers.filter(department__organization=scoped_org)

    return render(
        request,
        "orders/partials/htmx_awards_pending.html",
        {"pending": pending, "cost_centers": cost_centers},
    )


@login_required(login_url="/login/")
@require_POST
def po_generate_from_award_htmx_view(request, event_id):
    """Wire button -> generate_po_from_award_service -> generate_purchase_order_service."""
    _require_po_execute(request.user)
    from apps.sourcing import services as sourcing_services
    from apps.sourcing.models import SourcingEvent

    event = get_object_or_404(
        SourcingEvent.objects.select_related("requisition__department"), pk=event_id
    )
    from apps.organization.selectors import resolve_user_scope_organization

    scoped_org = resolve_user_scope_organization(request.user)
    if scoped_org:
        event_org_id = getattr(
            getattr(event.requisition, "department", None), "organization_id", None
        )
        if event_org_id and event_org_id != scoped_org.id:
            raise Http404("Sourcing event not found.")
    cost_center = None
    cost_center_id = (request.POST.get("cost_center_id") or "").strip()
    if cost_center_id:
        from apps.organization.models import CostCenter

        cost_center_qs = CostCenter.objects.all()
        if scoped_org:
            cost_center_qs = cost_center_qs.filter(department__organization=scoped_org)
        cost_center = get_object_or_404(cost_center_qs, pk=cost_center_id)
    try:
        po = sourcing_services.generate_po_from_award_service(
            event=event, user=request.user, cost_center=cost_center
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        if _is_htmx(request):
            return render(
                request,
                "orders/partials/htmx_action_result.html",
                {"success": False, "errors": exc.messages},
                status=400,
            )
        return redirect("evaluation_event", event_id=event.id)
    messages.success(
        request,
        f"Purchase Order {po.po_number} generated from the award as a draft. Submit it for approval to continue the lifecycle.",
    )
    if _is_htmx(request):
        response = render(
            request,
            "orders/partials/htmx_action_result.html",
            {"success": True, "po": po},
        )
        response["HX-Trigger"] = "po-generated"
        return response
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
def po_edit_draft_view(request, pk):
    """HTMX modal: edit quantities/prices on a DRAFT PO before submission."""
    _require_po_execute(request.user)
    po = _scoped_po_or_404(
        request.user,
        pk,
        PurchaseOrder.objects.select_related("vendor", "cost_center").prefetch_related("lines"),
    )
    if po.status != PurchaseOrder.STATUS_DRAFT:
        raise PermissionDenied(
            "Only draft purchase orders can be edited directly. Use a change order."
        )

    form = PODraftEditForm(request.POST or None, po=po)
    if request.method == "POST" and form.is_valid():
        try:
            from .services import update_draft_purchase_order_service

            update_draft_purchase_order_service(
                po=po,
                actor=request.user,
                updated_line_items=form.build_updated_line_items(),
            )
            messages.success(
                request,
                f"Draft Purchase Order {po.po_number} updated. Submit it for approval when ready.",
            )
            return redirect("order_detail", pk=po.id)
        except ValidationError as exc:
            messages.error(
                request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            )

    rows = [
        {
            "line": line,
            "qty_field": form[f"quantity_{line.id}"],
            "price_field": form[f"unit_price_{line.id}"],
        }
        for line in po.lines.all()
    ]
    return render(
        request,
        "orders/partials/po_draft_edit_modal.html",
        {"po": po, "form": form, "line_rows": rows},
    )


@login_required(login_url="/login/")
def po_amend_modal_view(request, pk):
    """HTMX modal: GET shows reason + line edits; POST calls amend_purchase_order_service."""
    _require_po_execute(request.user)
    po = _scoped_po_or_404(
        request.user,
        pk,
        PurchaseOrder.objects.select_related("vendor", "cost_center").prefetch_related("lines"),
    )
    if po.status == PurchaseOrder.STATUS_CANCELLED:
        raise PermissionDenied("Cancelled purchase orders cannot be amended.")

    def _modal_context(bound_form):
        rows = []
        for line in po.lines.all():
            rows.append(
                {
                    "line": line,
                    "qty_field": bound_form[f"quantity_{line.id}"],
                    "price_field": bound_form[f"unit_price_{line.id}"],
                }
            )
        return {"po": po, "form": bound_form, "line_rows": rows}

    if request.method == "POST":
        form = POAmendForm(request.POST, po=po)
        if form.is_valid():
            from .services import amend_purchase_order_service

            try:
                amendment = amend_purchase_order_service(
                    po=po,
                    reason=form.cleaned_data["reason"],
                    updated_line_items=form.build_updated_line_items(),
                    requested_by_user=request.user,
                )
            except ValidationError as exc:
                form.add_error(None, exc)
                return render(
                    request,
                    "orders/partials/htmx_amend_modal.html",
                    _modal_context(form),
                    status=400,
                )
            messages.success(
                request,
                f"PO Amendment #{amendment.amendment_number} requested for {po.po_number}. "
                "The order is in AMENDMENT_PENDING status awaiting manager approval.",
            )
            if _is_htmx(request):
                response = render(
                    request,
                    "orders/partials/htmx_action_result.html",
                    {"success": True, "po": po, "amendment": amendment},
                )
                response["HX-Trigger"] = "po-amended"
                return response
            return redirect("order_detail", pk=po.id)
        return render(
            request,
            "orders/partials/htmx_amend_modal.html",
            _modal_context(form),
            status=400,
        )
    return render(
        request,
        "orders/partials/htmx_amend_modal.html",
        _modal_context(POAmendForm(po=po)),
    )


@login_required(login_url="/login/")
@require_POST
def po_approve_amendment_view(request, pk, amendment_id):
    """Procurement Manager approves a pending PO amendment."""
    _require_po_execute(request.user)
    role_code = getattr(request.user, "role_code", None) or (
        request.user.role.code if hasattr(request.user, "role") and request.user.role else None
    )
    if not (request.user.is_superuser or role_code in (Role.PROC_MGR, Role.SUPER_ADMIN)):
        raise PermissionDenied("Only Procurement Manager or Super Admin can approve amendments.")
    from .models import POAmendment
    from .services import approve_po_amendment_service, reject_po_amendment_service

    po = _scoped_po_or_404(request.user, pk)
    amendment = get_object_or_404(POAmendment, pk=amendment_id, po=po)
    action = request.POST.get("action", "approve")
    comments = request.POST.get("comments", "").strip()
    try:
        if action == "reject":
            reject_po_amendment_service(
                amendment=amendment, approver=request.user, reason=comments or "Rejected"
            )
            messages.success(request, f"Amendment #{amendment.amendment_number} rejected.")
        else:
            approve_po_amendment_service(
                amendment=amendment, approver=request.user, comments=comments
            )
            messages.success(
                request,
                f"Amendment #{amendment.amendment_number} approved. PO {po.po_number} updated to V{po.version}.",
            )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
def po_amendments_partial_view(request, pk):
    """HTMX fragment: immutable amendment/version history for a PO."""
    _require_po_execute(request.user)
    po = _scoped_po_or_404(request.user, pk)
    amendments = po.amendments.select_related("requested_by").order_by("-amendment_number")
    return render(
        request,
        "orders/partials/htmx_amendments.html",
        {"po": po, "amendments": amendments},
    )


@login_required(login_url="/login/")
def po_create_view(request):
    """View & modal to issue a purchase order."""
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not user.is_superuser and role_code not in (Role.SUPER_ADMIN, Role.PROC_EXEC, Role.PROC_MGR):
        raise PermissionDenied("Only Procurement users can issue purchase orders.")

    if request.method == "POST":
        from decimal import Decimal

        from apps.organization.models import CostCenter
        from apps.requisitions.models import PurchaseRequisition
        from apps.vendors.models import Vendor

        from .services import generate_purchase_order_service

        vendor_id = request.POST.get("vendor_id")
        cost_center_id = request.POST.get("cost_center_id")
        req_id = request.POST.get("requisition_id")
        item_name = request.POST.get("item_name", "Line Item")
        qty = request.POST.get("quantity", "1")
        price = request.POST.get("unit_price", "0")
        terms = request.POST.get(
            "terms_and_conditions",
            "Standard HPE Enterprise Procurement Terms & Conditions",
        )

        vendor = get_object_or_404(Vendor, pk=vendor_id)
        cost_center = get_object_or_404(CostCenter, pk=cost_center_id)
        requisition = PurchaseRequisition.objects.filter(pk=req_id).first() if req_id else None

        line_items = [
            {
                "item_description": item_name,
                "quantity": Decimal(str(qty)),
                "unit_price": Decimal(str(price)),
                "unit_of_measure": "EA",
            }
        ]

        po = generate_purchase_order_service(
            vendor=vendor,
            cost_center=cost_center,
            line_items=line_items,
            created_by_user=user,
            requisition=requisition,
            terms_and_conditions=terms,
        )
        messages.success(
            request,
            f"Purchase Order {po.po_number} created as a draft. Submit it for approval to continue the lifecycle.",
        )
        return redirect("order_detail", pk=po.pk)

    from apps.organization.models import CostCenter
    from apps.organization.selectors import resolve_user_scope_organization
    from apps.requisitions.models import PurchaseRequisition
    from apps.vendors.models import Vendor

    vendors = Vendor.objects.filter(status=Vendor.STATUS_ACTIVE).order_by("legal_name")
    scoped_org = resolve_user_scope_organization(user)
    cost_centers = CostCenter.objects.select_related("department").order_by("code")
    if scoped_org:
        cost_centers = cost_centers.filter(department__organization=scoped_org)
    requisitions = PurchaseRequisition.objects.filter(
        status=PurchaseRequisition.STATUS_APPROVED
    ).order_by("-created_at")
    if scoped_org:
        requisitions = requisitions.filter(department__organization=scoped_org)

    return render(
        request,
        "orders/partials/po_create_modal.html",
        {
            "vendors": vendors,
            "cost_centers": cost_centers,
            "requisitions": requisitions,
        },
    )


@login_required(login_url="/login/")
@require_POST
def po_approve_action_view(request, pk):
    """Procurement Manager or Super Admin approval of a PO in APPROVAL or DRAFT status."""
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else Role.SUPER_ADMIN
    )
    if role_code not in [Role.SUPER_ADMIN, Role.PROC_MGR] and not user.is_superuser:
        raise PermissionDenied(
            "Only Procurement Managers or Super Admin can approve purchase orders."
        )

    po = _scoped_po_or_404(request.user, pk)
    comments = request.POST.get("comments", "Approved").strip()
    try:
        from .services import approve_purchase_order_service

        approve_purchase_order_service(po=po, approver=user, comments=comments)
        messages.success(
            request,
            f"Purchase Order {po.po_number} approved. It is ready to be issued to {po.vendor.legal_name}.",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
@require_POST
def po_reject_action_view(request, pk):
    """Procurement Manager or Super Admin rejects a PO in approval (APPROVAL -> DRAFT)."""
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if role_code not in [Role.SUPER_ADMIN, Role.PROC_MGR] and not user.is_superuser:
        raise PermissionDenied(
            "Only Procurement Managers or Super Admin can reject purchase orders."
        )

    po = _scoped_po_or_404(request.user, pk)
    reason = request.POST.get("reason", "").strip()
    try:
        from .services import reject_purchase_order_service

        reject_purchase_order_service(po=po, approver=user, reason=reason)
        messages.success(
            request,
            f"Purchase Order {po.po_number} rejected and returned to draft.",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
@require_POST
def po_cancel_action_view(request, pk):
    """Procurement Manager governance action to cancel a PO and release commitment."""
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if role_code not in [Role.SUPER_ADMIN, Role.PROC_MGR] and not user.is_superuser:
        raise PermissionDenied(
            "Only Procurement Managers or Super Admin can cancel purchase orders."
        )

    po = _scoped_po_or_404(user, pk)
    reason = request.POST.get("reason", "").strip()
    try:
        from .services import cancel_purchase_order_governance_service

        cancel_purchase_order_governance_service(po=po, actor=user, reason=reason)
        messages.success(
            request,
            f"Purchase Order {po.po_number} cancelled. Any unfulfilled commitment was released back to the budget.",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
@require_POST
def po_issue_action_view(request, pk):
    """Procurement Executive issues an approved PO to the vendor (APPROVED -> ISSUED)."""
    user = request.user
    _require_po_execute(user)
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if not (user.is_superuser or role_code in (Role.PROC_EXEC, Role.SUPER_ADMIN)):
        raise PermissionDenied(
            "Only Procurement Executives or Super Admin can issue purchase orders."
        )

    po = _scoped_po_or_404(request.user, pk)
    try:
        from .services import issue_purchase_order_service

        issue_purchase_order_service(po=po, actor=user)
        messages.success(
            request,
            f"Purchase Order {po.po_number} issued to {po.vendor.legal_name}. Vendor acknowledgement is now required.",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
@require_POST
def po_request_changes_action_view(request, pk):
    """Procurement Manager requests changes on a PO under review (APPROVAL -> DRAFT)."""
    user = request.user
    role_code = getattr(user, "role_code", None) or (
        user.role.code if hasattr(user, "role") and user.role else None
    )
    if role_code not in [Role.SUPER_ADMIN, Role.PROC_MGR] and not user.is_superuser:
        raise PermissionDenied(
            "Only Procurement Managers or Super Admin can request changes on purchase orders."
        )

    po = _scoped_po_or_404(request.user, pk)
    note = request.POST.get("note", "").strip()
    try:
        from .services import request_changes_purchase_order_service

        request_changes_purchase_order_service(po=po, reviewer=user, note=note)
        messages.success(
            request,
            f"Change request recorded on Purchase Order {po.po_number}. It has been returned to draft.",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
@require_POST
def po_submit_approval_action_view(request, pk):
    """Procurement Executive action to submit draft PO for approval."""
    user = request.user
    _require_po_execute(user)
    po = _scoped_po_or_404(request.user, pk)
    try:
        from .services import submit_purchase_order_for_approval_service

        submit_purchase_order_for_approval_service(po=po, actor=user)
        messages.success(request, f"Purchase Order {po.po_number} submitted for manager review.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
def po_amendment_approve_view(request, pk, amendment_id):
    """Procurement Manager action to approve a pending PO amendment."""
    _require_po_execute(request.user)
    po = _scoped_po_or_404(request.user, pk)
    amendment = get_object_or_404(POAmendment, pk=amendment_id, po=po)

    if request.method == "POST":
        comments = request.POST.get("comments", "").strip()
        from .services import approve_po_amendment_service

        try:
            approve_po_amendment_service(
                amendment=amendment,
                approver=request.user,
                comments=comments,
            )
            messages.success(
                request,
                f"PO Amendment #{amendment.amendment_number} approved! PO {po.po_number} is now V{po.version} (requires supplier re-acknowledgement).",
            )
        except ValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, "messages") else str(exc)
            messages.error(request, msg)

    if _is_htmx(request):
        amendments = po.amendments.select_related("requested_by", "approved_by").order_by(
            "-amendment_number"
        )
        response = render(
            request,
            "orders/partials/htmx_amendments.html",
            {
                "po": po,
                "amendments": amendments,
                "role_code": getattr(request.user, "role_code", None)
                or (request.user.role.code if getattr(request.user, "role", None) else None),
            },
        )
        response["HX-Trigger"] = "po-amended"
        return response
    return redirect("order_detail", pk=po.id)


@login_required(login_url="/login/")
def po_amendment_reject_view(request, pk, amendment_id):
    """Procurement Manager action to reject a pending PO amendment."""
    _require_po_execute(request.user)
    po = _scoped_po_or_404(request.user, pk)
    amendment = get_object_or_404(POAmendment, pk=amendment_id, po=po)

    if request.method == "POST":
        reason = request.POST.get("reason", "").strip()
        if not reason:
            messages.error(request, "Rejection justification reason is mandatory.")
        else:
            from .services import reject_po_amendment_service

            try:
                reject_po_amendment_service(
                    amendment=amendment,
                    rejector=request.user,
                    reason=reason,
                )
                messages.success(
                    request,
                    f"PO Amendment #{amendment.amendment_number} rejected. PO {po.po_number} reverted to operational status.",
                )
            except ValidationError as exc:
                msg = exc.messages[0] if hasattr(exc, "messages") else str(exc)
                messages.error(request, msg)

    if _is_htmx(request):
        amendments = po.amendments.select_related("requested_by", "approved_by").order_by(
            "-amendment_number"
        )
        response = render(
            request,
            "orders/partials/htmx_amendments.html",
            {
                "po": po,
                "amendments": amendments,
                "role_code": getattr(request.user, "role_code", None)
                or (request.user.role.code if getattr(request.user, "role", None) else None),
            },
        )
        response["HX-Trigger"] = "po-amended"
        return response
    return redirect("order_detail", pk=po.id)
