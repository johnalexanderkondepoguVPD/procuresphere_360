from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.budgets.models import Budget
from apps.orders.models import PurchaseOrder
from apps.orders.services import (
    approve_purchase_order_service,
    generate_purchase_order_service,
    issue_purchase_order_service,
    submit_purchase_order_for_approval_service,
)
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.vendors.models import Vendor, VendorCategory
from apps.vendors.services import register_vendor_service

ALL_ROLE_CODES = [
    Role.SUPER_ADMIN,
    Role.REQUESTER,
    Role.DEPT_APPROVER,
    Role.PROC_EXEC,
    Role.PROC_MGR,
    Role.FINANCE_AP,
    Role.STORES_RECEIVER,
    Role.LEGAL_MGR,
    Role.AUDITOR,
    Role.VENDOR_USER,
]


@pytest.fixture
def rbac_world(db, db_roles, settings, tmp_path):
    """Comprehensive single-tenant RBAC test world with all 10 roles and a second vendor."""
    settings.MEDIA_ROOT = str(tmp_path / "media")

    org = Organization.objects.create(name="RBAC Org Alpha", code="RBAC-A")
    org_b = Organization.objects.create(name="RBAC Org Beta", code="RBAC-B")
    dept = Department.objects.create(organization=org, name="Procurement", code="RBAC-PROC")
    dept_b = Department.objects.create(organization=org_b, name="Beta Ops", code="RBAC-BOPS")
    cc = CostCenter.objects.create(department=dept, code="RBAC-CC1", name="RBAC IT")
    cc_b = CostCenter.objects.create(department=dept_b, code="RBAC-CCB", name="RBAC Beta CC")

    today = timezone.now().date()
    period = FiscalPeriod.objects.create(
        organization=org,
        name="FY2026-RBAC",
        year=2026,
        period_number=1,
        start_date=today.replace(month=1, day=1),
        end_date=today.replace(month=12, day=31),
        is_closed=False,
    )
    budget = Budget.objects.create(
        cost_center=cc,
        fiscal_period=period,
        allocated_amount=Decimal("5000000.00"),
        committed_amount=Decimal("0.00"),
        actual_amount=Decimal("0.00"),
    )

    cat = VendorCategory.objects.create(name="IT Equipment", code="RBAC-ITCAT")

    def make_vendor(name, tin, v_status=Vendor.STATUS_ACTIVE, v_org=org):
        v = register_vendor_service(
            legal_name=name,
            tax_identification_number=tin,
            category=cat,
            email=f"{tin.lower()}@example.com",
            address="100 RBAC Blvd",
            organization=v_org,
        )
        upd = {"status": v_status}
        if v_status == Vendor.STATUS_ACTIVE:
            upd["is_event_eligible"] = True
            upd["event_eligibility_status"] = Vendor.ELIGIBILITY_ELIGIBLE
        Vendor.objects.filter(pk=v.pk).update(**upd)
        v.refresh_from_db()
        return v

    vendor_a = make_vendor("Alpha Supplies Ltd", "TIN-RBAC-A", Vendor.STATUS_ACTIVE, org)
    vendor_b = make_vendor("Beta Supplies Ltd", "TIN-RBAC-B", Vendor.STATUS_ACTIVE, org)
    vendor_draft = make_vendor("Draft Vendor Ltd", "TIN-RBAC-DR", Vendor.STATUS_DRAFT, org)

    users = {}
    for code in ALL_ROLE_CODES:
        kwargs = {
            "email": f"{code.lower()}@rbac.local",
            "password": "Password123!",
            "role": db_roles[code],
            "organization": None if code == Role.VENDOR_USER else org,
            "department": None if code == Role.VENDOR_USER else dept,
            "first_name": code,
            "last_name": "Tester",
        }
        if code == Role.VENDOR_USER:
            kwargs["vendor"] = vendor_a
        users[code] = User.objects.create_user(**kwargs)

    vendor_user_b = User.objects.create_user(
        email="vendor_b@rbac.local",
        password="Password123!",
        role=db_roles[Role.VENDOR_USER],
        vendor=vendor_b,
        first_name="Vendor",
        last_name="Beta",
    )
    exec_b = User.objects.create_user(
        email="exec_b@rbac.local",
        password="Password123!",
        role=db_roles[Role.PROC_EXEC],
        organization=org_b,
        department=dept_b,
    )

    return {
        "org": org,
        "org_b": org_b,
        "dept": dept,
        "cc": cc,
        "cc_b": cc_b,
        "period": period,
        "budget": budget,
        "category": cat,
        "vendor_a": vendor_a,
        "vendor_b": vendor_b,
        "vendor_draft": vendor_draft,
        "users": users,
        "vendor_user_b": vendor_user_b,
        "exec_b": exec_b,
    }


def make_client(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user=user)
    return client


def make_po(world, target_status=PurchaseOrder.STATUS_DRAFT):
    po = generate_purchase_order_service(
        vendor=world["vendor_a"],
        cost_center=world["cc"],
        line_items=[
            {
                "item_description": "Enterprise Server",
                "quantity": Decimal("5.00"),
                "unit_price": Decimal("1000.00"),
            }
        ],
        created_by_user=world["users"][Role.PROC_EXEC],
    )
    if target_status in (
        PurchaseOrder.STATUS_APPROVAL,
        PurchaseOrder.STATUS_APPROVED,
        PurchaseOrder.STATUS_ISSUED,
    ):
        po = submit_purchase_order_for_approval_service(
            po=po, actor=world["users"][Role.PROC_EXEC]
        )
    if target_status in (PurchaseOrder.STATUS_APPROVED, PurchaseOrder.STATUS_ISSUED):
        po = approve_purchase_order_service(
            po=po, approver=world["users"][Role.PROC_MGR], comments="Approved"
        )
    if target_status == PurchaseOrder.STATUS_ISSUED:
        po = issue_purchase_order_service(po=po, actor=world["users"][Role.PROC_EXEC])
    return po
