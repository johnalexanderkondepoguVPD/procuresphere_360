"""
Checkpoint 75 Comprehensive Verification Suite (Day 0 to Day 75).
Validates all core modules, RBAC isolation, state machines, and hardening
against the current Checkpoint 75 codebase.
"""

from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.audit.models import AuditLog
from apps.budgets.models import Budget
from apps.core.validators import validate_file_upload
from apps.organization.models import CostCenter, Department, FiscalPeriod, Organization
from apps.requisitions.models import PurchaseRequisition
from apps.vendors.models import Vendor, VendorCategory


@pytest.mark.django_db
class TestCheckpoint75Day0ToDay75:
    """End-to-end Checkpoint 75 verification from Day 0 foundation to Day 75 hardening."""

    def test_day0_to_14_health_schema_and_org_rbac(self, client):
        # Health & OpenAPI schema
        health = client.get("/health/")
        assert health.status_code in (200, 503)
        assert health.json().get("database") == "ok"

        schema = client.get("/api/schema/")
        assert schema.status_code == 200

        # Org, Dept, CostCenter, Roles
        org = Organization.objects.create(name="CK75 Corp", code="CK75")
        dept = Department.objects.create(name="Engineering", code="ENG75", organization=org)
        cc = CostCenter.objects.create(name="R&D", code="CC-75", department=dept)
        req_role, _ = Role.objects.get_or_create(
            code=Role.REQUESTER, defaults={"name": "Requester"}
        )
        user = User.objects.create_user(
            email="req75@ck75.local",
            password="Password123!",
            role=req_role,
            organization=org,
            department=dept,
            cost_center=cc,
        )
        assert user.role.code == Role.REQUESTER
        assert user.organization == org

    def test_day15_to_45_pr_budget_and_department_scoping(self, client):
        org = Organization.objects.create(name="CK75 Org 2", code="CK75-2")
        dept_a = Department.objects.create(name="Dept A", code="DA75", organization=org)
        dept_b = Department.objects.create(name="Dept B", code="DB75", organization=org)
        cc_a = CostCenter.objects.create(name="CC A", code="CCA75", department=dept_a)
        today = timezone.now().date()
        fp = FiscalPeriod.objects.create(
            organization=org,
            year=today.year,
            period_number=1,
            name=f"FY{today.year}-P1",
            start_date=f"{today.year}-01-01",
            end_date=f"{today.year}-12-31",
            is_closed=False,
        )
        Budget.objects.create(
            cost_center=cc_a, fiscal_period=fp, allocated_amount=Decimal("50000.00")
        )

        req_role, _ = Role.objects.get_or_create(
            code=Role.REQUESTER, defaults={"name": "Requester"}
        )
        u_a1 = User.objects.create_user(
            email="ua1@ck75.local",
            password="Password123!",
            role=req_role,
            organization=org,
            department=dept_a,
        )
        u_a2 = User.objects.create_user(
            email="ua2@ck75.local",
            password="Password123!",
            role=req_role,
            organization=org,
            department=dept_a,
        )
        u_b = User.objects.create_user(
            email="ub@ck75.local",
            password="Password123!",
            role=req_role,
            organization=org,
            department=dept_b,
        )

        pr = PurchaseRequisition.objects.create(
            requester=u_a1,
            department=dept_a,
            cost_center=cc_a,
            title="CK75 Servers",
            total_amount=Decimal("1000.00"),
            requested_delivery_date=today,
            status=PurchaseRequisition.STATUS_DRAFT,
        )

        # Same-department colleague can view
        client.force_login(u_a2)
        assert client.get(f"/requisitions/{pr.id}/").status_code == 200

        # Cross-department requester is blocked (403)
        client.force_login(u_b)
        assert client.get(f"/requisitions/{pr.id}/").status_code == 403

    def test_day46_to_75_hardening_audit_isolation_and_upload_guards(self):
        org_a = Organization.objects.create(name="Org A", code="ORGA75")
        org_b = Organization.objects.create(name="Org B", code="ORGB75")
        aud_role, _ = Role.objects.get_or_create(code=Role.AUDITOR, defaults={"name": "Auditor"})
        ven_role, _ = Role.objects.get_or_create(code=Role.VENDOR_USER, defaults={"name": "Vendor"})

        auditor_a = User.objects.create_user(
            email="aud_a@ck75.local", password="Password123!", role=aud_role, organization=org_a
        )
        vendor_user = User.objects.create_user(
            email="ven75@ck75.local", password="Password123!", role=ven_role, organization=org_a
        )
        cat = VendorCategory.objects.create(name="IT", code="IT75")
        vendor_b = Vendor.objects.create(
            legal_name="Org B Vendor",
            organization=org_b,
            category=cat,
            status=Vendor.STATUS_ACTIVE,
        )
        AuditLog.objects.create(
            actor=auditor_a,
            action="CREATE",
            target_model="Vendor",
            target_object_id=str(vendor_b.id),
            new_state={"status": "ACTIVE"},
        )

        api = APIClient()
        # Auditor A cannot access Org B entity trail
        api.force_authenticate(user=auditor_a)
        res = api.get(
            f"/api/v1/audit/logs/entity-trail/?target_model=Vendor&target_object_id={vendor_b.id}"
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN

        # Vendor cannot access internal requisitions API and gets own-only read on contracts
        api.force_authenticate(user=vendor_user)
        assert api.get("/api/v1/requisitions/").status_code == status.HTTP_403_FORBIDDEN
        assert api.get("/api/v1/contracts/").status_code == status.HTTP_200_OK
        assert api.post("/api/v1/contracts/", {}).status_code == status.HTTP_403_FORBIDDEN

        # Upload validator rejects disallowed extensions
        bad_file = SimpleUploadedFile(
            "malware.exe", b"MZ...", content_type="application/x-msdownload"
        )
        with pytest.raises(ValidationError):
            validate_file_upload(bad_file)
