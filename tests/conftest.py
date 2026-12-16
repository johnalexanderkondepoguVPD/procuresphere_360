# ruff: noqa: E402
import sys
from pathlib import Path

# Ensure src/ is on Python path
SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import django.template.context
import pytest
from rest_framework.test import APIClient

from apps.accounts.models import Role, User

# Python 3.14 compatibility patch for Django 4.2 BaseContext.__copy__
_original_context_copy = django.template.context.BaseContext.__copy__


def _fixed_context_copy(self):
    try:
        return _original_context_copy(self)
    except AttributeError:
        duplicate = object.__new__(self.__class__)
        duplicate.__dict__.update(self.__dict__)
        duplicate.dicts = [d.copy() if isinstance(d, dict) else d for d in self.dicts]
        return duplicate


django.template.context.BaseContext.__copy__ = _fixed_context_copy


@pytest.fixture(autouse=True, scope="session")
def verify_isolated_test_database():
    """
    Safety gate: Ensure automated tests never connect to the production Supabase database.
    Allows both SQLite (local) and PostgreSQL (CI) backends; blocks only Supabase hosts.
    """
    from django.conf import settings

    db_config = settings.DATABASES["default"]
    host = str(db_config.get("HOST", ""))

    if "supabase" in host.lower():
        raise RuntimeError(
            f"SAFETY VIOLATION: Automated tests must never connect to Supabase! Host is '{host}'."
        )


@pytest.fixture(autouse=True, scope="session")
def pg_audit_immutable_flush_support():
    """
    Allows Django's TransactionTestCase flush() teardown on PostgreSQL test databases
    to clean all non-audit tables without violating audit/0005's BEFORE TRUNCATE trigger
    or weakening AuditLog immutability enforcement.
    """
    from django.db.backends.postgresql.operations import DatabaseOperations

    orig_execute_sql_flush = DatabaseOperations.execute_sql_flush

    def _safe_execute_sql_flush(self, sql_list):
        import re

        joined = " ".join(sql_list or [])
        db_name = str(self.connection.settings_dict.get("NAME", ""))
        is_test_db = "test" in db_name.lower()
        if not is_test_db or '"audit_auditlog"' not in joined:
            return orig_execute_sql_flush(self, sql_list)

        tables = []
        for stmt in sql_list:
            if stmt.lstrip().upper().startswith("TRUNCATE "):
                tables.extend(re.findall(r'"([^"]+)"', stmt))
        if "audit_auditlog" not in tables:
            return orig_execute_sql_flush(self, sql_list)

        from django.db import transaction

        with self.connection.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT c.conrelid::regclass::text AS src, c.confrelid::regclass::text AS dst
                FROM pg_constraint c
                JOIN pg_namespace n ON n.oid = c.connamespace
                WHERE c.contype = 'f' AND n.nspname = 'public'
                """)
            edges = cur.fetchall()

        adj = {}
        for src, dst in edges:
            adj.setdefault(src, set()).add(dst)

        ancestors = set()
        stack = ["audit_auditlog"]
        seen = {"audit_auditlog"}
        while stack:
            node = stack.pop()
            for dst in adj.get(node, ()):
                if dst not in seen:
                    seen.add(dst)
                    ancestors.add(dst)
                    stack.append(dst)

        table_set = set(tables)
        ancestors &= table_set
        truncatable = [t for t in tables if t != "audit_auditlog" and t not in ancestors]
        restart_clause = (
            " RESTART IDENTITY" if any("RESTART IDENTITY" in s for s in sql_list) else ""
        )

        with transaction.atomic(using=self.connection.alias):
            with self.connection.cursor() as cur:
                if truncatable:
                    quoted = ", ".join(self.quote_name(t) for t in truncatable)
                    cur.execute(f"TRUNCATE {quoted}{restart_clause};")
                # Detach actor FK via audit/0004's explicit ON DELETE SET NULL carve-out
                cur.execute("UPDATE audit_auditlog SET actor_id = NULL WHERE actor_id IS NOT NULL;")
                if ancestors:
                    cur.execute("SET CONSTRAINTS ALL DEFERRED;")
                    for tbl in sorted(ancestors):
                        cur.execute(f"DELETE FROM {self.quote_name(tbl)};")

    DatabaseOperations.execute_sql_flush = _safe_execute_sql_flush
    try:
        yield
    finally:
        DatabaseOperations.execute_sql_flush = orig_execute_sql_flush


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def db_roles(db):
    roles = {}
    for code, name in Role.ROLE_CHOICES:
        role = Role.objects.filter(code=code).first()
        if not role:
            try:
                role = Role.objects.create(code=code, name=name)
            except Exception:
                role = Role.objects.filter(code=code).first()
        roles[code] = role
    return roles


@pytest.fixture
def super_admin_user(db, db_roles):
    return User.objects.create_superuser(
        email="admin@procuresphere.local",
        password="SuperAdminPassword123!",
        first_name="Super",
        last_name="Admin",
        role=db_roles[Role.SUPER_ADMIN],
    )


@pytest.fixture
def requester_user(db, db_roles):
    return User.objects.create_user(
        email="requester@procuresphere.local",
        password="RequesterPassword123!",
        first_name="John",
        last_name="Requester",
        role=db_roles[Role.REQUESTER],
    )


@pytest.fixture
def procurement_world(db, db_roles, settings, tmp_path):
    """
    Procurement Executive scenario data: org/cost center, internal users for every relevant
    role, and vendors in each governance state. Uploaded files go to a temp MEDIA_ROOT.
    """
    from apps.organization.models import CostCenter, Department, Organization
    from apps.vendors.models import Vendor, VendorCategory
    from apps.vendors.services import register_vendor_service

    settings.MEDIA_ROOT = str(tmp_path / "media")

    org = Organization.objects.create(name="HPE Test Org", code="HPE-T")
    dept = Department.objects.create(name="Procurement", code="PROC-T", organization=org)
    cost_center = CostCenter.objects.create(name="IT", code="CC-T-01", department=dept)
    hardware = VendorCategory.objects.create(name="Hardware", code="CAT-HW")
    services_cat = VendorCategory.objects.create(name="Services", code="CAT-SVC")

    def user(email, role_code, **extra):
        return User.objects.create_user(
            email=email, password="Password123!", role=db_roles[role_code], **extra
        )

    def vendor(name, tin, status, category=hardware):
        v = register_vendor_service(
            legal_name=name,
            tax_identification_number=tin,
            category=category,
            email=f"{tin.lower()}@example.com",
            address="1 Test Street",
        )
        update_fields = {"status": status}
        if status == Vendor.STATUS_ACTIVE:
            update_fields["is_event_eligible"] = True
            update_fields["event_eligibility_status"] = Vendor.ELIGIBILITY_ELIGIBLE
        Vendor.objects.filter(pk=v.pk).update(**update_fields)
        v.refresh_from_db()
        return v

    world = {
        "cost_center": cost_center,
        "hardware": hardware,
        "services": services_cat,
        "exec": user("exec@test.local", Role.PROC_EXEC),
        "exec2": user("exec2@test.local", Role.PROC_EXEC),
        "mgr": user("mgr@test.local", Role.PROC_MGR),
        "finance": user("finance@test.local", Role.FINANCE_AP),
        "auditor": user("auditor@test.local", Role.AUDITOR),
        "requester": user("req@test.local", Role.REQUESTER),
        "stores": user("stores@test.local", Role.STORES_RECEIVER),
        "vendor_a": vendor("Alpha Hardware Ltd", "TIN-A", Vendor.STATUS_ACTIVE),
        "vendor_b": vendor("Beta Systems Inc", "TIN-B", Vendor.STATUS_ACTIVE),
        "vendor_c": vendor("Gamma Services LLC", "TIN-C", Vendor.STATUS_ACTIVE, services_cat),
        "vendor_hold": vendor("Held Vendor Co", "TIN-H", Vendor.STATUS_ON_HOLD),
        "vendor_susp": vendor("Suspended Vendor Co", "TIN-S", Vendor.STATUS_SUSPENDED),
        "vendor_draft": vendor("Draft Vendor Co", "TIN-D", Vendor.STATUS_DRAFT),
        "vendor_kyc": vendor("KYC Vendor Co", "TIN-K", Vendor.STATUS_KYC_REVIEW),
    }
    world["user_a"] = user("rep@alpha.test", Role.VENDOR_USER, vendor=world["vendor_a"])
    world["user_b"] = user("rep@beta.test", Role.VENDOR_USER, vendor=world["vendor_b"])
    world["user_c"] = user("rep@gamma.test", Role.VENDOR_USER, vendor=world["vendor_c"])
    return world
