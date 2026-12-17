import datetime
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.approvals.models import ApprovalAction, ApprovalPolicy, ApprovalStep
from apps.budgets.models import Budget
from apps.contracts.models import Contract, ContractVersion
from apps.contracts.services import create_contract_service
from apps.orders.models import POLine, PurchaseOrder
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.receipts.models import GoodsReceipt
from apps.requisitions.models import PRLine, PurchaseRequisition
from apps.vendors.models import Vendor, VendorCategory, VendorDocument

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<<>>\n%%EOF\n"


@pytest.fixture
def integration_world(db):
    org = Organization.objects.create(name="HPE Integration Org", code="HPE_INT")
    dept = Department.objects.create(organization=org, name="IT Operations", code="IT_OPS")
    cc = CostCenter.objects.create(department=dept, name="Core Infra", code="CC_INFRA")
    fp = FiscalPeriod.objects.create(
        organization=org,
        name="FY2026-INT",
        year=2026,
        period_number=1,
        start_date=datetime.date(2026, 1, 1),
        end_date=datetime.date(2026, 12, 31),
    )
    Budget.objects.create(
        cost_center=cc,
        fiscal_period=fp,
        allocated_amount=Decimal("500000.00"),
    )
    category = VendorCategory.objects.create(name="Enterprise Hardware", code="ENT_HW_90D")

    role_objs = {}
    for code, name in [
        (Role.SUPER_ADMIN, "Super Admin"),
        (Role.REQUESTER, "Requester"),
        (Role.DEPT_APPROVER, "Department Approver"),
        (Role.PROC_EXEC, "Procurement Executive"),
        (Role.PROC_MGR, "Procurement Manager"),
        (Role.STORES_RECEIVER, "Stores / Receiver"),
        (Role.LEGAL_MGR, "Legal / Contract Manager"),
        (Role.FINANCE_AP, "Finance / AP"),
        (Role.VENDOR_USER, "Vendor User"),
    ]:
        role_objs[code], _ = Role.objects.get_or_create(code=code, defaults={"name": name})

    admin = User.objects.create_user(
        email="int.admin@hpe.local",
        password="Password123!",
        role=role_objs[Role.SUPER_ADMIN],
        is_superuser=True,
        is_staff=True,
        organization=org,
    )
    requester = User.objects.create_user(
        email="int.req@hpe.local",
        password="Password123!",
        role=role_objs[Role.REQUESTER],
        organization=org,
        department=dept,
        cost_center=cc,
    )
    dept_approver = User.objects.create_user(
        email="int.approver@hpe.local",
        password="Password123!",
        role=role_objs[Role.DEPT_APPROVER],
        organization=org,
        department=dept,
    )
    proc_exec = User.objects.create_user(
        email="int.procexec@hpe.local",
        password="Password123!",
        role=role_objs[Role.PROC_EXEC],
        organization=org,
    )
    proc_mgr = User.objects.create_user(
        email="int.procmgr@hpe.local",
        password="Password123!",
        role=role_objs[Role.PROC_MGR],
        organization=org,
    )
    stores = User.objects.create_user(
        email="int.stores@hpe.local",
        password="Password123!",
        role=role_objs[Role.STORES_RECEIVER],
        organization=org,
    )
    legal = User.objects.create_user(
        email="int.legal@hpe.local",
        password="Password123!",
        role=role_objs[Role.LEGAL_MGR],
        organization=org,
    )

    vendor = Vendor.objects.create(
        organization=org,
        legal_name="Apex Infrastructure Pvt Ltd",
        vendor_number="VND-INT-0001",
        tax_identification_number="TIN-INT-0001",
        email="apex@vendor.local",
        address="Bengaluru Tech Park",
        category=category,
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
        event_eligibility_status=Vendor.ELIGIBILITY_ELIGIBLE,
    )
    other_vendor = Vendor.objects.create(
        organization=org,
        legal_name="Zenith Supplies Ltd",
        vendor_number="VND-INT-0002",
        tax_identification_number="TIN-INT-0002",
        email="zenith@vendor.local",
        address="Chennai Industrial Corridor",
        category=category,
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
        event_eligibility_status=Vendor.ELIGIBILITY_ELIGIBLE,
    )
    vendor_user = User.objects.create_user(
        email="int.vendor@vendor.local",
        password="Password123!",
        role=role_objs[Role.VENDOR_USER],
        vendor=vendor,
    )
    other_vendor_user = User.objects.create_user(
        email="int.othervendor@vendor.local",
        password="Password123!",
        role=role_objs[Role.VENDOR_USER],
        vendor=other_vendor,
    )

    return {
        "org": org,
        "dept": dept,
        "cc": cc,
        "category": category,
        "roles": role_objs,
        "admin": admin,
        "requester": requester,
        "dept_approver": dept_approver,
        "proc_exec": proc_exec,
        "proc_mgr": proc_mgr,
        "stores": stores,
        "legal": legal,
        "vendor": vendor,
        "other_vendor": other_vendor,
        "vendor_user": vendor_user,
        "other_vendor_user": other_vendor_user,
    }


def _create_and_submit_pr(world, pr_num: str, unit_price: Decimal = Decimal("100.00")):
    pr = PurchaseRequisition.objects.create(
        pr_number=pr_num,
        title=f"Requisition {pr_num}",
        justification="90-day integration verification",
        requester=world["requester"],
        department=world["dept"],
        cost_center=world["cc"],
        total_amount=unit_price,
        requested_delivery_date=datetime.date.today() + datetime.timedelta(days=10),
    )
    PRLine.objects.create(
        requisition=pr,
        item_description="Enterprise Server Chassis",
        quantity=Decimal("1.00"),
        unit_of_measure="EA",
        estimated_unit_price=unit_price,
        estimated_total=unit_price,
    )
    req_client = APIClient()
    req_client.force_authenticate(user=world["requester"])
    sub_res = req_client.post(f"/api/v1/requisitions/{pr.id}/submit/", {}, format="json")
    assert sub_res.status_code == status.HTTP_200_OK, sub_res.data
    pr.refresh_from_db()
    return pr, req_client


@pytest.mark.django_db
def test_api_apr_03_05_route_matches_enforcement_when_step1_archived_or_optional(integration_world):
    """
    API-APR-03 & API-APR-05:
    If Step 1 on the active policy is archived or non-mandatory and only PROC_MGR
    is mandatory, resolved_route reports step 1 as PROC_MGR, /approve/ accepts PROC_MGR
    on step 1, and PR transitions immediately to APPROVED without a hidden step.
    """
    ApprovalPolicy.objects.filter(module=ApprovalPolicy.MODULE_PR).update(is_active=False)
    policy = ApprovalPolicy.objects.create(
        name="Single Mandatory ProcMgr Policy",
        organization=integration_world["org"],
        department=integration_world["dept"],
        module=ApprovalPolicy.MODULE_PR,
        min_amount=Decimal("0.00"),
        is_active=True,
        status=ApprovalPolicy.STATUS_ACTIVE,
    )
    archived_step = ApprovalStep.objects.create(
        policy=policy,
        step_number=1,
        approver_role=integration_world["roles"][Role.DEPT_APPROVER],
        description="Department Approval",
        is_mandatory=True,
    )
    ApprovalStep.objects.create(
        policy=policy,
        step_number=2,
        approver_role=integration_world["roles"][Role.PROC_MGR],
        description="Procurement Manager Approval",
        is_mandatory=True,
    )

    admin_client = APIClient()
    admin_client.force_authenticate(user=integration_world["admin"])
    del_res = admin_client.delete(f"/api/v1/approvals/steps/{archived_step.id}/")
    assert del_res.status_code == status.HTTP_204_NO_CONTENT

    pr, req_client = _create_and_submit_pr(integration_world, "PR-INT-APR-01")
    detail_res = req_client.get(f"/api/v1/requisitions/{pr.id}/")
    assert detail_res.status_code == status.HTTP_200_OK
    steps = detail_res.data["resolved_route"]["steps"]
    assert [s["role_code"] for s in steps] == [Role.PROC_MGR]
    assert steps[0]["step_number"] == 1

    route_res = req_client.get(f"/api/v1/requisitions/{pr.id}/approval-route/")
    assert route_res.status_code == status.HTTP_200_OK
    assert [s["role_code"] for s in route_res.data["steps"]] == [Role.PROC_MGR]

    mgr_client = APIClient()
    mgr_client.force_authenticate(user=integration_world["proc_mgr"])
    app_res = mgr_client.post(
        f"/api/v1/requisitions/{pr.id}/approve/",
        {"comments": "Approved per resolved step 1."},
        format="json",
    )
    assert app_res.status_code == status.HTTP_200_OK, app_res.data
    assert app_res.data["status"] == PurchaseRequisition.STATUS_APPROVED
    assert (
        ApprovalAction.objects.filter(
            target_object_id=pr.id,
            target_model_name="PurchaseRequisition",
            action=ApprovalAction.ACTION_APPROVE,
        ).count()
        == 1
    )

    # Also verify non-archived is_mandatory=False Step 1 behaves identically
    archived_step.description = "Optional Dept Step"
    archived_step.is_mandatory = False
    archived_step.save(update_fields=["description", "is_mandatory"])

    pr2, req_client = _create_and_submit_pr(integration_world, "PR-INT-APR-02")
    detail_res2 = req_client.get(f"/api/v1/requisitions/{pr2.id}/")
    assert [s["role_code"] for s in detail_res2.data["resolved_route"]["steps"]] == [Role.PROC_MGR]
    app_res2 = mgr_client.post(
        f"/api/v1/requisitions/{pr2.id}/approve/",
        {"comments": "Single mandatory step."},
        format="json",
    )
    assert app_res2.status_code == status.HTTP_200_OK
    assert app_res2.data["status"] == PurchaseRequisition.STATUS_APPROVED


@pytest.mark.django_db
def test_api_con_19_contract_amend_openapi_matches_handler(integration_world):
    """
    API-CON-19: OpenAPI spec for POST /api/v1/contracts/{id}/amend/ must document
    ContractAmendSerializer (amendment_summary, contract_value, start_date, end_date),
    and submitting that documented payload succeeds with HTTP 201 and version 2.
    """
    client = APIClient()
    client.force_authenticate(user=integration_world["legal"])

    schema_res = client.get("/api/schema/?format=json")
    assert schema_res.status_code == status.HTTP_200_OK
    spec = schema_res.json()
    amend_op = spec["paths"]["/api/v1/contracts/{id}/amend/"]["post"]
    schema_ref = amend_op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    schema_name = schema_ref.rsplit("/", 1)[-1]
    amend_schema = spec["components"]["schemas"][schema_name]
    props = amend_schema["properties"]
    assert set(props.keys()) >= {"amendment_summary", "contract_value", "start_date", "end_date"}
    assert "title" not in props
    assert set(amend_schema.get("required", [])) >= {
        "amendment_summary",
        "contract_value",
        "start_date",
        "end_date",
    }

    today = datetime.date.today()
    contract = create_contract_service(
        title="Master Hardware Support",
        vendor=integration_world["vendor"],
        contract_value=Decimal("100000.00"),
        start_date=today,
        end_date=today + datetime.timedelta(days=365),
        contract_owner=integration_world["legal"],
    )
    contract.status = Contract.STATUS_ACTIVE
    contract.save(update_fields=["status"])

    payload = {
        "amendment_summary": "Extended term and increased SLA scope",
        "contract_value": "125000.00",
        "start_date": today.isoformat(),
        "end_date": (today + datetime.timedelta(days=545)).isoformat(),
    }
    res = client.post(f"/api/v1/contracts/{contract.id}/amend/", payload, format="json")
    assert res.status_code == status.HTTP_201_CREATED, res.data
    contract.refresh_from_db()
    assert contract.version == 2
    assert ContractVersion.objects.filter(contract=contract).count() == 2


@pytest.mark.django_db
def test_api_grn_09_partial_rejection_inspect_confirm_and_handoff(integration_world):
    """
    API-GRN-09 (+ API-GRN-08 / API-GRN-12):
    A partial GRN (6 received / 5 accepted / 1 rejected) after inspect + confirm + handoff
    must keep PO received quantity at 5.0 (accepted only, 50% fulfillment).
    """
    po = PurchaseOrder.objects.create(
        po_number="PO-INT-GRN-001",
        vendor=integration_world["vendor"],
        cost_center=integration_world["cc"],
        status=PurchaseOrder.STATUS_ISSUED,
        subtotal=Decimal("1000.00"),
        total_amount=Decimal("1000.00"),
        created_by=integration_world["proc_exec"],
    )
    po_line = POLine.objects.create(
        po=po,
        item_description="Network Switch 48-Port",
        quantity=Decimal("10.00"),
        unit_price=Decimal("100.00"),
        line_total=Decimal("1000.00"),
    )

    stores_client = APIClient()
    stores_client.force_authenticate(user=integration_world["stores"])
    create_res = stores_client.post(
        "/api/v1/receipts/",
        {
            "po": str(po.id),
            "delivery_note_number": "DN-INT-001",
            "lines": [
                {
                    "po_line_id": str(po_line.id),
                    "quantity_received": "6.00",
                    "quantity_accepted": "5.00",
                    "quantity_rejected": "1.00",
                    "rejection_reason": "One unit arrived with crushed casing",
                }
            ],
        },
        format="json",
    )
    assert create_res.status_code == status.HTTP_201_CREATED, create_res.data
    grn_id = create_res.data["id"]

    # Confirm inspection via empty inspect call (as API-GRN-08 does) -> must preserve 1 rejected
    insp_res = stores_client.post(f"/api/v1/receipts/{grn_id}/inspect/", {}, format="json")
    assert insp_res.status_code == status.HTTP_200_OK, insp_res.data

    conf_res = stores_client.post(f"/api/v1/receipts/{grn_id}/confirm/", {}, format="json")
    assert conf_res.status_code == status.HTTP_200_OK, conf_res.data

    handoff_res = stores_client.post(f"/api/v1/receipts/{grn_id}/handoff/", {}, format="json")
    assert handoff_res.status_code == status.HTTP_200_OK, handoff_res.data

    # Also verify inspect with accepted_quantity explicitly preserves rejection count
    rline_id = create_res.data["lines"][0]["id"]
    insp2_res = stores_client.post(
        f"/api/v1/receipts/{grn_id}/inspect/",
        {"lines": [{"receipt_line_id": rline_id, "passed": True, "accepted_quantity": 5}]},
        format="json",
    )
    assert insp2_res.status_code == status.HTTP_200_OK, insp2_res.data

    po.refresh_from_db()
    po_line.refresh_from_db()
    grn = GoodsReceipt.objects.get(id=grn_id)
    assert grn.lines.first().quantity_accepted == Decimal("5.00")
    assert grn.lines.first().quantity_rejected == Decimal("1.00")
    assert po_line.quantity_received == Decimal("5.00")
    assert po.status == PurchaseOrder.STATUS_PARTIAL_RECEIPT

    exec_client = APIClient()
    exec_client.force_authenticate(user=integration_world["proc_exec"])
    po_res = exec_client.get(f"/api/v1/orders/{po.id}/")
    assert po_res.status_code == status.HTTP_200_OK
    assert po_res.data["total_quantity_received"] == 5.0
    assert po_res.data["fulfillment_percentage"] == 50.0


@pytest.mark.django_db
def test_api_mx_def_01_completed_po_ack_and_reject_return_400(integration_world):
    """
    API-MX-DEF-01: Vendor calling acknowledge or vendor-reject on a COMPLETED PO
    must receive HTTP 400 INVALID_STATE (not 403 PERMISSION_DENIED) on both
    /api/v1/orders/ and /api/v1/purchase-orders/. Foreign and DRAFT POs stay 403.
    """
    completed_po = PurchaseOrder.objects.create(
        po_number="PO-INT-COMP-001",
        vendor=integration_world["vendor"],
        cost_center=integration_world["cc"],
        status=PurchaseOrder.STATUS_COMPLETED,
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        created_by=integration_world["proc_exec"],
    )
    draft_po = PurchaseOrder.objects.create(
        po_number="PO-INT-DRAFT-001",
        vendor=integration_world["vendor"],
        cost_center=integration_world["cc"],
        status=PurchaseOrder.STATUS_DRAFT,
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        created_by=integration_world["proc_exec"],
    )

    vendor_client = APIClient()
    vendor_client.force_authenticate(user=integration_world["vendor_user"])

    for prefix in ("orders", "purchase-orders"):
        ack_res = vendor_client.post(
            f"/api/v1/{prefix}/{completed_po.id}/acknowledge/", {}, format="json"
        )
        assert ack_res.status_code == status.HTTP_400_BAD_REQUEST, ack_res.data
        assert ack_res.data["error"]["code"] == "INVALID_STATE"
        assert "COMPLETED" in ack_res.data["error"]["message"]

        rej_res = vendor_client.post(
            f"/api/v1/{prefix}/{completed_po.id}/vendor-reject/",
            {"reason": "Too late to reject"},
            format="json",
        )
        assert rej_res.status_code == status.HTTP_400_BAD_REQUEST, rej_res.data
        assert rej_res.data["error"]["code"] == "INVALID_STATE"

    # Unissued DRAFT PO still returns 403
    assert (
        vendor_client.post(
            f"/api/v1/purchase-orders/{draft_po.id}/acknowledge/", {}, format="json"
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )

    # Foreign vendor still gets 403
    other_client = APIClient()
    other_client.force_authenticate(user=integration_world["other_vendor_user"])
    assert (
        other_client.post(
            f"/api/v1/orders/{completed_po.id}/acknowledge/", {}, format="json"
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )


@pytest.mark.django_db
def test_api_vnd_08_full_api_onboarding_kyc_upload_and_activation(integration_world):
    """
    API-VND-08 (+ INT-BLK-04 & INT-BLK-05):
    - Allowed-transitions on DRAFT vendor exposes SUBMITTED for procexec/procmgr/admin.
    - DRAFT -> SUBMITTED via /set-status/ works for authorized roles; DRAFT -> ACTIVE blocked (400).
    - Owning VENDOR_USER & procexec can upload KYC docs via POST /documents/ (invalid/0-byte rejected).
    - VENDOR_USER can submit via POST /submit/ once docs uploaded.
    - Verified KYC docs + /governance-status/ ACTIVE activates vendor for sourcing.
    """
    exec_client = APIClient()
    exec_client.force_authenticate(user=integration_world["proc_exec"])

    create_res = exec_client.post(
        "/api/v1/vendors/",
        {
            "legal_name": "Nova Peripherals Pvt Ltd",
            "tax_identification_number": "TIN-NOVA-90D-01",
            "email": "nova@peripherals.test",
            "address": "Hyderabad Cyber Towers",
            "category": str(integration_world["category"].id),
        },
        format="json",
    )
    assert create_res.status_code == status.HTTP_201_CREATED, create_res.data
    v1_id = create_res.data["id"]
    assert create_res.data["status"] == Vendor.STATUS_DRAFT

    # Allowed transitions for procexec & procmgr include SUBMITTED
    exec_trans = exec_client.get(f"/api/v1/vendors/{v1_id}/allowed-transitions/").json()["allowed"]
    assert Vendor.STATUS_SUBMITTED in exec_trans

    mgr_client = APIClient()
    mgr_client.force_authenticate(user=integration_world["proc_mgr"])
    mgr_trans = mgr_client.get(f"/api/v1/vendors/{v1_id}/allowed-transitions/").json()["allowed"]
    assert Vendor.STATUS_SUBMITTED in mgr_trans
    assert Vendor.STATUS_SUSPENDED in mgr_trans

    # Bypassing directly to ACTIVE remains blocked
    bypass_res = mgr_client.post(
        f"/api/v1/vendors/{v1_id}/set-status/",
        {"status": Vendor.STATUS_ACTIVE, "notes": "Try skip KYC"},
        format="json",
    )
    assert bypass_res.status_code == status.HTTP_400_BAD_REQUEST

    # Internal DRAFT -> SUBMITTED transition succeeds
    sub_status_res = exec_client.post(
        f"/api/v1/vendors/{v1_id}/set-status/",
        {"status": Vendor.STATUS_SUBMITTED},
        format="json",
    )
    assert sub_status_res.status_code == status.HTTP_200_OK, sub_status_res.data
    assert sub_status_res.data["status"] == Vendor.STATUS_SUBMITTED

    # Second vendor controlled by a VENDOR_USER: upload invalid -> rejected, valid -> submit -> verify -> activate
    v2 = Vendor.objects.create(
        organization=integration_world["org"],
        legal_name="Orbit Compute Ltd",
        vendor_number="VND-INT-ORBIT-02",
        tax_identification_number="TIN-ORBIT-90D-02",
        email="orbit@compute.test",
        address="Pune IT Park",
        category=integration_world["category"],
        status=Vendor.STATUS_DRAFT,
    )
    v2_user = User.objects.create_user(
        email="orbit.portal@compute.test",
        password="Password123!",
        role=integration_world["roles"][Role.VENDOR_USER],
        vendor=v2,
    )
    v2_client = APIClient()
    v2_client.force_authenticate(user=v2_user)

    v2_trans = v2_client.get(f"/api/v1/vendors/{v2.id}/allowed-transitions/").json()["allowed"]
    assert Vendor.STATUS_SUBMITTED in v2_trans

    # INT-BLK-04: invalid file type & 0-byte file rejected cleanly with 400
    bad_ext = SimpleUploadedFile(
        "malware.html", b"<script>alert(1)</script>", content_type="text/html"
    )
    bad_res = v2_client.post(
        f"/api/v1/vendors/{v2.id}/documents/",
        {"document_type": VendorDocument.DOC_TYPE_PAN, "title": "Bad", "file": bad_ext},
        format="multipart",
    )
    assert bad_res.status_code == status.HTTP_400_BAD_REQUEST

    empty_pdf = SimpleUploadedFile("empty.pdf", b"", content_type="application/pdf")
    empty_res = v2_client.post(
        f"/api/v1/vendors/{v2.id}/documents/",
        {"document_type": VendorDocument.DOC_TYPE_PAN, "title": "Empty", "file": empty_pdf},
        format="multipart",
    )
    assert empty_res.status_code == status.HTTP_400_BAD_REQUEST

    # Foreign vendor cannot upload to v2 (IDOR check)
    foreign_res = APIClient()
    foreign_res.force_authenticate(user=integration_world["vendor_user"])
    assert foreign_res.post(
        f"/api/v1/vendors/{v2.id}/documents/",
        {
            "document_type": VendorDocument.DOC_TYPE_PAN,
            "title": "Hijack",
            "file": SimpleUploadedFile("pan.pdf", VALID_PDF_BYTES, content_type="application/pdf"),
        },
        format="multipart",
    ).status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    # Upload 3 valid mandatory KYC documents (PAN, GST_CERT, BANK_LETTER)
    uploaded_ids = []
    for dtype, fname in [
        (VendorDocument.DOC_TYPE_PAN, "pan.pdf"),
        (VendorDocument.DOC_TYPE_GST, "gst.pdf"),
        (VendorDocument.DOC_TYPE_BANK, "bank.pdf"),
    ]:
        up_res = v2_client.post(
            f"/api/v1/vendors/{v2.id}/documents/",
            {
                "document_type": dtype,
                "title": f"Orbit {dtype}",
                "file": SimpleUploadedFile(fname, VALID_PDF_BYTES, content_type="application/pdf"),
            },
            format="multipart",
        )
        assert up_res.status_code == status.HTTP_201_CREATED, up_res.data
        assert "file" not in up_res.data
        uploaded_ids.append(up_res.data["id"])

    # VENDOR_USER submits vendor for KYC review via POST /submit/
    submit_res = v2_client.post(f"/api/v1/vendors/{v2.id}/submit/", {}, format="json")
    assert submit_res.status_code == status.HTTP_200_OK, submit_res.data
    assert submit_res.data["status"] == Vendor.STATUS_SUBMITTED

    # Vendor cannot verify own docs
    assert (
        v2_client.post(
            f"/api/v1/vendors/{v2.id}/verify-document/",
            {"document_id": uploaded_ids[0], "decision": "VERIFY"},
            format="json",
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )

    # Legal Manager verifies KYC docs, Procurement Manager activates vendor (INT-BLK-05)
    legal_client = APIClient()
    legal_client.force_authenticate(user=integration_world["legal"])
    for doc_id in uploaded_ids:
        ver_res = legal_client.post(
            f"/api/v1/vendors/{v2.id}/verify-document/",
            {"document_id": doc_id, "decision": "VERIFY", "notes": "Verified original copy"},
            format="json",
        )
        assert ver_res.status_code == status.HTTP_200_OK, ver_res.data
        assert ver_res.data["is_verified"] is True

    act_res = mgr_client.post(
        f"/api/v1/vendors/{v2.id}/governance-status/",
        {"status": Vendor.STATUS_ACTIVE, "notes": "KYC approved via API workflow"},
        format="json",
    )
    assert act_res.status_code == status.HTTP_200_OK, act_res.data
    v2.refresh_from_db()
    assert v2.status == Vendor.STATUS_ACTIVE
    assert v2.is_event_eligible is True

    # OpenAPI schema advertises POST upload/submit/verify-document
    schema_res = exec_client.get("/api/schema/?format=json")
    assert schema_res.status_code == status.HTTP_200_OK
    paths = schema_res.json()["paths"]
    assert "post" in paths["/api/v1/vendors/{id}/documents/"]
    assert "post" in paths["/api/v1/vendors/{id}/submit/"]
    assert "post" in paths["/api/v1/vendors/{id}/verify-document/"]


@pytest.mark.django_db
def test_api_grn_09_partial_rejection_infers_accepted_when_omitted(integration_world):
    """
    API-GRN-09 edge case: Submitting quantity_received=6 and quantity_rejected=1
    without quantity_accepted infers accepted=5 and updates PO received qty to 5.0 (50%).
    """
    po = PurchaseOrder.objects.create(
        po_number="PO-INT-GRN-002",
        vendor=integration_world["vendor"],
        cost_center=integration_world["cc"],
        status=PurchaseOrder.STATUS_ISSUED,
        subtotal=Decimal("1000.00"),
        total_amount=Decimal("1000.00"),
        created_by=integration_world["proc_exec"],
    )
    po_line = POLine.objects.create(
        po=po,
        item_description="Modular UPS Unit",
        quantity=Decimal("10.00"),
        unit_price=Decimal("100.00"),
        line_total=Decimal("1000.00"),
    )

    stores_client = APIClient()
    stores_client.force_authenticate(user=integration_world["stores"])
    res = stores_client.post(
        "/api/v1/receipts/",
        {
            "po": str(po.id),
            "delivery_note_number": "DN-INT-002",
            "lines": [
                {
                    "po_line_id": str(po_line.id),
                    "quantity_received": "6.00",
                    "quantity_rejected": "1.00",
                    "rejection_reason": "Packaging crushed on 1 unit",
                }
            ],
        },
        format="json",
    )
    assert res.status_code == status.HTTP_201_CREATED, res.data
    assert Decimal(str(res.data["lines"][0]["quantity_accepted"])) == Decimal("5.00")
    assert Decimal(str(res.data["lines"][0]["quantity_rejected"])) == Decimal("1.00")

    po_line.refresh_from_db()
    assert po_line.quantity_received == Decimal("5.00")

    exec_client = APIClient()
    exec_client.force_authenticate(user=integration_world["proc_exec"])
    po_res = exec_client.get(f"/api/v1/orders/{po.id}/")
    assert po_res.status_code == status.HTTP_200_OK
    assert po_res.data["total_quantity_received"] == 5.0
    assert po_res.data["fulfillment_percentage"] == 50.0


@pytest.mark.django_db
def test_pr_approval_reminders_resolve_cost_center_and_org_policy(integration_world):
    """
    Notification reminder routing must pass cost_center & organization to
    evaluate_approval_chain so reminders target the same step-1 approver role as approve/.
    """
    from django.utils import timezone

    from apps.notifications.models import Notification
    from apps.notifications.services import scan_overdue_approvals_and_escalate_service

    ApprovalPolicy.objects.filter(module=ApprovalPolicy.MODULE_PR).update(is_active=False)
    global_policy = ApprovalPolicy.objects.create(
        name="Global Fallback ProcMgr Policy",
        organization=None,
        module=ApprovalPolicy.MODULE_PR,
        min_amount=Decimal("0.00"),
        is_active=True,
        status=ApprovalPolicy.STATUS_ACTIVE,
    )
    ApprovalStep.objects.create(
        policy=global_policy,
        step_number=1,
        approver_role=integration_world["roles"][Role.PROC_MGR],
        is_mandatory=True,
    )
    cc_policy = ApprovalPolicy.objects.create(
        name="Org CC Dept-First Policy",
        organization=integration_world["org"],
        department=integration_world["dept"],
        cost_center=integration_world["cc"],
        module=ApprovalPolicy.MODULE_PR,
        min_amount=Decimal("0.00"),
        is_active=True,
        status=ApprovalPolicy.STATUS_ACTIVE,
    )
    ApprovalStep.objects.create(
        policy=cc_policy,
        step_number=1,
        approver_role=integration_world["roles"][Role.DEPT_APPROVER],
        is_mandatory=True,
    )
    ApprovalStep.objects.create(
        policy=cc_policy,
        step_number=2,
        approver_role=integration_world["roles"][Role.PROC_MGR],
        is_mandatory=True,
    )

    pr, _ = _create_and_submit_pr(integration_world, "PR-INT-REM-01")
    Notification.objects.filter(recipient=integration_world["dept_approver"]).delete()
    Notification.objects.filter(recipient=integration_world["proc_mgr"]).delete()

    PurchaseRequisition.objects.filter(id=pr.id).update(
        updated_at=timezone.now() - datetime.timedelta(hours=30)
    )
    result = scan_overdue_approvals_and_escalate_service(reminder_hours=24, escalation_hours=72)
    assert result["reminders_sent"] >= 1
    assert Notification.objects.filter(
        recipient=integration_world["dept_approver"],
        target_url=f"/requisitions/{pr.id}/",
    ).exists()
    assert not Notification.objects.filter(
        recipient=integration_world["proc_mgr"],
        target_url=f"/requisitions/{pr.id}/",
    ).exists()


@pytest.mark.django_db
def test_api_po_amend_and_approve_reject_workflows(integration_world):
    """
    Verify /orders/{id}/amend/ & /purchase-orders/{id}/amend/ return 400 (not 403) on
    COMPLETED POs for authorized roles, and approve-amendment / reject-amendment succeed
    end-to-end on ISSUED POs.
    """
    exec_client = APIClient()
    exec_client.force_authenticate(user=integration_world["proc_exec"])
    mgr_client = APIClient()
    mgr_client.force_authenticate(user=integration_world["proc_mgr"])

    completed_po = PurchaseOrder.objects.create(
        po_number="PO-INT-COMP-AMEND",
        vendor=integration_world["vendor"],
        cost_center=integration_world["cc"],
        status=PurchaseOrder.STATUS_COMPLETED,
        subtotal=Decimal("500.00"),
        total_amount=Decimal("500.00"),
        created_by=integration_world["proc_exec"],
    )
    comp_res = exec_client.post(
        f"/api/v1/orders/{completed_po.id}/amend/",
        {"reason": "Attempt amend completed PO"},
        format="json",
    )
    assert comp_res.status_code == status.HTTP_400_BAD_REQUEST

    issued_po = PurchaseOrder.objects.create(
        po_number="PO-INT-ISS-AMEND",
        vendor=integration_world["vendor"],
        cost_center=integration_world["cc"],
        status=PurchaseOrder.STATUS_ISSUED,
        subtotal=Decimal("1000.00"),
        total_amount=Decimal("1000.00"),
        created_by=integration_world["proc_exec"],
    )
    po_line = POLine.objects.create(
        po=issued_po,
        item_description="Rack Mount UPS",
        quantity=Decimal("10.00"),
        unit_price=Decimal("100.00"),
        line_total=Decimal("1000.00"),
    )

    amend1 = exec_client.post(
        f"/api/v1/orders/{issued_po.id}/amend/",
        {
            "reason": "Increase quantity by 2 units",
            "lines": [
                {
                    "id": str(po_line.id),
                    "item_description": "Rack Mount UPS",
                    "quantity": "12.00",
                    "unit_price": "100.00",
                }
            ],
        },
        format="json",
    )
    assert amend1.status_code == status.HTTP_200_OK, amend1.data
    app1 = mgr_client.post(
        f"/api/v1/orders/{issued_po.id}/approve-amendment/",
        {"comments": "Approved qty amendment"},
        format="json",
    )
    assert app1.status_code == status.HTTP_200_OK, app1.data

    amend2 = exec_client.post(
        f"/api/v1/purchase-orders/{issued_po.id}/amend/",
        {
            "reason": "Price adjustment request",
            "lines": [
                {
                    "id": str(po_line.id),
                    "item_description": "Rack Mount UPS",
                    "quantity": "12.00",
                    "unit_price": "110.00",
                }
            ],
        },
        format="json",
    )
    assert amend2.status_code == status.HTTP_200_OK, amend2.data
    rej2 = mgr_client.post(
        f"/api/v1/purchase-orders/{issued_po.id}/reject-amendment/",
        {"reason": "Unit price increase rejected per rate card"},
        format="json",
    )
    assert rej2.status_code == status.HTTP_200_OK, rej2.data
