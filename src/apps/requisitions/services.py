import logging
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import User
from apps.approvals.models import ApprovalAction, ApprovalPolicy
from apps.approvals.services import (
    evaluate_approval_chain,
    load_active_policies_for_module,
    record_approval_action_service,
)
from apps.audit.models import AuditLog
from apps.audit.services import create_audit_log_service
from apps.budgets.services import (
    BudgetOverrunException,
    check_and_reserve_budget_service,
    release_budget_reservation_service,
)
from apps.core.validators import validate_pr_attachment
from apps.notifications.models import Notification
from apps.organization.models import CostCenter, Department

from .models import PRAttachment, PRLine, PurchaseRequisition

logger = logging.getLogger(__name__)


@transaction.atomic
def create_purchase_requisition_service(
    *,
    title: str,
    justification: str,
    requester: User,
    department: Department,
    cost_center: CostCenter,
    requested_delivery_date,
    line_items: list,
    attachments: list = None,
) -> PurchaseRequisition:
    """
    Creates a new PurchaseRequisition in DRAFT status with atomic document number generation.
    """
    if not line_items:
        raise ValidationError("Purchase Requisition must contain at least one line item.")

    if getattr(requester, "cost_center", None) and requester.cost_center != cost_center:
        raise ValidationError(
            f"Requester '{requester.email}' is only authorized to create requisitions for Cost Center '{requester.cost_center.code}'."
        )

    if cost_center.department_id != department.id:
        raise ValidationError(
            f"Cost Center '{cost_center.code}' ({cost_center.name}) does not belong to Department '{department.name}'."
        )

    if requested_delivery_date:
        from datetime import date, datetime

        if isinstance(requested_delivery_date, str):
            try:
                deliv_obj = datetime.strptime(
                    str(requested_delivery_date).split("T")[0], "%Y-%m-%d"
                ).date()
            except ValueError:
                deliv_obj = None
        elif isinstance(requested_delivery_date, (datetime, date)):
            deliv_obj = (
                requested_delivery_date
                if isinstance(requested_delivery_date, date)
                else requested_delivery_date.date()
            )
        else:
            deliv_obj = None

        if deliv_obj and deliv_obj < timezone.now().date():
            raise ValidationError("Requested delivery date cannot be in the past.")

    from apps.core.services import generate_document_number

    pr_number = generate_document_number(PurchaseRequisition, "pr_number", "PR")

    pr = PurchaseRequisition.objects.create(
        pr_number=pr_number,
        title=title,
        justification=justification,
        requester=requester,
        department=department,
        cost_center=cost_center,
        status=PurchaseRequisition.STATUS_DRAFT,
        requested_delivery_date=requested_delivery_date,
        total_amount=Decimal("0.00"),
    )

    total = Decimal("0.00")
    for item in line_items:
        if "quantity" not in item:
            raise ValidationError(
                f"Quantity is required for line item '{item.get('item_description', '')}'."
            )
        if "estimated_unit_price" not in item:
            raise ValidationError(
                f"Estimated unit price is required for line item '{item.get('item_description', '')}'."
            )
        try:
            qty = Decimal(str(item["quantity"]))
        except Exception:
            raise ValidationError(
                f"Quantity for line item '{item.get('item_description', '')}' must be a valid number."
            )
        try:
            unit_price = Decimal(str(item["estimated_unit_price"]))
        except Exception:
            raise ValidationError(
                f"Estimated unit price for line item '{item.get('item_description', '')}' must be a valid number."
            )

        if qty <= Decimal("0.00"):
            raise ValidationError(
                f"Quantity for line item '{item.get('item_description', '')}' must be greater than zero."
            )
        if qty % 1 != 0:
            raise ValidationError(
                f"Quantity for line item '{item.get('item_description', '')}' must be a whole number (no decimal points allowed)."
            )
        if unit_price <= Decimal("0.00"):
            raise ValidationError(
                f"Estimated unit price for line item '{item.get('item_description', '')}' must be greater than zero."
            )
        line = PRLine.objects.create(
            requisition=pr,
            item_description=item["item_description"],
            quantity=qty,
            unit_of_measure=item.get("unit_of_measure", "EA"),
            estimated_unit_price=unit_price,
            specifications=item.get("specifications", ""),
        )
        total += line.estimated_total

    pr.total_amount = total

    # We don't block Drafts from being created if over budget.
    # The actual budget reservation and BudgetOverrunException routing happens when the PR is submitted.

    pr.save(update_fields=["total_amount", "updated_at"])

    if attachments:
        for uploaded_file in attachments:
            validate_pr_attachment(uploaded_file)
            PRAttachment.objects.create(
                requisition=pr,
                uploaded_by=requester,
                title=uploaded_file.name,
                file=uploaded_file,
            )

    create_audit_log_service(
        actor=requester,
        action=AuditLog.ACTION_CREATE,
        target_model="PurchaseRequisition",
        target_object_id=str(pr.id),
        new_state={
            "pr_number": pr.pr_number,
            "total_amount": str(pr.total_amount),
            "status": pr.status,
        },
    )

    return pr


def resolve_requisition_organization(requisition: PurchaseRequisition):
    """Resolve the effective organization for a PurchaseRequisition consistently across preview and execution."""
    dept = getattr(requisition, "department", None)
    if dept and getattr(dept, "organization", None):
        return dept.organization
    cc = getattr(requisition, "cost_center", None)
    if cc and getattr(cc, "department", None) and getattr(cc.department, "organization", None):
        return cc.department.organization
    requester = getattr(requisition, "requester", None)
    return getattr(requester, "effective_organization", None) if requester else None


@transaction.atomic
def submit_purchase_requisition_service(
    *, requisition: PurchaseRequisition, user: User, allow_budget_exception: bool = False
) -> PurchaseRequisition:
    """
    Submits a PR for approval:
    1. Evaluates server-side approval chain.
    2. Runs pre-approval budget check & locks reservation.
    3. Transitions PR status to SUBMITTED / MANAGER_REVIEW.
    """
    requisition = (
        PurchaseRequisition.objects.select_for_update(of=("self",))
        .select_related(
            "requester",
            "requester__organization",
            "requester__department",
            "requester__department__organization",
            "requester__cost_center__department__organization",
            "department",
            "department__organization",
            "cost_center",
            "cost_center__department",
            "cost_center__department__organization",
        )
        .get(id=requisition.id)
    )
    if requisition.status != PurchaseRequisition.STATUS_DRAFT:
        raise ValidationError(
            f"Cannot submit requisition in status '{requisition.status}'. Must be DRAFT."
        )

    if not requisition.lines.exists():
        raise ValidationError("Purchase Requisition must contain at least one line item.")

    if requisition.total_amount <= Decimal("0.00"):
        raise ValidationError("Requisition total amount must be greater than zero.")

    # Evaluate approval policy (PR-08 fail-closed on missing policy)
    req_org = resolve_requisition_organization(requisition)
    preloaded_pr_policies = load_active_policies_for_module(ApprovalPolicy.MODULE_PR)
    delegate_cache = {}
    chain = evaluate_approval_chain(
        module=ApprovalPolicy.MODULE_PR,
        amount=requisition.total_amount,
        department=requisition.department,
        cost_center=requisition.cost_center,
        organization=req_org,
        preloaded_policies=preloaded_pr_policies,
        delegate_cache=delegate_cache,
    )
    requisition._preloaded_pr_policies = preloaded_pr_policies
    requisition._delegate_cache = delegate_cache
    requisition._evaluated_chain = chain
    if not chain:
        dept_name = requisition.department.name if requisition.department else "Global"
        raise ValidationError(
            f"No active approval policy found matching requisition amount ₹{requisition.total_amount:,.2f} "
            f"and department '{dept_name}'. Submission rejected under fail-closed routing rule."
        )

    try:
        # Execute budget reservation check
        check_and_reserve_budget_service(requisition=requisition, requested_by_user=user)
        requisition.status = PurchaseRequisition.STATUS_MANAGER_REVIEW
    except BudgetOverrunException:
        if allow_budget_exception:
            # Explicitly authorized route to budget exception review
            requisition.status = PurchaseRequisition.STATUS_BUDGET_REVIEW
        else:
            cc_code = requisition.cost_center.code if requisition.cost_center else "N/A"
            raise ValidationError(
                f"Insufficient budget for Cost Center '{cc_code}'. "
                f"Requested: ₹{requisition.total_amount:,.2f}. Requisition submission rejected under fail-closed budget policy."
            )

    previous_status = PurchaseRequisition.STATUS_DRAFT
    requisition.save(update_fields=["status", "updated_at"])

    record_approval_action_service(
        target_object_id=requisition.id,
        target_model_name="PurchaseRequisition",
        actor=user,
        action=ApprovalAction.ACTION_SUBMIT,
        previous_state=previous_status,
        new_state=requisition.status,
        comments="PR submitted for approval workflow.",
        _skip_audit=True,
    )

    create_audit_log_service(
        actor=user,
        action=AuditLog.ACTION_SUBMIT,
        target_model="PurchaseRequisition",
        target_object_id=str(requisition.id),
        previous_state={"status": previous_status, "pr_number": requisition.pr_number},
        new_state={
            "pr_number": requisition.pr_number,
            "status": requisition.status,
            "total_amount": str(requisition.total_amount),
        },
    )

    # Notify Department Approvers via Notification model scoped strictly to requisition organization
    from django.db.models import Q

    from apps.accounts.models import Role, User
    from apps.notifications.models import Notification

    target_org = (
        requisition.department.organization
        if requisition.department and requisition.department.organization
        else (
            requisition.cost_center.department.organization
            if requisition.cost_center and requisition.cost_center.department
            else getattr(requisition.requester, "effective_organization", None)
        )
    )

    approvers_qs = User.objects.filter(role__code=Role.DEPT_APPROVER, is_active=True)
    approver_list = None
    if requisition.department:
        dept_approver_list = list(approvers_qs.filter(department=requisition.department))
        if dept_approver_list:
            approver_list = dept_approver_list
        elif target_org:
            approver_list = list(
                approvers_qs.filter(
                    Q(organization=target_org) | Q(department__organization=target_org)
                )
            )
    elif target_org:
        approver_list = list(
            approvers_qs.filter(Q(organization=target_org) | Q(department__organization=target_org))
        )
    if approver_list is None:
        approver_list = list(approvers_qs)

    if requisition.cost_center and requisition.cost_center.manager_id:
        if all(u.id != requisition.cost_center.manager_id for u in approver_list):
            approver_list.append(requisition.cost_center.manager)

    notifications_to_create = []
    if requisition.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
        finance_users = User.objects.filter(role__code=Role.FINANCE_AP, is_active=True)
        if target_org:
            finance_users = finance_users.filter(
                Q(organization=target_org) | Q(department__organization=target_org)
            )
        for fin_user in finance_users:
            notifications_to_create.append(
                Notification(
                    recipient=fin_user,
                    notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                    title=f"Budget Exception Alert: PR {requisition.pr_number} Exceeds Budget",
                    message=f"Requisition {requisition.pr_number} (₹{requisition.total_amount:,.2f}) exceeds available budget for Cost Center {requisition.cost_center.code} and requires Finance AP budget exception approval.",
                    target_url=f"/requisitions/{requisition.id}/",
                )
            )
        for approver in approver_list:
            notifications_to_create.append(
                Notification(
                    recipient=approver,
                    notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                    title=f"Budget Alert: PR {requisition.pr_number} Exceeds Budget",
                    message=f"Requisition {requisition.pr_number} (₹{requisition.total_amount:,.2f}) exceeds available budget for Cost Center {requisition.cost_center.code} and is queued for Finance AP budget exception review.",
                    target_url=f"/requisitions/{requisition.id}/",
                )
            )
    else:
        for approver in approver_list:
            notifications_to_create.append(
                Notification(
                    recipient=approver,
                    notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                    title=f"New PR Approval Request: {requisition.pr_number}",
                    message=f"Requisition {requisition.pr_number} ({requisition.title}) amounting to ₹{requisition.total_amount:,.2f} requires your department approval review.",
                    target_url=f"/requisitions/{requisition.id}/",
                )
            )
    if notifications_to_create:
        Notification.objects.bulk_create(notifications_to_create)

    return requisition


@transaction.atomic
def approve_purchase_requisition_service(
    *, requisition: PurchaseRequisition, approver: User, comments: str = ""
) -> PurchaseRequisition:
    """
    Approves a PR through its multi-step approval policy chain.
    Advances the step sequence or completes with APPROVED on final step (SMK-PR-050).
    Enforces that the approver is authorized for the current step (SMK-AP-005).
    """
    allowed_statuses = [
        PurchaseRequisition.STATUS_SUBMITTED,
        PurchaseRequisition.STATUS_MANAGER_REVIEW,
        PurchaseRequisition.STATUS_BUDGET_REVIEW,
    ]
    requisition = (
        PurchaseRequisition.objects.select_for_update(of=("self",))
        .select_related(
            "requester",
            "requester__organization",
            "requester__department",
            "requester__department__organization",
            "requester__cost_center__department__organization",
            "department",
            "department__organization",
            "cost_center",
            "cost_center__department",
            "cost_center__department__organization",
        )
        .get(id=requisition.id)
    )
    if requisition.status not in allowed_statuses:
        raise ValidationError(f"Cannot approve requisition in status '{requisition.status}'.")

    if requisition.requester_id == approver.id and not approver.is_superuser:
        raise ValidationError(
            "Self-approval is strictly prohibited: Requesters cannot approve their own Purchase Requisitions."
        )

    from apps.accounts.models import Role, User
    from apps.notifications.models import Notification

    previous_status = requisition.status

    if requisition.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
        approver_role_code = getattr(approver, "role_code", None) or (
            approver.role.code if hasattr(approver, "role") and approver.role else None
        )
        if not (
            approver.is_superuser
            or approver_role_code in [Role.FINANCE_AP, Role.PROC_MGR, Role.SUPER_ADMIN]
        ):
            raise ValidationError(
                "Permission Denied: Only Finance AP or Procurement Manager can approve a budget overrun exception."
            )

        # Check if cost center budget allows overspend
        from apps.budgets.models import Budget

        budget = Budget.objects.filter(cost_center=requisition.cost_center).first()
        if (
            budget
            and not budget.allow_overspend
            and requisition.total_amount > budget.available_amount
        ):
            raise ValidationError(
                f"Budget overspend is not permitted for Cost Center '{requisition.cost_center.code}'. "
                f"allow_overspend is disabled and requested amount (₹{requisition.total_amount:,.2f}) exceeds available budget (₹{budget.available_amount:,.2f})."
            )

        # Finance AP (or Procurement Manager fallback) is approving an overrun explicitly, force the reservation
        check_and_reserve_budget_service(
            requisition=requisition, requested_by_user=approver, force_overrun=True
        )
        requisition.status = PurchaseRequisition.STATUS_APPROVED
        requisition.save(update_fields=["status", "updated_at"])

        actor_label = (
            "Finance AP" if approver_role_code == Role.FINANCE_AP else "Procurement Manager"
        )
        record_approval_action_service(
            target_object_id=requisition.id,
            target_model_name="PurchaseRequisition",
            actor=approver,
            action=ApprovalAction.ACTION_APPROVE,
            previous_state=previous_status,
            new_state=requisition.status,
            comments=comments or f"Budget overrun exception approved by {actor_label}.",
        )

        notifications_to_create = []
        if requisition.requester:
            notifications_to_create.append(
                Notification(
                    recipient=requisition.requester,
                    notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                    title=f"Requisition Approved: {requisition.pr_number}",
                    message=f"Your requisition {requisition.pr_number} has been approved by {actor_label} (Budget Overrun Exception) and is progressing to sourcing/PO execution.",
                    target_url=f"/requisitions/{requisition.id}/",
                )
            )
        try:
            proc_execs = User.objects.filter(role__code=Role.PROC_EXEC, is_active=True)
            for pe in proc_execs:
                notifications_to_create.append(
                    Notification(
                        recipient=pe,
                        notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                        title="Approved PR Ready for Sourcing",
                        message=f"Requisition {requisition.pr_number} has been approved by {approver.email} and is ready on your Sourcing Intake.",
                        target_url=f"/requisitions/{requisition.id}/",
                    )
                )
            if notifications_to_create:
                Notification.objects.bulk_create(notifications_to_create)
        except Exception:
            logger.exception(
                "Failed to dispatch budget-exception approval notifications for PR %s",
                requisition.pr_number,
            )

        return requisition

    # Evaluate approval chain for this requisition
    req_org = resolve_requisition_organization(requisition)
    preloaded_pr_policies = load_active_policies_for_module(ApprovalPolicy.MODULE_PR)
    delegate_cache = {}
    chain = evaluate_approval_chain(
        module=ApprovalPolicy.MODULE_PR,
        amount=requisition.total_amount,
        department=requisition.department,
        cost_center=requisition.cost_center,
        organization=req_org,
        preloaded_policies=preloaded_pr_policies,
        delegate_cache=delegate_cache,
    )
    requisition._preloaded_pr_policies = preloaded_pr_policies
    requisition._delegate_cache = delegate_cache
    requisition._evaluated_chain = chain

    # Determine completed approval steps
    existing_approvals = ApprovalAction.objects.filter(
        target_object_id=requisition.id,
        target_model_name="PurchaseRequisition",
        action=ApprovalAction.ACTION_APPROVE,
    ).order_by("created_at")
    current_step_index = existing_approvals.count()

    if existing_approvals.filter(actor=approver).exists() and not approver.is_superuser:
        raise ValidationError(
            "Segregation of duties violation: You have already approved a step in this approval workflow."
        )

    current_policy_step = None
    if chain:
        if current_step_index >= len(chain):
            raise ValidationError(
                "All approval steps for this requisition have already been completed."
            )

        step_info = chain[current_step_index]
        current_policy_step = step_info["policy_step"]
        required_role = step_info["approver_role"]
        specific_approver = step_info["specific_approver"]
        effective_approver = step_info["effective_approver"]

        # Validate approver authorization for this step (SMK-AP-005)
        is_authorized = False
        approver_role_code = getattr(approver, "role_code", None) or (
            approver.role.code if hasattr(approver, "role") and approver.role else None
        )
        if approver.is_superuser or approver_role_code == Role.SUPER_ADMIN:
            is_authorized = True
        elif specific_approver:
            if approver == effective_approver or approver == specific_approver:
                is_authorized = True
        else:
            if (getattr(approver, "role_id", None) == required_role.id) or (
                approver_role_code == required_role.code
            ):
                if required_role.code == Role.DEPT_APPROVER:
                    req_dept = requisition.department or (
                        requisition.cost_center.department if requisition.cost_center else None
                    )
                    if (
                        approver.department_id
                        and req_dept
                        and approver.department_id != req_dept.id
                    ) and not (
                        requisition.cost_center
                        and approver.id == requisition.cost_center.manager_id
                    ):
                        has_own_approver = (
                            User.objects.filter(
                                role__code=Role.DEPT_APPROVER,
                                department=req_dept,
                                is_active=True,
                            )
                            .exclude(id=approver.id)
                            .exists()
                        )
                        if has_own_approver:
                            raise ValidationError(
                                "Department Approver can only approve requisitions for their own department."
                            )
                    is_authorized = True
                else:
                    is_authorized = True
            elif approver_role_code == Role.DEPT_APPROVER and getattr(
                required_role, "code", None
            ) in [Role.PROC_MGR, "PROC_MGR"]:
                req_dept = requisition.department or (
                    requisition.cost_center.department if requisition.cost_center else None
                )
                if (
                    approver.department_id and req_dept and approver.department_id != req_dept.id
                ) and not (
                    requisition.cost_center and approver.id == requisition.cost_center.manager_id
                ):
                    has_own_approver = (
                        User.objects.filter(
                            role__code=Role.DEPT_APPROVER,
                            department=req_dept,
                            is_active=True,
                        )
                        .exclude(id=approver.id)
                        .exists()
                    )
                    if has_own_approver:
                        raise ValidationError(
                            "Department Approver can only approve requisitions for their own department."
                        )
                is_authorized = True
            elif approver_role_code == Role.PROC_MGR and (
                required_role.code == Role.PROC_MGR or len(chain) == 1
            ):
                is_authorized = True

        # Enforce multi-tenant organization boundary: Approver must belong to the requisition's organization
        target_org = (
            requisition.department.organization
            if requisition.department and requisition.department.organization
            else (
                requisition.cost_center.department.organization
                if requisition.cost_center and requisition.cost_center.department
                else getattr(requisition.requester, "effective_organization", None)
            )
        )
        approver_org = getattr(approver, "effective_organization", None) or getattr(
            approver, "organization", None
        )
        if (
            target_org
            and approver_org
            and target_org.id != approver_org.id
            and not (approver.is_superuser and not approver.organization_id)
        ):
            raise ValidationError(
                f"Access Denied: You cannot approve requisitions belonging to another organization ({target_org.name})."
            )

        if not is_authorized:
            raise ValidationError(
                f"User '{approver.email}' is not authorized to approve step {step_info['step_number']}. "
                f"Required role: '{required_role.name}'."
            )

    # Determine next status based on multi-step chain (SMK-PR-050)
    is_final_step = True
    if chain and (current_step_index + 1 < len(chain)):
        is_final_step = False

    if is_final_step:
        requisition.status = PurchaseRequisition.STATUS_APPROVED
    else:
        requisition.status = PurchaseRequisition.STATUS_MANAGER_REVIEW

    requisition.save(update_fields=["status", "updated_at"])

    step_label = f"Step {chain[current_step_index]['step_number']}" if chain else "Step 1"
    record_approval_action_service(
        target_object_id=requisition.id,
        target_model_name="PurchaseRequisition",
        actor=approver,
        action=ApprovalAction.ACTION_APPROVE,
        previous_state=previous_status,
        new_state=requisition.status,
        policy_step=current_policy_step,
        comments=comments or f"{step_label} approved.",
    )

    if requisition.status == PurchaseRequisition.STATUS_APPROVED:
        notifications_to_create = []
        if requisition.requester:
            notifications_to_create.append(
                Notification(
                    recipient=requisition.requester,
                    notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                    title=f"Requisition Approved: {requisition.pr_number}",
                    message=f"Your requisition {requisition.pr_number} has been fully approved and is progressing to sourcing/PO execution.",
                    target_url=f"/requisitions/{requisition.id}/",
                )
            )
        try:
            proc_execs = User.objects.filter(role__code=Role.PROC_EXEC, is_active=True)
            if target_org:
                proc_execs = proc_execs.filter(
                    Q(organization=target_org)
                    | Q(department__organization=target_org)
                    | Q(cost_center__department__organization=target_org)
                ).distinct()
            for pe in proc_execs:
                notifications_to_create.append(
                    Notification(
                        recipient=pe,
                        notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                        title="Approved PR Ready for Sourcing",
                        message=f"Requisition {requisition.pr_number} has been approved by {approver.email} and is ready on your Sourcing Intake.",
                        target_url=f"/requisitions/{requisition.id}/",
                    )
                )
            if notifications_to_create:
                Notification.objects.bulk_create(notifications_to_create)
        except Exception:
            logger.exception(
                "Failed to dispatch approval notifications for PR %s",
                requisition.pr_number,
            )
    elif chain and not is_final_step:
        try:
            next_step = chain[current_step_index + 1]
            next_role = next_step["approver_role"]
            if next_step["effective_approver"]:
                target_users = [next_step["effective_approver"]]
            else:
                target_users_qs = User.objects.filter(role=next_role, is_active=True)
                if target_org:
                    target_users_qs = target_users_qs.filter(
                        Q(organization=target_org)
                        | Q(department__organization=target_org)
                        | Q(cost_center__department__organization=target_org)
                    ).distinct()
                target_users = list(target_users_qs)
                if next_role.code == Role.DEPT_APPROVER and requisition.department:
                    dept_users = [
                        u for u in target_users if u.department_id == requisition.department_id
                    ]
                    if dept_users:
                        target_users = dept_users

            Notification.objects.bulk_create(
                [
                    Notification(
                        recipient=u,
                        notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                        title=f"Approval Required: {requisition.pr_number} (Step {next_step['step_number']})",
                        message=f"Requisition {requisition.pr_number} requires your approval for Step {next_step['step_number']} ({next_role.name}).",
                        target_url=f"/requisitions/{requisition.id}/",
                    )
                    for u in target_users
                ]
            )
        except Exception:
            logger.exception(
                "Failed to dispatch next-step approval notification for PR %s",
                requisition.pr_number,
            )

    return requisition


@transaction.atomic
def reject_purchase_requisition_service(
    *, requisition: PurchaseRequisition, approver: User, comments: str
) -> PurchaseRequisition:
    allowed_statuses = [
        PurchaseRequisition.STATUS_SUBMITTED,
        PurchaseRequisition.STATUS_MANAGER_REVIEW,
        PurchaseRequisition.STATUS_BUDGET_REVIEW,
    ]
    requisition = PurchaseRequisition.objects.select_for_update(of=("self",)).get(id=requisition.id)
    if requisition.status not in allowed_statuses:
        raise ValidationError(f"Cannot reject requisition in status '{requisition.status}'.")

    if not comments or not comments.strip():
        raise ValidationError("Rejection justification comments are mandatory.")

    from apps.accounts.models import Role

    target_org = getattr(requisition.department, "organization", None) or (
        requisition.cost_center.department.organization
        if requisition.cost_center and requisition.cost_center.department
        else None
    )
    approver_org = getattr(approver, "effective_organization", None) or getattr(
        approver, "organization", None
    )
    if (
        target_org
        and approver_org
        and target_org.id != approver_org.id
        and not (approver.is_superuser and not getattr(approver, "organization_id", None))
    ):
        raise ValidationError(
            f"Access Denied: You cannot reject requisitions belonging to another organization ({target_org.name})."
        )

    if requisition.requester_id == approver.id and not approver.is_superuser:
        raise ValidationError(
            "Self-rejection is prohibited: Requesters cannot reject their own Purchase Requisitions via approver workflow."
        )

    role_code = getattr(approver, "role_code", None) or (
        approver.role.code if getattr(approver, "role", None) else None
    )
    if requisition.status in [
        PurchaseRequisition.STATUS_SUBMITTED,
        PurchaseRequisition.STATUS_MANAGER_REVIEW,
    ]:
        if not (
            approver.is_superuser
            or role_code in [Role.SUPER_ADMIN, Role.DEPT_APPROVER, Role.PROC_MGR]
        ):
            raise ValidationError(
                f"User '{approver.email}' with role '{role_code}' is not authorized to reject requisitions in Manager Review."
            )
    elif requisition.status == PurchaseRequisition.STATUS_BUDGET_REVIEW:
        if not (
            approver.is_superuser or role_code in [Role.SUPER_ADMIN, Role.FINANCE_AP, Role.PROC_MGR]
        ):
            raise ValidationError(
                f"User '{approver.email}' with role '{role_code}' is not authorized to reject requisitions in Budget Review."
            )
    else:
        if not (
            approver.is_superuser
            or role_code in [Role.SUPER_ADMIN, Role.DEPT_APPROVER, Role.PROC_MGR]
        ):
            raise ValidationError(
                f"User '{approver.email}' is not authorized to reject purchase requisitions."
            )

    previous_status = requisition.status
    requisition.status = PurchaseRequisition.STATUS_REJECTED
    requisition.save(update_fields=["status", "updated_at"])

    # Release any active budget reservations for this requisition
    release_budget_reservation_service(
        requisition=requisition, user=approver, reason=f"PR Rejected: {comments}"
    )

    record_approval_action_service(
        target_object_id=requisition.id,
        target_model_name="PurchaseRequisition",
        actor=approver,
        action=ApprovalAction.ACTION_REJECT,
        previous_state=previous_status,
        new_state=requisition.status,
        comments=comments,
    )

    if requisition.requester:
        try:
            Notification.objects.create(
                recipient=requisition.requester,
                notification_type=Notification.TYPE_APPROVAL_REQUIRED,
                title=f"Requisition Rejected: {requisition.pr_number}",
                message=f"Your requisition {requisition.pr_number} was rejected by {approver.email}. Reason: {comments}",
                target_url=f"/requisitions/{requisition.id}/",
            )
        except Exception:
            logger.exception(
                "Failed to dispatch rejection notification for PR %s",
                requisition.pr_number,
            )

    return requisition
