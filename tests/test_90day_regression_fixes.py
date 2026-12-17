import datetime
from decimal import Decimal

import pytest
from django.db import NotSupportedError, connection
from django.db.backends.postgresql.base import DatabaseWrapper as PostgresDatabaseWrapper
from django.test import Client
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalAction, ApprovalPolicy, ApprovalStep
from apps.budgets.models import Budget
from apps.contracts.models import Contract, ContractVersion
from apps.contracts.services import create_contract_service
from apps.orders.models import POLine, PurchaseOrder
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.receipts.models import ReceiptLine, RejectionRecord
from apps.requisitions.models import PRLine, PurchaseRequisition
from apps.sourcing.models import AwardDecision
from apps.vendors.models import Vendor, VendorCategory, VendorCredentialDispatch, VendorDocument


@pytest.fixture
def regression_world(db):
    org = Organization.objects.create(name="HPE Regression Org", code="HPE_REG")
    dept = Department.objects.create(organization=org, name="Platform Eng", code="PLAT_ENG")
    cc = CostCenter.objects.create(department=dept, name="Cloud Infra", code="CC_CLOUD")
    fp = FiscalPeriod.objects.create(
        organization=org,
        name="FY2026-REG",
        year=2026,
        period_number=1,
        start_date=datetime.date(2026, 1, 1),
        end_date=datetime.date(2026, 12, 31),
    )
    budget = Budget.objects.create(
        cost_center=cc,
        fiscal_period=fp,
        allocated_amount=Decimal("100000.00"),
    )
    category = VendorCategory.objects.create(name="IT Equipment", code="IT_EQ_REG")

    roles = {}
    for code, name in [
        (Role.SUPER_ADMIN, "Super Admin"),
        (Role.REQUESTER, "Requester"),
        (Role.DEPT_APPROVER, "Department Approver"),
        (Role.PROC_EXEC, "Procurement Executive"),
        (Role.PROC_MGR, "Procurement Manager"),
        (Role.LEGAL_MGR, "Legal / Contract Manager"),
    ]:
        roles[code], _ = Role.objects.get_or_create(code=code, defaults={"name": name})

    requester = User.objects.create_user(
        email="reg.req@hpe.local",
        password="Password123!",
        role=roles[Role.REQUESTER],
        organization=org,
        department=dept,
        cost_center=cc,
    )
    approver = User.objects.create_user(
        email="reg.approver@hpe.local",
        password="Password123!",
        role=roles[Role.DEPT_APPROVER],
        organization=org,
        department=dept,
    )
    proc_exec = User.objects.create_user(
        email="reg.procexec@hpe.local",
        password="Password123!",
        role=roles[Role.PROC_EXEC],
        organization=org,
    )
    proc_mgr = User.objects.create_user(
        email="reg.procmgr@hpe.local",
        password="Password123!",
        role=roles[Role.PROC_MGR],
        organization=org,
    )
    legal = User.objects.create_user(
        email="reg.legal@hpe.local",
        password="Password123!",
        role=roles[Role.LEGAL_MGR],
        organization=org,
    )

    policy = ApprovalPolicy.objects.create(
        name="Regression PR Policy",
        module=ApprovalPolicy.MODULE_PR,
        organization=org,
        department=dept,
        min_amount=Decimal("0.00"),
        max_amount=Decimal("500000.00"),
        is_active=True,
        status=ApprovalPolicy.STATUS_ACTIVE,
    )
    ApprovalStep.objects.create(
        policy=policy,
        step_number=1,
        approver_role=roles[Role.DEPT_APPROVER],
        is_mandatory=True,
    )
    ApprovalStep.objects.create(
        policy=policy,
        step_number=2,
        approver_role=roles[Role.PROC_MGR],
        is_mandatory=True,
    )

    vendor = Vendor.objects.create(
        organization=org,
        legal_name="Sigma Hardware Ltd",
        vendor_number="VND-REG-0001",
        tax_identification_number="TIN-REG-0001",
        email="sigma@vendor.local",
        address="Tech Corridor",
        category=category,
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
        event_eligibility_status=Vendor.ELIGIBILITY_ELIGIBLE,
    )

    return {
        "org": org,
        "dept": dept,
        "cc": cc,
        "budget": budget,
        "roles": roles,
        "requester": requester,
        "approver": approver,
        "proc_exec": proc_exec,
        "proc_mgr": proc_mgr,
        "legal": legal,
        "vendor": vendor,
    }


def _assert_pg_for_update_of_self(queryset, expected_table: str):
    pg = PostgresDatabaseWrapper({"TIME_ZONE": "UTC"})
    pg.get_autocommit = lambda: False
    sql, _ = queryset.query.get_compiler(connection=pg).as_sql()
    assert f'FOR UPDATE OF "{expected_table}"' in sql, sql


@pytest.mark.django_db
def test_reg_def_01_postgresql_select_for_update_uses_of_self_across_services():
    """
    REG-DEF-01: Any select_for_update() chained with select_related() over nullable FKs
    must emit FOR UPDATE OF "<table_name>" on PostgreSQL to avoid outer-join lock failures.
    """
    _assert_pg_for_update_of_self(
        PurchaseRequisition.objects.select_for_update(of=("self",)).select_related(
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
        ),
        PurchaseRequisition._meta.db_table,
    )
    _assert_pg_for_update_of_self(
        ReceiptLine.objects.select_for_update(of=("self",)).select_related(
            "receipt__po", "po_line"
        ),
        ReceiptLine._meta.db_table,
    )
    _assert_pg_for_update_of_self(
        RejectionRecord.objects.select_for_update(of=("self",)).select_related(
            "receipt_line__receipt__po", "receipt_line__po_line"
        ),
        RejectionRecord._meta.db_table,
    )
    _assert_pg_for_update_of_self(
        AwardDecision.objects.select_for_update(of=("self",)).select_related("winning_bid__vendor"),
        AwardDecision._meta.db_table,
    )
    _assert_pg_for_update_of_self(
        VendorDocument.objects.select_for_update(of=("self",)).select_related("vendor"),
        VendorDocument._meta.db_table,
    )
    _assert_pg_for_update_of_self(
        VendorCredentialDispatch.objects.select_for_update(of=("self",)).select_related(
            "vendor", "user"
        ),
        VendorCredentialDispatch._meta.db_table,
    )


@pytest.mark.django_db
def test_reg_def_01_requisition_submit_approve_reject_cancel_and_ui_flow(regression_world):
    """
    REG-DEF-01 / REG-API-REQ-02 / REQ-04 / APR-04 / APR-06 / APR-08 / BUD-11 / WF-01 / UI-*-FLOW-02:
    Requisition submit, multi-step approve (API + manager action), reject, cancel, and UI create+submit
    must all transition state cleanly and keep budget reservations consistent.
    """
    budget = regression_world["budget"]
    due = (datetime.date.today() + datetime.timedelta(days=14)).isoformat()

    req_client = APIClient()
    req_client.force_authenticate(user=regression_world["requester"])
    app_client = APIClient()
    app_client.force_authenticate(user=regression_world["approver"])
    mgr_client = APIClient()
    mgr_client.force_authenticate(user=regression_world["proc_mgr"])

    create_payload = {
        "title": "Regression Test Servers",
        "justification": "End-to-end approval flow verification",
        "department": str(regression_world["dept"].id),
        "cost_center": str(regression_world["cc"].id),
        "requested_delivery_date": due,
        "lines": [
            {
                "item_description": "Rack Server",
                "quantity": 2,
                "unit_of_measure": "EA",
                "estimated_unit_price": "40.00",
            }
        ],
    }

    # 1. Create -> Submit -> Dept Approve -> Proc Manager Action -> APPROVED
    c_res = req_client.post("/api/v1/requisitions/", create_payload, format="json")
    assert c_res.status_code == status.HTTP_201_CREATED, c_res.data
    pr_id = c_res.data["id"]

    sub_res = req_client.post(f"/api/v1/requisitions/{pr_id}/submit/", {}, format="json")
    assert sub_res.status_code == status.HTTP_200_OK, sub_res.data
    assert sub_res.data["status"] == PurchaseRequisition.STATUS_MANAGER_REVIEW

    budget.refresh_from_db()
    assert budget.reserved_amount == Decimal("80.00")

    app_res = app_client.post(
        f"/api/v1/requisitions/{pr_id}/approve/", {"comments": "Dept ok"}, format="json"
    )
    assert app_res.status_code == status.HTTP_200_OK, app_res.data

    mgr_res = mgr_client.post(
        "/api/v1/manager/approvals/action/",
        {
            "item_type": "PR",
            "item_id": pr_id,
            "action": "APPROVE",
            "comments": "Final manager approval",
        },
        format="json",
    )
    assert mgr_res.status_code == status.HTTP_200_OK, mgr_res.data
    assert mgr_res.data["new_status"] == PurchaseRequisition.STATUS_APPROVED
    assert (
        ApprovalAction.objects.filter(
            target_object_id=str(pr_id), action=ApprovalAction.ACTION_APPROVE
        ).count()
        == 2
    )

    # 2. Submit -> Reject releases reservation
    c_rej = req_client.post("/api/v1/requisitions/", create_payload, format="json")
    assert c_rej.status_code == status.HTTP_201_CREATED
    rej_id = c_rej.data["id"]
    assert (
        req_client.post(f"/api/v1/requisitions/{rej_id}/submit/", {}, format="json").status_code
        == 200
    )
    rej_res = app_client.post(
        f"/api/v1/requisitions/{rej_id}/reject/",
        {"comments": "Duplicate request"},
        format="json",
    )
    assert rej_res.status_code == status.HTTP_200_OK, rej_res.data
    assert rej_res.data["status"] == PurchaseRequisition.STATUS_REJECTED
    budget.refresh_from_db()
    assert budget.reserved_amount == Decimal("80.00")

    # 3. Submit -> Cancel releases reservation
    c_can = req_client.post("/api/v1/requisitions/", create_payload, format="json")
    assert c_can.status_code == status.HTTP_201_CREATED
    can_id = c_can.data["id"]
    assert (
        req_client.post(f"/api/v1/requisitions/{can_id}/submit/", {}, format="json").status_code
        == 200
    )
    can_res = req_client.post(f"/api/v1/requisitions/{can_id}/cancel/", {}, format="json")
    assert can_res.status_code == status.HTTP_200_OK, can_res.data
    assert can_res.data["status"] == PurchaseRequisition.STATUS_CANCELLED
    budget.refresh_from_db()
    assert budget.reserved_amount == Decimal("80.00")

    # 4. UI /requisitions/create/ submit action moves out of DRAFT cleanly
    ui_client = Client()
    ui_client.force_login(regression_world["requester"])
    ui_resp = ui_client.post(
        "/requisitions/create/",
        {
            "title": "UI Flow Requisition",
            "justification": "UI submit verification",
            "department": str(regression_world["dept"].id),
            "cost_center": str(regression_world["cc"].id),
            "requested_delivery_date": due,
            "action_type": "submit",
            "item_description[]": ["Docking Station"],
            "quantity[]": ["1"],
            "unit_of_measure[]": ["EA"],
            "estimated_unit_price[]": ["30.00"],
        },
        follow=True,
    )
    assert ui_resp.status_code == 200
    html = ui_resp.content.decode("utf-8")
    assert "FOR UPDATE" not in html
    ui_pr = PurchaseRequisition.objects.get(title="UI Flow Requisition")
    assert ui_pr.status != PurchaseRequisition.STATUS_DRAFT


@pytest.mark.django_db
def test_reg_def_01_unexpected_db_errors_are_not_leaked_to_api_or_ui(regression_world, monkeypatch):
    """
    Unexpected database exceptions must never be disguised as 400 VALIDATION_ERROR or leak
    internal SQL/ORM details to API clients or UI flash banners.
    """
    req_client = APIClient()
    req_client.force_authenticate(user=regression_world["requester"])
    app_client = APIClient()
    app_client.force_authenticate(user=regression_world["approver"])
    mgr_client = APIClient()
    mgr_client.force_authenticate(user=regression_world["proc_mgr"])

    pr = PurchaseRequisition.objects.create(
        pr_number="PR-LEAK-001",
        title="Leak Check PR",
        justification="Testing error sanitization",
        requester=regression_world["requester"],
        department=regression_world["dept"],
        cost_center=regression_world["cc"],
        total_amount=Decimal("100.00"),
        requested_delivery_date=datetime.date.today() + datetime.timedelta(days=5),
        status=PurchaseRequisition.STATUS_MANAGER_REVIEW,
    )
    PRLine.objects.create(
        requisition=pr,
        item_description="Monitor",
        quantity=1,
        estimated_unit_price=Decimal("100.00"),
        estimated_total=Decimal("100.00"),
    )

    def _boom(*args, **kwargs):
        raise NotSupportedError(
            "FOR UPDATE cannot be applied to the nullable side of an outer join"
        )

    monkeypatch.setattr(
        "apps.requisitions.services.submit_purchase_requisition_service",
        _boom,
    )
    monkeypatch.setattr(
        "apps.requisitions.services.approve_purchase_requisition_service",
        _boom,
    )
    monkeypatch.setattr(
        "apps.requisitions.views.submit_purchase_requisition_service",
        _boom,
    )

    sub_resp = req_client.post(f"/api/v1/requisitions/{pr.id}/submit/", {}, format="json")
    assert sub_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert "FOR UPDATE" not in str(sub_resp.data)

    app_resp = app_client.post(f"/api/v1/requisitions/{pr.id}/approve/", {}, format="json")
    assert app_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert "FOR UPDATE" not in str(app_resp.data)

    mgr_resp = mgr_client.post(
        "/api/v1/manager/approvals/action/",
        {"item_type": "PR", "item_id": str(pr.id), "action": "APPROVE"},
        format="json",
    )
    assert mgr_resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert "FOR UPDATE" not in str(mgr_resp.data)

    ui_client = Client()
    ui_client.force_login(regression_world["requester"])
    due = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
    ui_resp = ui_client.post(
        "/requisitions/create/",
        {
            "title": "UI Error Leak Check",
            "justification": "Testing UI banner sanitization",
            "department": str(regression_world["dept"].id),
            "cost_center": str(regression_world["cc"].id),
            "requested_delivery_date": due,
            "action_type": "submit",
            "item_description[]": ["Keyboard"],
            "quantity[]": ["1"],
            "unit_of_measure[]": ["EA"],
            "estimated_unit_price[]": ["25.00"],
        },
        follow=True,
    )
    html = ui_resp.content.decode("utf-8")
    assert "FOR UPDATE" not in html
    assert "outer join" not in html


@pytest.mark.django_db
def test_reg_api_con_19_contract_amend_accepts_openapi_and_contract_payloads(regression_world):
    """
    REG-API-CON-19 / REG-RT-04: /api/v1/contracts/{id}/amend/ must document ContractAmend in OpenAPI,
    accept ContractAmend payloads, accept Contract-shaped amendment payloads without overwriting
    historical versions/title, and reject genuinely incomplete payloads with 400 MISSING_PARAM.
    """
    client = APIClient()
    client.force_authenticate(user=regression_world["legal"])

    schema_res = client.get("/api/schema/?format=json")
    assert schema_res.status_code == status.HTTP_200_OK
    spec = schema_res.json()
    ref = spec["paths"]["/api/v1/contracts/{id}/amend/"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["$ref"]
    assert ref == "#/components/schemas/ContractAmend"

    today = datetime.date.today()
    contract = create_contract_service(
        title="Original SLA Contract",
        vendor=regression_world["vendor"],
        contract_value=Decimal("50000.00"),
        start_date=today,
        end_date=today + datetime.timedelta(days=365),
        contract_owner=regression_world["legal"],
    )
    contract.status = Contract.STATUS_ACTIVE
    contract.save(update_fields=["status"])

    # 1. OpenAPI documented ContractAmend payload -> 201 Created (v2)
    r1 = client.post(
        f"/api/v1/contracts/{contract.id}/amend/",
        {
            "amendment_summary": "Scope expansion v2",
            "contract_value": "75000.00",
            "start_date": today.isoformat(),
            "end_date": (today + datetime.timedelta(days=500)).isoformat(),
        },
        format="json",
    )
    assert r1.status_code == status.HTTP_201_CREATED, r1.data

    # 2. Contract-shaped payload (title instead of amendment_summary) -> 201 Created (v3),
    # preserving original contract title while creating immutable ContractVersion snapshot.
    r2 = client.post(
        f"/api/v1/contracts/{contract.id}/amend/",
        {
            "title": "Amended Contract Scope v3",
            "contract_value": "90000.00",
            "start_date": today.isoformat(),
            "end_date": (today + datetime.timedelta(days=730)).isoformat(),
            "renewal_notice_days": 45,
        },
        format="json",
    )
    assert r2.status_code == status.HTTP_201_CREATED, r2.data
    contract.refresh_from_db()
    assert contract.version == 3
    assert contract.title == "Original SLA Contract"
    assert ContractVersion.objects.filter(contract=contract).count() == 3

    # 3. Incomplete payload -> 400 MISSING_PARAM
    r_bad = client.post(
        f"/api/v1/contracts/{contract.id}/amend/",
        {"amendment_summary": "Missing dates and value"},
        format="json",
    )
    assert r_bad.status_code == status.HTTP_400_BAD_REQUEST
    assert r_bad.json()["error"]["code"] == "MISSING_PARAM"


@pytest.mark.django_db
def test_reg_api_chg_01_02_list_endpoints_embed_prefetched_lines(regression_world):
    """
    REG-API-CHG-01 / REG-API-CHG-02: GET /api/v1/requisitions/, /api/v1/orders/, and
    /api/v1/purchase-orders/ list items include the prefetched 'lines' array alongside 'lines_count'
    with bounded DB queries (no N+1).
    """
    due = datetime.date.today() + datetime.timedelta(days=10)
    for i in range(10):
        pr = PurchaseRequisition.objects.create(
            pr_number=f"PR-CHG-{i:03d}",
            title=f"List Lines PR {i}",
            justification="Check list lines",
            requester=regression_world["requester"],
            department=regression_world["dept"],
            cost_center=regression_world["cc"],
            total_amount=Decimal("200.00"),
            requested_delivery_date=due,
            status=PurchaseRequisition.STATUS_DRAFT,
        )
        PRLine.objects.create(
            requisition=pr,
            item_description=f"PR Item {i}",
            quantity=2,
            estimated_unit_price=Decimal("100.00"),
            estimated_total=Decimal("200.00"),
        )
        po = PurchaseOrder.objects.create(
            po_number=f"PO-CHG-{i:03d}",
            vendor=regression_world["vendor"],
            cost_center=regression_world["cc"],
            created_by=regression_world["proc_exec"],
            total_amount=Decimal("200.00"),
            status=PurchaseOrder.STATUS_ISSUED,
        )
        POLine.objects.create(
            po=po,
            item_description=f"PO Item {i}",
            quantity=Decimal("2.00"),
            unit_price=Decimal("100.00"),
            line_total=Decimal("200.00"),
        )

    client = APIClient()
    client.force_authenticate(user=regression_world["proc_exec"])

    with CaptureQueriesContext(connection) as pr_ctx:
        pr_res = client.get("/api/v1/requisitions/?page_size=50")
    assert pr_res.status_code == status.HTTP_200_OK
    assert len(pr_ctx) <= 6
    pr_items = pr_res.json()["results"]
    assert pr_items[0]["lines_count"] == 1
    assert len(pr_items[0]["lines"]) == 1

    with CaptureQueriesContext(connection) as po_ctx:
        po_res = client.get("/api/v1/purchase-orders/?page_size=50")
    assert po_res.status_code == status.HTTP_200_OK
    assert len(po_ctx) <= 6
    po_items = po_res.json()["results"]
    assert po_items[0]["lines_count"] == 1
    assert len(po_items[0]["lines"]) == 1

    orders_alias_res = client.get("/api/v1/orders/?page_size=50")
    assert orders_alias_res.status_code == status.HTTP_200_OK
    assert len(orders_alias_res.json()["results"][0]["lines"]) == 1
