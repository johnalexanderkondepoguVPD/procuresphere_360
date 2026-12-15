import ast
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from axes.checks import axes_lockout_params_check
from axes.models import AccessAttempt
from django.conf import settings
from django.core.management import call_command
from django.db.migrations.loader import MigrationLoader
from django.test import Client, RequestFactory
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.axes_utils import get_axes_client_ip
from apps.accounts.models import Role, User

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_all_migrations_load_and_use_django42_check_constraint_syntax():
    loader = MigrationLoader(None, ignore_no_migrations=True)
    assert (
        "requisitions",
        "0004_prline_prline_quantity_gt_zero_and_more",
    ) in loader.disk_migrations
    assert (
        "requisitions",
        "0005_alter_prline_estimated_unit_price_and_more",
    ) in loader.disk_migrations
    assert (
        "budgets",
        "0002_budget_budget_allocated_non_negative_and_more",
    ) in loader.disk_migrations
    assert ("contracts", "0004_contract_contract_end_after_start") in loader.disk_migrations

    migration_files = (REPO_ROOT / "src" / "apps").glob("*/migrations/*.py")
    for migration_file in migration_files:
        tree = ast.parse(
            migration_file.read_text(encoding="utf-8-sig"), filename=str(migration_file)
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                is_check_constraint = (
                    isinstance(func, ast.Attribute) and func.attr == "CheckConstraint"
                ) or (isinstance(func, ast.Name) and func.id == "CheckConstraint")
                if is_check_constraint:
                    kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                    assert (
                        "condition" not in kw_names
                    ), f"{migration_file} passes Django 5.1+ 'condition=' directly to CheckConstraint"


@pytest.mark.django_db
def test_makemigrations_check_dry_run_clean():
    call_command("makemigrations", check=True, dry_run=True, verbosity=0)


def test_existing_database_upgrade_preserves_data_and_enforces_constraints(tmp_path):
    db_path = tmp_path / "upgrade_check.sqlite3"
    script = """
import os, sys
from datetime import date
from decimal import Decimal
from pathlib import Path

repo_root = Path(sys.argv[1])
db_path = Path(sys.argv[2])
sys.path.insert(0, str(repo_root / "src"))
os.environ["PROCURESPHERE_TESTING"] = "1"
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.test"

import django
django.setup()
from django.conf import settings
from django.db import IntegrityError, connection
from django.db.migrations.executor import MigrationExecutor

settings.DATABASES["default"]["NAME"] = str(db_path)
connection.close()
connection.settings_dict["NAME"] = str(db_path)

executor = MigrationExecutor(connection)
pre_targets = [
    ("accounts", "0011_merge_accounts_migrations"),
    ("organization", "0005_organization_compliance_auditor_and_more"),
    ("vendors", "0016_alter_vendor_options_and_more"),
    ("requisitions", "0003_prattachment_add_uploaded_by_file_size"),
    ("budgets", "0001_initial"),
    ("contracts", "0003_alter_contractalert_alert_type"),
]
executor.migrate(pre_targets)

pre_state = executor.loader.project_state(pre_targets)
apps = pre_state.apps
Organization = apps.get_model("organization", "Organization")
Department = apps.get_model("organization", "Department")
CostCenter = apps.get_model("organization", "CostCenter")
FiscalPeriod = apps.get_model("organization", "FiscalPeriod")
RoleModel = apps.get_model("accounts", "Role")
UserModel = apps.get_model("accounts", "User")
VendorCategory = apps.get_model("vendors", "VendorCategory")
Vendor = apps.get_model("vendors", "Vendor")
PurchaseRequisition = apps.get_model("requisitions", "PurchaseRequisition")
PRLine = apps.get_model("requisitions", "PRLine")
Budget = apps.get_model("budgets", "Budget")
Contract = apps.get_model("contracts", "Contract")

org = Organization.objects.create(name="Upgrade Org", code="UPG-01")
dept = Department.objects.create(organization=org, name="Procurement", code="PROC-01")
cc = CostCenter.objects.create(department=dept, name="Ops", code="CC-UPG-01")
fp = FiscalPeriod.objects.create(
    organization=org,
    year=2026,
    period_number=1,
    name="FY2026-P1",
    start_date=date(2026, 1, 1),
    end_date=date(2026, 12, 31),
)
role = RoleModel.objects.create(code="REQUESTER", name="Requester")
user = UserModel.objects.create(
    email="upgrade-user@example.com",
    username="upgrade-user@example.com",
    password="hashed-password",
    role=role,
    organization=org,
)
cat = VendorCategory.objects.create(name="IT", code="CAT-IT")
vendor = Vendor.objects.create(
    legal_name="Upgrade Vendor",
    vendor_number="VND-UPG-0001",
    tax_identification_number="TIN-UPG-01",
    category=cat,
    organization=org,
    status="ACTIVE",
)
pr = PurchaseRequisition.objects.create(
    pr_number="PR-UPG-0001",
    title="Laptops",
    justification="Upgrade test",
    requester=user,
    department=dept,
    cost_center=cc,
    total_amount=Decimal("500.00"),
    requested_delivery_date=date(2026, 6, 1),
)
pr_line = PRLine.objects.create(
    requisition=pr,
    item_description="Laptop",
    quantity=Decimal("2.00"),
    estimated_unit_price=Decimal("250.00"),
    estimated_total=Decimal("500.00"),
)
budget = Budget.objects.create(
    cost_center=cc,
    fiscal_period=fp,
    allocated_amount=Decimal("5000.00"),
    reserved_amount=Decimal("0.00"),
    committed_amount=Decimal("0.00"),
    actual_amount=Decimal("0.00"),
)
contract = Contract.objects.create(
    contract_number="CON-UPG-0001",
    title="Annual Supply",
    vendor=vendor,
    start_date=date(2026, 1, 1),
    end_date=date(2026, 12, 31),
    contract_value=Decimal("10000.00"),
    contract_owner=user,
)

executor = MigrationExecutor(connection)
targets = executor.loader.graph.leaf_nodes()
executor.migrate(targets)

post_apps = executor.loader.project_state(targets).apps
PostPRLine = post_apps.get_model("requisitions", "PRLine")
PostBudget = post_apps.get_model("budgets", "Budget")
PostContract = post_apps.get_model("contracts", "Contract")

assert PostPRLine.objects.filter(pk=pr_line.pk).exists()
assert PostBudget.objects.filter(pk=budget.pk).exists()
assert PostContract.objects.filter(pk=contract.pk).exists()

for bad_fn in (
    lambda: PostPRLine.objects.create(
        requisition_id=pr.pk,
        item_description="Invalid zero qty",
        quantity=Decimal("0.00"),
        estimated_unit_price=Decimal("10.00"),
        estimated_total=Decimal("0.00"),
    ),
    lambda: PostBudget.objects.filter(pk=budget.pk).update(allocated_amount=Decimal("-1.00")),
    lambda: PostContract.objects.create(
        contract_number="CON-BAD-0001",
        title="Invalid Dates",
        vendor_id=vendor.pk,
        start_date=date(2026, 12, 31),
        end_date=date(2026, 1, 1),
        contract_value=Decimal("100.00"),
        contract_owner_id=user.pk,
    ),
):
    raised = False
    try:
        bad_fn()
    except IntegrityError:
        raised = True
    assert raised, "Expected IntegrityError from post-upgrade CheckConstraint"
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(REPO_ROOT), str(db_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_axes_system_check_passes_without_w006():
    warnings = axes_lockout_params_check(None)
    assert warnings == []
    assert ["username", "ip_address"] in settings.AXES_LOCKOUT_PARAMETERS


@pytest.mark.django_db
def test_axes_composite_lockout_isolates_users_and_legitimate_ips(db_roles):
    AccessAttempt.objects.all().delete()
    victim = User.objects.create_user(
        email="victim.axes@hpe.com",
        password="Password123!",
        role=db_roles[Role.REQUESTER],
    )
    colleague = User.objects.create_user(
        email="colleague.axes@hpe.com",
        password="Password123!",
        role=db_roles[Role.REQUESTER],
    )

    attacker_ip = "203.0.113.10"
    legitimate_ip = "198.51.100.25"
    api = APIClient()

    for _ in range(5):
        res = api.post(
            "/api/v1/auth/login/",
            {"email": victim.email, "password": "WrongPassword!"},
            format="json",
            HTTP_X_FORWARDED_FOR=f"{attacker_ip}, 10.0.0.1",
        )
        assert res.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    # Victim is locked out from attacker IP even with correct password or uppercase email
    locked_res = api.post(
        "/api/v1/auth/login/",
        {"email": victim.email.upper(), "password": "Password123!"},
        format="json",
        HTTP_X_FORWARDED_FOR=f"{attacker_ip}, 10.0.0.1",
    )
    assert locked_res.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert locked_res.json()["error"]["code"] == "ACCOUNT_LOCKED"

    # Colleague behind the same shared NAT/proxy IP is NOT locked out
    colleague_res = api.post(
        "/api/v1/auth/login/",
        {"email": colleague.email, "password": "Password123!"},
        format="json",
        HTTP_X_FORWARDED_FOR=f"{attacker_ip}, 10.0.0.1",
    )
    assert colleague_res.status_code == status.HTTP_200_OK

    # Victim logging in from their own legitimate IP is NOT locked out
    legit_ip_res = api.post(
        "/api/v1/auth/login/",
        {"email": victim.email, "password": "Password123!"},
        format="json",
        HTTP_X_FORWARDED_FOR=f"{legitimate_ip}, 10.0.0.1",
    )
    assert legit_ip_res.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_axes_portal_form_lockout_and_shared_ip_isolation(db_roles):
    AccessAttempt.objects.all().delete()
    user_a = User.objects.create_user(
        email="portal.a@hpe.com",
        password="Password123!",
        role=db_roles[Role.REQUESTER],
    )
    user_b = User.objects.create_user(
        email="portal.b@hpe.com",
        password="Password123!",
        role=db_roles[Role.REQUESTER],
    )

    client = Client()
    shared_ip = "203.0.113.55"
    for _ in range(5):
        client.post(
            "/login/",
            {"email": user_a.email, "password": "WrongPassword!"},
            HTTP_X_FORWARDED_FOR=shared_ip,
        )

    locked = client.post(
        "/login/",
        {"email": user_a.email, "password": "Password123!"},
        HTTP_X_FORWARDED_FOR=shared_ip,
    )
    assert locked.status_code == 429
    assert "_auth_user_id" not in client.session

    other_client = Client()
    ok = other_client.post(
        "/login/",
        {"email": user_b.email, "password": "Password123!"},
        HTTP_X_FORWARDED_FOR=shared_ip,
    )
    assert ok.status_code == 302


def test_get_axes_client_ip_ignores_empty_xff_segment():
    rf = RequestFactory()
    req = rf.post("/login/", HTTP_X_FORWARDED_FOR=" , 10.0.0.1", REMOTE_ADDR="192.0.2.5")
    assert get_axes_client_ip(req) == "192.0.2.5"
    assert get_axes_client_ip(SimpleNamespace(META={})) is None


def test_render_python_version_pin_compatible_with_django_42():
    python_version_file = REPO_ROOT / ".python-version"
    assert python_version_file.is_file()
    pinned = python_version_file.read_text(encoding="utf-8").strip()
    assert pinned.startswith(("3.11", "3.12"))
