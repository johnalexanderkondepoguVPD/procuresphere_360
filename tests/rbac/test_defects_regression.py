import pytest
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied

from apps.accounts.models import Role
from apps.orders.models import PurchaseOrder
from apps.orders.services import (
    reject_purchase_order_service,
    request_changes_purchase_order_service,
)
from tests.rbac.conftest import ALL_ROLE_CODES, make_client, make_po

pytestmark = [pytest.mark.django_db, pytest.mark.regression]


# ---------------------------------------------------------------------------
# DEF-RBAC-D01: PO reject & request-changes restricted to PROC_MGR & SUPER_ADMIN
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_code", ALL_ROLE_CODES)
@pytest.mark.parametrize("action", ["reject", "request-changes"])
def test_d01_po_reject_and_request_changes_api_rbac(rbac_world, role_code, action):
    po = make_po(rbac_world, target_status=PurchaseOrder.STATUS_APPROVAL)
    client = make_client(rbac_world["users"][role_code])
    payload = {"reason": "Need revision"} if action == "reject" else {"note": "Clarify specs"}
    resp = client.post(f"/api/v1/orders/{po.id}/{action}/", payload, format="json")

    if role_code in (Role.SUPER_ADMIN, Role.PROC_MGR):
        assert (
            resp.status_code == 200
        ), f"{role_code} failed {action}: {resp.status_code} {resp.data}"
        po.refresh_from_db()
        assert po.status == PurchaseOrder.STATUS_DRAFT
    else:
        assert (
            resp.status_code == 403
        ), f"{role_code} unexpectedly allowed {action} on PO: {resp.status_code} {resp.data}"
        po.refresh_from_db()
        assert po.status == PurchaseOrder.STATUS_APPROVAL


@pytest.mark.parametrize("role_code", [Role.PROC_EXEC, Role.REQUESTER, Role.FINANCE_AP])
def test_d01_po_reject_and_request_changes_service_rbac(rbac_world, role_code):
    actor = rbac_world["users"][role_code]
    po = make_po(rbac_world, target_status=PurchaseOrder.STATUS_APPROVAL)
    with pytest.raises(DjangoPermissionDenied):
        reject_purchase_order_service(po=po, approver=actor, reason="Unauthorized reject")
    with pytest.raises(DjangoPermissionDenied):
        request_changes_purchase_order_service(po=po, reviewer=actor, note="Unauthorized note")


# ---------------------------------------------------------------------------
# DEF-RBAC-D02: Reports endpoints inherit source module role permissions
# ---------------------------------------------------------------------------
REPORT_ROLE_MATRIX = [
    (
        "/api/v1/reports/contract-expiry/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/contract-obligation/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/invoice-exceptions/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.STORES_RECEIVER,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/pr-aging/",
        {
            Role.SUPER_ADMIN,
            Role.REQUESTER,
            Role.DEPT_APPROVER,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/sourcing-cycle/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/receipt-delivery-summary/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.STORES_RECEIVER,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/receipt-rejection/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.STORES_RECEIVER,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/po-status/",
        {
            Role.SUPER_ADMIN,
            Role.REQUESTER,
            Role.DEPT_APPROVER,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.STORES_RECEIVER,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/spend/",
        {
            Role.SUPER_ADMIN,
            Role.DEPT_APPROVER,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/spend-analytics/",
        {
            Role.SUPER_ADMIN,
            Role.DEPT_APPROVER,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/dashboard-summary/",
        {
            Role.SUPER_ADMIN,
            Role.DEPT_APPROVER,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/supplier-performance/",
        {
            Role.SUPER_ADMIN,
            Role.PROC_EXEC,
            Role.PROC_MGR,
            Role.FINANCE_AP,
            Role.LEGAL_MGR,
            Role.AUDITOR,
        },
    ),
    (
        "/api/v1/reports/audit-logs/",
        {Role.SUPER_ADMIN, Role.AUDITOR},
    ),
]


@pytest.mark.parametrize("endpoint,allowed_roles", REPORT_ROLE_MATRIX)
@pytest.mark.parametrize("role_code", ALL_ROLE_CODES)
def test_d02_all_report_endpoints_rbac(rbac_world, endpoint, allowed_roles, role_code):
    client = make_client(rbac_world["users"][role_code])
    resp = client.get(endpoint)
    if role_code in allowed_roles:
        assert resp.status_code == 200, f"{role_code} denied on {endpoint}: {resp.status_code}"
    else:
        assert resp.status_code == 403, f"{role_code} allowed on {endpoint}: {resp.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D03: Contracts write/renew/terminate/delete RBAC vs docs/rbac_matrix.md
# ---------------------------------------------------------------------------
def _make_contract(world, status_target="DRAFT"):
    import uuid
    from datetime import timedelta

    from django.utils import timezone

    from apps.contracts.models import Contract
    from apps.contracts.services import (
        add_contract_milestone_service,
        add_contract_obligation_service,
        approve_business_service,
        approve_legal_review_service,
        create_contract_service,
        submit_for_legal_review_service,
    )

    today = timezone.now().date()
    c = create_contract_service(
        title=f"RBAC Contract Fixture {uuid.uuid4().hex[:8]}",
        vendor=world["vendor_a"],
        contract_value="100000.00",
        start_date=today - timedelta(days=5),
        end_date=today + timedelta(days=360),
        contract_owner=world["users"][Role.LEGAL_MGR],
    )
    if status_target == Contract.STATUS_ACTIVE:
        submit_for_legal_review_service(contract=c, user=world["users"][Role.LEGAL_MGR])
        approve_legal_review_service(contract=c, user=world["users"][Role.LEGAL_MGR])
        approve_business_service(contract=c, user=world["users"][Role.PROC_MGR])
        m = add_contract_milestone_service(
            contract=c,
            title="M1",
            due_date=today + timedelta(days=30),
            amount="10000.00",
            user=world["users"][Role.LEGAL_MGR],
        )
        o = add_contract_obligation_service(
            contract=c,
            title="O1",
            responsible_party="VENDOR",
            due_date=today + timedelta(days=30),
            user=world["users"][Role.LEGAL_MGR],
        )
        c.refresh_from_db()
        return c, m, o
    return c, None, None


@pytest.mark.parametrize("role_code", [Role.SUPER_ADMIN, Role.LEGAL_MGR, Role.PROC_MGR])
def test_d03_contracts_crud_and_delete_rbac(rbac_world, role_code):
    from datetime import timedelta

    from django.utils import timezone

    from apps.contracts.models import Contract

    today = timezone.now().date()
    client = make_client(rbac_world["users"][role_code])

    # Create
    resp_create = client.post(
        "/api/v1/contracts/",
        {
            "title": f"New Contract {role_code}",
            "vendor": str(rbac_world["vendor_a"].id),
            "contract_value": "50000.00",
            "start_date": str(today),
            "end_date": str(today + timedelta(days=180)),
        },
        format="json",
    )
    if role_code in (Role.SUPER_ADMIN, Role.LEGAL_MGR):
        assert resp_create.status_code == 201, resp_create.data
    else:
        assert (
            resp_create.status_code == 403
        ), f"PROC_MGR allowed POST /contracts/: {resp_create.status_code}"

    # Update (PATCH & PUT) on DRAFT contract
    draft, _, _ = _make_contract(rbac_world, Contract.STATUS_DRAFT)
    resp_patch = client.patch(
        f"/api/v1/contracts/{draft.id}/",
        {"title": f"Updated {role_code}"},
        format="json",
    )
    resp_put = client.put(
        f"/api/v1/contracts/{draft.id}/",
        {
            "title": f"Put Updated {role_code}",
            "vendor": str(rbac_world["vendor_a"].id),
            "contract_value": "60000.00",
            "start_date": str(draft.start_date),
            "end_date": str(draft.end_date),
        },
        format="json",
    )
    if role_code in (Role.SUPER_ADMIN, Role.LEGAL_MGR):
        assert resp_patch.status_code == 200, resp_patch.data
        assert resp_put.status_code == 200, resp_put.data
    else:
        assert resp_patch.status_code == 403
        assert resp_put.status_code == 403

    # Delete on DRAFT contract: SUPER_ADMIN and LEGAL_MGR allowed on DRAFT only (TC-CON-024-P);
    # non-DRAFT contracts remain forbidden (403) for LEGAL_MGR, and PROC_MGR gets 403 for all deletes.
    draft_del, _, _ = _make_contract(rbac_world, Contract.STATUS_DRAFT)
    resp_del = client.delete(f"/api/v1/contracts/{draft_del.id}/")
    if role_code in (Role.SUPER_ADMIN, Role.LEGAL_MGR):
        assert (
            resp_del.status_code == 204
        ), f"{role_code} failed DRAFT DELETE /contracts/: {resp_del.status_code} {resp_del.data}"
    else:
        assert (
            resp_del.status_code == 403
        ), f"{role_code} allowed DELETE /contracts/: {resp_del.status_code}"

    active_del, _, _ = _make_contract(rbac_world, Contract.STATUS_ACTIVE)
    resp_active_del = client.delete(f"/api/v1/contracts/{active_del.id}/")
    if role_code == Role.SUPER_ADMIN:
        assert resp_active_del.status_code == 400
    else:
        assert (
            resp_active_del.status_code == 403
        ), f"{role_code} unexpectedly allowed non-DRAFT DELETE /contracts/: {resp_active_del.status_code}"


@pytest.mark.parametrize("role_code", [Role.SUPER_ADMIN, Role.LEGAL_MGR, Role.PROC_MGR])
def test_d03_contracts_actions_and_ui_renew_rbac(rbac_world, role_code):
    from datetime import timedelta

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.test import Client
    from django.utils import timezone

    from apps.contracts.models import Contract

    today = timezone.now().date()
    client = make_client(rbac_world["users"][role_code])

    draft, _, _ = _make_contract(rbac_world, Contract.STATUS_DRAFT)
    r_sub = client.post(f"/api/v1/contracts/{draft.id}/submit-legal/", {}, format="json")
    if role_code in (Role.SUPER_ADMIN, Role.LEGAL_MGR):
        assert r_sub.status_code == 200
    else:
        assert r_sub.status_code == 403

    active, m, o = _make_contract(rbac_world, Contract.STATUS_ACTIVE)
    r_amend = client.post(
        f"/api/v1/contracts/{active.id}/amend/",
        {
            "amendment_summary": "Extend scope",
            "contract_value": "120000.00",
            "start_date": str(active.start_date),
            "end_date": str(today + timedelta(days=400)),
        },
        format="json",
    )
    r_renew = client.post(
        f"/api/v1/contracts/{active.id}/renew/",
        {"new_end_date": str(today + timedelta(days=500)), "notes": "Annual"},
        format="json",
    )
    r_ms = client.post(
        f"/api/v1/contracts/{active.id}/add-milestone/",
        {"title": "M2", "due_date": str(today + timedelta(days=60)), "amount": "5000.00"},
        format="json",
    )
    r_ob = client.post(
        f"/api/v1/contracts/{active.id}/add-obligation/",
        {"title": "O2", "responsible_party": "VENDOR", "due_date": str(today + timedelta(days=60))},
        format="json",
    )
    r_cm = client.post(
        f"/api/v1/contracts/{active.id}/complete-milestone/{m.id}/", {}, format="json"
    )
    r_fo = client.post(
        f"/api/v1/contracts/{active.id}/fulfill-obligation/{o.id}/", {}, format="json"
    )
    r_doc = client.post(
        f"/api/v1/contracts/{active.id}/upload-document/",
        {
            "title": "Signed Addendum",
            "file": SimpleUploadedFile(
                "addendum.pdf", b"%PDF-1.4\n%test", content_type="application/pdf"
            ),
        },
        format="multipart",
    )
    r_term = client.post(
        f"/api/v1/contracts/{active.id}/terminate/",
        {"reason": "End of program"},
        format="json",
    )

    if role_code in (Role.SUPER_ADMIN, Role.LEGAL_MGR):
        assert r_amend.status_code == 201
        assert r_renew.status_code == 200
        assert r_ms.status_code == 201
        assert r_ob.status_code == 201
        assert r_cm.status_code == 200
        assert r_fo.status_code == 200
        assert r_doc.status_code == 201
        assert r_term.status_code == 200
    else:
        for name, resp in [
            ("amend", r_amend),
            ("renew", r_renew),
            ("add-milestone", r_ms),
            ("add-obligation", r_ob),
            ("complete-milestone", r_cm),
            ("fulfill-obligation", r_fo),
            ("upload-document", r_doc),
            ("terminate", r_term),
        ]:
            assert resp.status_code == 403, f"PROC_MGR allowed {name}: {resp.status_code}"

    # UI POST /contracts/{active}/renew/ (TC-RBAC-UI-611-N)
    active2, _, _ = _make_contract(rbac_world, Contract.STATUS_ACTIVE)
    orig_end = active2.end_date
    ui_client = Client()
    ui_client.force_login(rbac_world["users"][role_code])
    ui_resp = ui_client.post(
        f"/contracts/{active2.id}/renew/",
        {"new_end_date": str(today + timedelta(days=730)), "notes": "UI renew"},
    )
    active2.refresh_from_db()
    if role_code in (Role.SUPER_ADMIN, Role.LEGAL_MGR):
        assert ui_resp.status_code == 302
        assert active2.end_date == today + timedelta(days=730)
    else:
        assert ui_resp.status_code in (302, 403)
        assert active2.end_date == orig_end, "PROC_MGR mutated contract via UI renew!"


# ---------------------------------------------------------------------------
# DEF-RBAC-D04: PROC_EXEC & PROC_MGR denied POST /invoices/ and /exceptions/
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_code", ALL_ROLE_CODES)
def test_d04_invoice_and_match_exception_create_rbac(rbac_world, role_code):
    from datetime import timedelta

    from django.utils import timezone

    from apps.invoices.models import SupplierInvoice

    today = timezone.now().date()
    po_exc = make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    po_inv = make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    inv = SupplierInvoice.objects.create(
        invoice_number=f"INV-D04-{role_code}",
        vendor=rbac_world["vendor_a"],
        po=po_exc,
        invoice_date=today,
        due_date=today + timedelta(days=30),
        subtotal="5000.00",
        tax_amount="500.00",
        total_amount="5500.00",
    )
    client = make_client(rbac_world["users"][role_code])

    # 1. POST /api/v1/invoices/
    resp_inv = client.post(
        "/api/v1/invoices/",
        {
            "invoice_number": f"INV-NEW-{role_code}",
            "vendor": str(rbac_world["vendor_a"].id),
            "po": str(po_inv.id),
            "invoice_date": str(today),
            "due_date": str(today + timedelta(days=30)),
            "subtotal": "5000.00",
            "tax_amount": "500.00",
            "total_amount": "5500.00",
        },
        format="json",
    )
    if role_code in (Role.SUPER_ADMIN, Role.FINANCE_AP, Role.VENDOR_USER):
        assert resp_inv.status_code == 201, f"{role_code} failed POST /invoices/: {resp_inv.data}"
    else:
        assert (
            resp_inv.status_code == 403
        ), f"{role_code} unexpectedly allowed POST /invoices/: {resp_inv.status_code}"

    # 2. POST /api/v1/invoices/exceptions/ (only FINANCE_AP & SUPER_ADMIN)
    resp_exc = client.post(
        "/api/v1/invoices/exceptions/",
        {
            "invoice": str(inv.id),
            "exception_type": "PRICE_VARIANCE",
            "description": "Price variance test",
            "variance_amount": "100.00",
        },
        format="json",
    )
    if role_code in (Role.SUPER_ADMIN, Role.FINANCE_AP):
        assert resp_exc.status_code == 201, f"{role_code} failed POST /exceptions/: {resp_exc.data}"
    else:
        assert (
            resp_exc.status_code == 403
        ), f"{role_code} unexpectedly allowed POST /exceptions/: {resp_exc.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D05: Approval policies & steps restricted to SUPER_ADMIN only
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "role_code", [Role.SUPER_ADMIN, Role.PROC_MGR, Role.FINANCE_AP, Role.REQUESTER]
)
def test_d05_approval_policy_and_steps_write_rbac(rbac_world, role_code, db_roles):
    from apps.approvals.models import ApprovalPolicy, ApprovalStep

    policy = ApprovalPolicy.objects.create(
        name=f"Policy-{role_code}",
        module=ApprovalPolicy.MODULE_PO,
        organization=rbac_world["org"],
        min_amount="0.00",
        max_amount="50000.00",
    )
    step = ApprovalStep.objects.create(
        policy=policy,
        step_number=1,
        approver_role=db_roles[Role.PROC_MGR],
    )
    client = make_client(rbac_world["users"][role_code])

    r_post_pol = client.post(
        "/api/v1/approvals/policies/",
        {
            "name": f"NewPolicy-{role_code}",
            "module": ApprovalPolicy.MODULE_PR,
            "organization": str(rbac_world["org"].id),
            "min_amount": "0.00",
            "max_amount": "10000.00",
        },
        format="json",
    )
    r_patch_pol = client.patch(
        f"/api/v1/approvals/policies/{policy.id}/", {"name": f"Edited-{role_code}"}, format="json"
    )
    r_del_pol = client.delete(f"/api/v1/approvals/policies/{policy.id}/")
    r_post_step = client.post(
        "/api/v1/approvals/steps/",
        {
            "policy": str(policy.id),
            "step_number": 2,
            "approver_role": str(db_roles[Role.FINANCE_AP].id),
        },
        format="json",
    )
    r_patch_step = client.patch(
        f"/api/v1/approvals/steps/{step.id}/", {"is_mandatory": False}, format="json"
    )

    if role_code == Role.SUPER_ADMIN:
        assert r_post_pol.status_code == 201
        assert r_patch_pol.status_code == 200
        assert r_del_pol.status_code == 204
        assert r_post_step.status_code == 201
        assert r_patch_step.status_code == 200
    else:
        for label, resp in [
            ("POST policy", r_post_pol),
            ("PATCH policy", r_patch_pol),
            ("DELETE policy", r_del_pol),
            ("POST step", r_post_step),
            ("PATCH step", r_patch_step),
        ]:
            assert resp.status_code == 403, f"{role_code} allowed {label}: {resp.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D06: GET /api/v1/vendors/{id}/dossier/ returns 200 (no FieldError 500)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_code", ALL_ROLE_CODES)
def test_d06_vendor_dossier_rbac_and_shape(rbac_world, role_code):
    make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    client = make_client(rbac_world["users"][role_code])
    resp = client.get(f"/api/v1/vendors/{rbac_world['vendor_a'].id}/dossier/")
    allowed = {
        Role.SUPER_ADMIN,
        Role.PROC_EXEC,
        Role.PROC_MGR,
        Role.FINANCE_AP,
        Role.LEGAL_MGR,
        Role.AUDITOR,
        Role.VENDOR_USER,
    }
    if role_code in allowed:
        assert (
            resp.status_code == 200
        ), f"{role_code} failed dossier: {resp.status_code} {resp.data}"
        assert "recent_purchase_orders" in resp.data
        assert len(resp.data["recent_purchase_orders"]) >= 1
        assert resp.data["recent_purchase_orders"][0]["cost_center_code"] == "RBAC-CC1"
        assert "exposure" in resp.data
        assert "allowed_transitions" in resp.data
    else:
        assert resp.status_code == 403, f"{role_code} allowed dossier: {resp.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D07: VENDOR_USER safe read access on own contracts only
# ---------------------------------------------------------------------------
def test_d07_vendor_user_contracts_read_own_and_block_foreign(rbac_world):
    from datetime import timedelta

    from django.utils import timezone

    from apps.contracts.models import Contract
    from apps.contracts.services import create_contract_service

    today = timezone.now().date()
    own_contract, _, _ = _make_contract(rbac_world, Contract.STATUS_ACTIVE)
    foreign_contract = create_contract_service(
        title="Beta Foreign Contract D07",
        vendor=rbac_world["vendor_b"],
        contract_value="75000.00",
        start_date=today,
        end_date=today + timedelta(days=180),
        contract_owner=rbac_world["users"][Role.LEGAL_MGR],
    )

    vendor_client = make_client(rbac_world["users"][Role.VENDOR_USER])
    r_list = vendor_client.get("/api/v1/contracts/")
    assert r_list.status_code == 200, r_list.data
    returned_ids = {item["id"] for item in r_list.data.get("results", r_list.data)}
    assert str(own_contract.id) in returned_ids
    assert str(foreign_contract.id) not in returned_ids

    for sub in ["", "documents/", "milestones/", "obligations/", "versions/"]:
        r_own = vendor_client.get(f"/api/v1/contracts/{own_contract.id}/{sub}")
        assert r_own.status_code == 200, f"own /{sub} returned {r_own.status_code}"

    r_foreign = vendor_client.get(f"/api/v1/contracts/{foreign_contract.id}/")
    assert r_foreign.status_code in (403, 404)


# ---------------------------------------------------------------------------
# DEF-RBAC-D09: PATCH /api/v1/orders/{po_draft}/ allowed when source PR is PO_ISSUED
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_code", [Role.SUPER_ADMIN, Role.PROC_EXEC, Role.PROC_MGR])
def test_d09_draft_po_patch_when_pr_is_po_issued(rbac_world, role_code):
    from datetime import timedelta

    from django.utils import timezone

    from apps.orders.services import generate_purchase_order_service
    from apps.requisitions.models import PurchaseRequisition

    today = timezone.now().date()
    pr_approved = PurchaseRequisition.objects.create(
        pr_number=f"PR-D09-{role_code}",
        title="Server Upgrade PR",
        justification="Capacity",
        requester=rbac_world["users"][Role.REQUESTER],
        department=rbac_world["dept"],
        cost_center=rbac_world["cc"],
        status=PurchaseRequisition.STATUS_APPROVED,
        total_amount="5000.00",
        requested_delivery_date=today + timedelta(days=14),
    )
    po = generate_purchase_order_service(
        vendor=rbac_world["vendor_a"],
        cost_center=rbac_world["cc"],
        requisition=pr_approved,
        line_items=[{"item_description": "Switch", "quantity": "5.00", "unit_price": "1000.00"}],
        created_by_user=rbac_world["users"][Role.PROC_EXEC],
    )
    pr_approved.status = PurchaseRequisition.STATUS_PO_ISSUED
    pr_approved.save(update_fields=["status"])

    client = make_client(rbac_world["users"][role_code])
    patch_resp = client.patch(
        f"/api/v1/orders/{po.id}/",
        {"terms_and_conditions": f"Updated terms by {role_code}"},
        format="json",
    )
    assert patch_resp.status_code == 200, f"{role_code} PATCH draft PO failed: {patch_resp.data}"

    # Negative: creating a NEW PO from a non-approved (e.g. DRAFT) PR is still rejected
    pr_draft = PurchaseRequisition.objects.create(
        pr_number=f"PR-DRAFT-D09-{role_code}",
        title="Unapproved PR",
        justification="Test",
        requester=rbac_world["users"][Role.REQUESTER],
        department=rbac_world["dept"],
        cost_center=rbac_world["cc"],
        status=PurchaseRequisition.STATUS_DRAFT,
        total_amount="1000.00",
        requested_delivery_date=today + timedelta(days=14),
    )
    bad_create = client.post(
        "/api/v1/orders/",
        {
            "vendor": str(rbac_world["vendor_a"].id),
            "cost_center": str(rbac_world["cc"].id),
            "requisition": str(pr_draft.id),
            "lines": [{"item_description": "Bad", "quantity": "1", "unit_price": "100.00"}],
        },
        format="json",
    )
    assert bad_create.status_code == 400


# ---------------------------------------------------------------------------
# DEF-RBAC-D08: VENDOR_USER retrieve own GoodsReceipt (403 on other vendor's GRN)
# ---------------------------------------------------------------------------
def test_d08_vendor_user_retrieve_own_grn_and_deny_foreign(rbac_world):
    from django.utils import timezone

    from apps.orders.services import (
        approve_purchase_order_service,
        generate_purchase_order_service,
        issue_purchase_order_service,
        submit_purchase_order_for_approval_service,
    )
    from apps.receipts.models import GoodsReceipt

    own_po = make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    foreign_po = generate_purchase_order_service(
        vendor=rbac_world["vendor_b"],
        cost_center=rbac_world["cc"],
        line_items=[
            {"item_description": "Foreign Item", "quantity": "1.00", "unit_price": "100.00"}
        ],
        created_by_user=rbac_world["users"][Role.PROC_EXEC],
    )
    foreign_po = submit_purchase_order_for_approval_service(
        po=foreign_po, actor=rbac_world["users"][Role.PROC_EXEC]
    )
    foreign_po = approve_purchase_order_service(
        po=foreign_po, approver=rbac_world["users"][Role.PROC_MGR], comments="OK"
    )
    foreign_po = issue_purchase_order_service(
        po=foreign_po, actor=rbac_world["users"][Role.PROC_EXEC]
    )

    own_grn = GoodsReceipt.objects.create(
        grn_number="GRN-D08-OWN",
        po=own_po,
        received_by=rbac_world["users"][Role.STORES_RECEIVER],
        received_date=timezone.now(),
    )
    foreign_grn = GoodsReceipt.objects.create(
        grn_number="GRN-D08-FRN",
        po=foreign_po,
        received_by=rbac_world["users"][Role.STORES_RECEIVER],
        received_date=timezone.now(),
    )

    vendor_client = make_client(rbac_world["users"][Role.VENDOR_USER])
    r_own = vendor_client.get(f"/api/v1/receipts/{own_grn.id}/")
    assert r_own.status_code == 200, f"VENDOR_USER failed retrieve own GRN: {r_own.status_code}"

    r_foreign = vendor_client.get(f"/api/v1/receipts/{foreign_grn.id}/")
    assert r_foreign.status_code in (403, 404)


# ---------------------------------------------------------------------------
# DEF-RBAC-D10: PROC_MGR can publish sourcing event (EVENT_PUBLISH_ROLES)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "role_code", [Role.SUPER_ADMIN, Role.PROC_EXEC, Role.PROC_MGR, Role.FINANCE_AP]
)
def test_d10_sourcing_event_publish_rbac(rbac_world, role_code):
    from datetime import timedelta

    from django.utils import timezone

    from apps.sourcing.models import BidInvite, SourcingEvent
    from apps.vendors.models import Vendor
    from apps.vendors.services import register_vendor_service

    now = timezone.now()
    v3 = register_vendor_service(
        legal_name="Delta Third Ltd",
        tax_identification_number="TAX-10990001",
        category=rbac_world["category"],
        email=f"delta_{role_code.lower()}@example.com",
        address="3 Delta Rd",
        organization=rbac_world["org"],
    )
    Vendor.objects.filter(pk=v3.pk).update(
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
        event_eligibility_status=Vendor.ELIGIBILITY_ELIGIBLE,
    )
    v3.refresh_from_db()

    ev = SourcingEvent.objects.create(
        event_number=f"RFQ-D10-{role_code}",
        title="D10 Publish Test",
        bid_start_date=now + timedelta(hours=1),
        bid_end_date=now + timedelta(days=7),
        description="Publish RBAC check",
    )
    for v in (rbac_world["vendor_a"], rbac_world["vendor_b"], v3):
        BidInvite.objects.create(event=ev, vendor=v)

    client = make_client(rbac_world["users"][role_code])
    resp = client.post(f"/api/v1/sourcing/events/{ev.id}/publish/")
    if role_code in (Role.SUPER_ADMIN, Role.PROC_EXEC, Role.PROC_MGR):
        assert (
            resp.status_code == 200
        ), f"{role_code} failed publish: {resp.status_code} {resp.data}"
    else:
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# DEF-RBAC-D11: AUDITOR can list & retrieve all users (read-only)
# ---------------------------------------------------------------------------
def test_d11_auditor_can_read_other_users_on_both_routes(rbac_world):
    auditor = rbac_world["users"][Role.AUDITOR]
    target = rbac_world["users"][Role.REQUESTER]
    client = make_client(auditor)

    for prefix in ["/api/v1/auth/users", "/api/v1/accounts/users"]:
        r_detail = client.get(f"{prefix}/{target.id}/")
        assert (
            r_detail.status_code == 200
        ), f"AUDITOR {prefix}/{target.id}/ -> {r_detail.status_code}"
        r_list = client.get(f"{prefix}/")
        assert r_list.status_code == 200
        ids = {u["id"] for u in r_list.data.get("results", r_list.data)}
        assert str(target.id) in ids
        # Still read-only
        r_del = client.delete(f"{prefix}/{target.id}/")
        assert r_del.status_code == 403


# ---------------------------------------------------------------------------
# DEF-RBAC-D12: RoleViewSet (/auth/roles/, /accounts/roles/) restricted to SA & AUD
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_code", ALL_ROLE_CODES)
@pytest.mark.parametrize("prefix", ["/api/v1/auth/roles", "/api/v1/accounts/roles"])
def test_d12_role_catalog_restricted_to_sa_and_auditor(rbac_world, db_roles, role_code, prefix):
    client = make_client(rbac_world["users"][role_code])
    role_id = db_roles[Role.REQUESTER].id
    r_list = client.get(f"{prefix}/")
    r_detail = client.get(f"{prefix}/{role_id}/")
    if role_code in (Role.SUPER_ADMIN, Role.AUDITOR):
        assert r_list.status_code == 200
        assert r_detail.status_code == 200
    else:
        assert r_list.status_code == 403, f"{role_code} allowed GET {prefix}/: {r_list.status_code}"
        assert (
            r_detail.status_code == 403
        ), f"{role_code} allowed GET {prefix}/{role_id}/: {r_detail.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D13: CanManageScorecards enforces SCORECARD_READ_ROLES (denies LEGAL_MGR)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("role_code", ALL_ROLE_CODES)
def test_d13_scorecards_read_rbac(rbac_world, role_code):
    from apps.scorecards.models import VendorScorecard

    sc = VendorScorecard.objects.create(
        vendor=rbac_world["vendor_a"],
        evaluation_period="Q1-2026",
        delivery_score="90.00",
        quality_score="95.00",
        evaluated_by=rbac_world["users"][Role.PROC_EXEC],
    )
    client = make_client(rbac_world["users"][role_code])
    allowed = {
        Role.SUPER_ADMIN,
        Role.PROC_EXEC,
        Role.PROC_MGR,
        Role.FINANCE_AP,
        Role.STORES_RECEIVER,
        Role.AUDITOR,
        Role.VENDOR_USER,
    }
    for ep in [
        "/api/v1/scorecards/",
        f"/api/v1/scorecards/{sc.id}/",
        "/api/v1/scorecards/summary/",
    ]:
        resp = client.get(ep)
        if role_code in allowed:
            assert resp.status_code == 200, f"{role_code} denied on {ep}: {resp.status_code}"
        else:
            assert resp.status_code == 403, f"{role_code} allowed on {ep}: {resp.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D17: ApprovalStepViewSet.destroy never fake-204s; 404 on unknown id
# ---------------------------------------------------------------------------
def test_d17_approval_step_destroy_not_fake_204(rbac_world, db_roles):
    import uuid

    from apps.approvals.models import ApprovalPolicy, ApprovalStep

    policy = ApprovalPolicy.objects.create(
        name="D17 Policy",
        module=ApprovalPolicy.MODULE_PR,
        organization=rbac_world["org"],
    )
    step = ApprovalStep.objects.create(
        policy=policy,
        step_number=1,
        approver_role=db_roles[Role.PROC_MGR],
        is_mandatory=True,
    )

    pmg_client = make_client(rbac_world["users"][Role.PROC_MGR])
    r_pmg = pmg_client.delete(f"/api/v1/approvals/steps/{step.id}/")
    assert r_pmg.status_code == 403

    sa_client = make_client(rbac_world["users"][Role.SUPER_ADMIN])
    r_unknown = sa_client.delete(f"/api/v1/approvals/steps/{uuid.uuid4()}/")
    assert r_unknown.status_code == 404

    r_sa = sa_client.delete(f"/api/v1/approvals/steps/{step.id}/")
    assert r_sa.status_code in (204, 405)
    if r_sa.status_code == 204:
        step.refresh_from_db()
        assert step.is_mandatory is False


# ---------------------------------------------------------------------------
# DEF-RBAC-D18: ExportJobViewSet.get_queryset treats role SUPER_ADMIN like is_superuser
# ---------------------------------------------------------------------------
def test_d18_export_job_visible_to_non_superuser_super_admin(rbac_world):
    from apps.reports.models import ExportJob

    job = ExportJob.objects.create(
        report_type="audit_log",
        export_format=ExportJob.FORMAT_CSV,
        status=ExportJob.STATUS_COMPLETED,
        requested_by=rbac_world["users"][Role.AUDITOR],
    )
    sa_user = rbac_world["users"][Role.SUPER_ADMIN]
    assert sa_user.is_superuser is False

    sa_client = make_client(sa_user)
    r_detail = sa_client.get(f"/api/v1/reports/exports/{job.id}/")
    assert r_detail.status_code == 200, f"Role SUPER_ADMIN got {r_detail.status_code} on export job"

    # Non-SA/non-owner role still denied/scoped
    req_client = make_client(rbac_world["users"][Role.REQUESTER])
    assert req_client.get(f"/api/v1/reports/exports/{job.id}/").status_code == 403


# ---------------------------------------------------------------------------
# DEF-RBAC-D14: Explicit destroy rules (PO, GRN, Vendor, SourcingEvent -> SA only)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "role_code", [Role.SUPER_ADMIN, Role.PROC_EXEC, Role.PROC_MGR, Role.STORES_RECEIVER]
)
def test_d14_destroy_restricted_to_super_admin_on_po_grn_vendor_sourcing(rbac_world, role_code):
    from datetime import timedelta

    from django.utils import timezone

    from apps.receipts.models import GoodsReceipt
    from apps.sourcing.models import SourcingEvent
    from apps.vendors.models import Vendor
    from apps.vendors.services import register_vendor_service

    client = make_client(rbac_world["users"][role_code])

    # 1. PO draft delete: only SUPER_ADMIN
    po = make_po(rbac_world, target_status=PurchaseOrder.STATUS_DRAFT)
    r_po = client.delete(f"/api/v1/orders/{po.id}/")
    if role_code == Role.SUPER_ADMIN:
        assert r_po.status_code == 204
    else:
        assert r_po.status_code == 403, f"{role_code} allowed DELETE PO: {r_po.status_code}"

    # 2. GRN delete: only SUPER_ADMIN (STORES_RECEIVER has CRUA, no D)
    po_issued = make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    grn = GoodsReceipt.objects.create(
        grn_number=f"GRN-D14-{role_code}",
        po=po_issued,
        received_by=rbac_world["users"][Role.STORES_RECEIVER],
        received_date=timezone.now(),
    )
    r_grn = client.delete(f"/api/v1/receipts/{grn.id}/")
    if role_code == Role.SUPER_ADMIN:
        assert r_grn.status_code == 204
    else:
        assert r_grn.status_code == 403, f"{role_code} allowed DELETE GRN: {r_grn.status_code}"

    # 3. Draft vendor delete via REST API: only SUPER_ADMIN
    vd = register_vendor_service(
        legal_name=f"Deletable Vendor {chr(65 + ALL_ROLE_CODES.index(role_code))}",
        tax_identification_number=f"TAX-991100{ALL_ROLE_CODES.index(role_code):02d}",
        category=rbac_world["category"],
        email=f"del_{role_code.lower()}@example.com",
        address="9 Delete St",
        organization=rbac_world["org"],
    )
    Vendor.objects.filter(pk=vd.pk).update(status=Vendor.STATUS_DRAFT)
    r_ven = client.delete(f"/api/v1/vendors/{vd.id}/")
    if role_code == Role.SUPER_ADMIN:
        assert r_ven.status_code == 204
    else:
        assert r_ven.status_code == 403, f"{role_code} allowed DELETE vendor: {r_ven.status_code}"

    # 4. Sourcing event delete: only SUPER_ADMIN
    now = timezone.now()
    ev = SourcingEvent.objects.create(
        event_number=f"RFQ-D14-{role_code}",
        title="Deletable Event",
        bid_start_date=now + timedelta(hours=1),
        bid_end_date=now + timedelta(days=3),
        description="Sweep test",
    )
    r_ev = client.delete(f"/api/v1/sourcing/events/{ev.id}/")
    if role_code == Role.SUPER_ADMIN:
        assert r_ev.status_code in (204, 405)
    else:
        assert r_ev.status_code == 403, f"{role_code} allowed DELETE sourcing: {r_ev.status_code}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D15: PO amendment approval/rejection authorization raises 403 (not 400)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("action", ["approve-amendment", "reject-amendment"])
def test_d15_po_amendment_permission_returns_403_not_400(rbac_world, action):
    from apps.orders.services import (
        acknowledge_purchase_order_service,
        request_po_amendment_service,
    )

    po = make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    po = acknowledge_purchase_order_service(
        po=po, vendor_user=rbac_world["users"][Role.VENDOR_USER]
    )
    line = po.lines.first()
    request_po_amendment_service(
        po=po,
        reason="Price adjustment",
        updated_line_items=[
            {
                "id": str(line.id),
                "item_description": line.item_description,
                "quantity": "6.00",
                "unit_price": "1000.00",
                "unit_of_measure": line.unit_of_measure,
            }
        ],
        requested_by_user=rbac_world["users"][Role.PROC_EXEC],
    )

    payload = {"comments": "OK"} if action == "approve-amendment" else {"reason": "Too high"}
    exec_client = make_client(rbac_world["users"][Role.PROC_EXEC])
    r_exec = exec_client.post(f"/api/v1/orders/{po.id}/{action}/", payload, format="json")
    assert (
        r_exec.status_code == 403
    ), f"PROC_EXEC {action} returned {r_exec.status_code}: {r_exec.data}"

    mgr_client = make_client(rbac_world["users"][Role.PROC_MGR])
    r_mgr = mgr_client.post(f"/api/v1/orders/{po.id}/{action}/", payload, format="json")
    assert r_mgr.status_code == 200, f"PROC_MGR {action} failed: {r_mgr.status_code} {r_mgr.data}"


# ---------------------------------------------------------------------------
# DEF-RBAC-D16: Unauthenticated requests return 401; forbidden authenticated stay 403
# ---------------------------------------------------------------------------
def test_d16_unauthenticated_returns_401_and_forbidden_returns_403(rbac_world):
    anon = make_client(None)
    assert anon.get("/api/v1/auth/users/me/").status_code == 401
    assert anon.get("/api/v1/orders/").status_code == 401

    forged_cookie = make_client(None)
    forged_cookie.cookies["sessionid"] = "forged-invalid-session-token"
    assert forged_cookie.get("/api/v1/auth/users/me/").status_code == 401

    forged_bearer = make_client(None)
    forged_bearer.credentials(HTTP_AUTHORIZATION="Bearer forged.jwt.token")
    assert forged_bearer.get("/api/v1/auth/users/me/").status_code == 401

    # Logged in then logged out
    session_client = make_client(None)
    login_resp = session_client.post(
        "/api/v1/auth/login/",
        {"email": rbac_world["users"][Role.REQUESTER].email, "password": "Password123!"},
        format="json",
    )
    assert login_resp.status_code == 200
    assert session_client.get("/api/v1/auth/users/me/").status_code == 200
    session_client.post("/api/v1/auth/logout/")
    assert session_client.get("/api/v1/auth/users/me/").status_code == 401

    # Authenticated-but-forbidden MUST still be 403
    req_client = make_client(rbac_world["users"][Role.REQUESTER])
    assert req_client.get("/api/v1/vendors/").status_code == 403


# ---------------------------------------------------------------------------
# DEF-RBAC-D19 & D20: Invoice DELETE state guard + MatchException PATCH RBAC
# ---------------------------------------------------------------------------
def _make_received_invoice_with_exception(rbac_world, suffix):
    from datetime import timedelta

    from django.utils import timezone

    from apps.invoices.models import MatchException, SupplierInvoice

    today = timezone.now().date()
    po = make_po(rbac_world, target_status=PurchaseOrder.STATUS_ISSUED)
    inv = SupplierInvoice.objects.create(
        invoice_number=f"INV-RBAC-{suffix}",
        vendor=rbac_world["vendor_a"],
        po=po,
        invoice_date=today,
        due_date=today + timedelta(days=30),
        status=SupplierInvoice.STATUS_RECEIVED,
        subtotal="1000.00",
        tax_amount="100.00",
        total_amount="1100.00",
    )
    exc = MatchException.objects.create(
        invoice=inv,
        exception_type=MatchException.TYPE_PRICE_VARIANCE,
        status=MatchException.STATUS_OPEN,
        description="Initial variance note",
        variance_amount="50.00",
    )
    return inv, exc


@pytest.mark.parametrize("role_code", [None, *ALL_ROLE_CODES])
def test_d19_invoice_destroy_rbac_vs_immutable_state_guard(rbac_world, role_code):
    from apps.invoices.models import SupplierInvoice

    inv, _ = _make_received_invoice_with_exception(rbac_world, f"D19-{role_code or 'ANON'}")
    client = make_client(rbac_world["users"][role_code] if role_code else None)
    resp = client.delete(f"/api/v1/invoices/{inv.id}/")

    if role_code is None:
        assert resp.status_code == 401
    elif role_code in (Role.SUPER_ADMIN, Role.FINANCE_AP):
        assert resp.status_code == 400, f"{role_code} got {resp.status_code}: {resp.data}"
        assert resp.data["error"]["code"] == "INVALID_STATE"
    else:
        assert resp.status_code == 403, f"{role_code} got {resp.status_code}: {resp.data}"

    assert SupplierInvoice.objects.filter(pk=inv.pk).exists()


@pytest.mark.parametrize("role_code", [None, *ALL_ROLE_CODES])
def test_d20_match_exception_patch_rbac_and_state_guards(rbac_world, role_code):
    from apps.audit.models import AuditLog
    from apps.invoices.models import MatchException

    inv, exc = _make_received_invoice_with_exception(rbac_world, f"D20-{role_code or 'ANON'}")
    client = make_client(rbac_world["users"][role_code] if role_code else None)
    url = f"/api/v1/invoices/exceptions/{exc.id}/"

    resp_patch = client.patch(
        url,
        {
            "description": f"Updated by {role_code}",
            "status": MatchException.STATUS_RESOLVED,
            "resolution_notes": "Bypass attempt",
        },
        format="json",
    )
    exc.refresh_from_db()

    if role_code is None:
        assert resp_patch.status_code == 401
        assert exc.description == "Initial variance note"
    elif role_code in (Role.SUPER_ADMIN, Role.FINANCE_AP):
        assert (
            resp_patch.status_code == 200
        ), f"{role_code} failed PATCH /exceptions/: {resp_patch.status_code} {resp_patch.data}"
        assert exc.description == f"Updated by {role_code}"
        assert exc.status == MatchException.STATUS_OPEN
        assert exc.resolved_by is None
        assert exc.resolution_notes == ""
        assert AuditLog.objects.filter(
            target_model="MatchException",
            target_object_id=str(exc.id),
            action=AuditLog.ACTION_UPDATE,
        ).exists()
    else:
        assert (
            resp_patch.status_code == 403
        ), f"{role_code} unexpectedly allowed PATCH /exceptions/: {resp_patch.status_code}"
        assert exc.description == "Initial variance note"

    # Partial PUT fails validation (400) while full valid PUT updates safely (TC-INV-017-P/037-P)
    # without bypassing read-only resolution fields; DELETE allowed for SUPER_ADMIN/FINANCE_AP (TC-INV-019-P/039-P).
    resp_put_invalid = client.put(url, {"description": "Put attempt"}, format="json")
    resp_put_valid = client.put(
        url,
        {
            "invoice": str(inv.id),
            "exception_type": exc.exception_type,
            "description": f"Full PUT by {role_code}",
            "variance_amount": "75.00",
            "status": MatchException.STATUS_RESOLVED,
            "resolution_notes": "Bypass via PUT",
        },
        format="json",
    )
    if role_code is None:
        assert resp_put_invalid.status_code == 401
        assert resp_put_valid.status_code == 401
        assert client.delete(url).status_code == 401
    elif role_code in (Role.SUPER_ADMIN, Role.FINANCE_AP):
        assert resp_put_invalid.status_code == 400
        assert (
            resp_put_valid.status_code == 200
        ), f"{role_code} failed valid PUT /exceptions/: {resp_put_valid.status_code} {resp_put_valid.data}"
        exc.refresh_from_db()
        assert exc.description == f"Full PUT by {role_code}"
        assert exc.status == MatchException.STATUS_OPEN
        assert exc.resolved_by is None
        assert exc.resolution_notes == ""
        assert client.delete(url).status_code == 204
        assert not MatchException.objects.filter(pk=exc.pk).exists()
    else:
        assert resp_put_invalid.status_code == 403
        assert resp_put_valid.status_code == 403
        assert client.delete(url).status_code == 403


def test_d20_resolved_match_exception_cannot_be_patched(rbac_world):
    from apps.invoices.models import MatchException

    _, exc = _make_received_invoice_with_exception(rbac_world, "D20-RESOLVED")
    exc.status = MatchException.STATUS_RESOLVED
    exc.resolved_by = rbac_world["users"][Role.FINANCE_AP]
    exc.resolution_notes = "Verified credit memo"
    exc.save(update_fields=["status", "resolved_by", "resolution_notes"])

    fin_client = make_client(rbac_world["users"][Role.FINANCE_AP])
    resp = fin_client.patch(
        f"/api/v1/invoices/exceptions/{exc.id}/",
        {"description": "Tamper after close"},
        format="json",
    )
    assert resp.status_code == 400
    exc.refresh_from_db()
    assert exc.description == "Initial variance note"


# ---------------------------------------------------------------------------
# DEF-RBAC-D21 / DEF-API-008: Auditor notification write block & read-state isolation
# ---------------------------------------------------------------------------
def test_d21_auditor_notification_self_actions_and_cross_user_isolation(rbac_world):
    from apps.notifications.models import Notification

    auditor = rbac_world["users"][Role.AUDITOR]
    requester = rbac_world["users"][Role.REQUESTER]

    aud_notif = Notification.objects.create(
        recipient=auditor,
        notification_type=Notification.TYPE_SYSTEM_ALERT,
        title="Audit checkpoint reminder",
        message="Export weekly evidence pack",
    )
    other_notif = Notification.objects.create(
        recipient=requester,
        notification_type=Notification.TYPE_APPROVAL_REQUIRED,
        title="Requester Only",
        message="Private inbox item",
    )

    aud_client = make_client(auditor)

    # TC-NTF-008-N (DEF-API-008): Read-only Compliance Auditor cannot create notifications (even for self)
    r_self = aud_client.post(
        "/api/v1/notifications/",
        {
            "recipient": str(auditor.id),
            "notification_type": Notification.TYPE_SYSTEM_ALERT,
            "title": "Audit checkpoint reminder",
            "message": "Export weekly evidence pack",
        },
        format="json",
    )
    assert (
        r_self.status_code == 403
    ), f"Auditor create unexpectedly allowed: {r_self.status_code} {r_self.data}"

    # Cross-user push still forbidden (ESC-906-N parity)
    r_cross = aud_client.post(
        "/api/v1/notifications/",
        {
            "recipient": str(requester.id),
            "notification_type": Notification.TYPE_SYSTEM_ALERT,
            "title": "Injected",
            "message": "Should be denied",
        },
        format="json",
    )
    assert r_cross.status_code == 403

    # Own read-state toggles & mark-all-read (TC-RBAC-NTF-032-P)
    assert aud_client.post(f"/api/v1/notifications/{aud_notif.id}/mark-read/").status_code == 200
    assert aud_client.post(f"/api/v1/notifications/{aud_notif.id}/mark-unread/").status_code == 200
    assert aud_client.post("/api/v1/notifications/mark-all-read/").status_code == 200
    assert Notification.objects.get(pk=aud_notif.id).is_read is True

    # Cross-user notification access/mutations denied (403 from AuditorReadOnlyPermission or 404 from queryset isolation)
    assert aud_client.get(f"/api/v1/notifications/{other_notif.id}/").status_code == 404
    assert (
        aud_client.patch(
            f"/api/v1/notifications/{other_notif.id}/", {"read": True}, format="json"
        ).status_code
        == 403
    )
    assert aud_client.post(f"/api/v1/notifications/{other_notif.id}/mark-read/").status_code == 404
    assert (
        aud_client.post(f"/api/v1/notifications/{other_notif.id}/mark-unread/").status_code == 404
    )
    other_notif.refresh_from_db()
    assert other_notif.is_read is False
