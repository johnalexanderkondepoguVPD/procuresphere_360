import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.invoices.models import InvoiceLine, MatchException, SupplierInvoice
from apps.notifications.models import Notification
from apps.orders.models import POLine, PurchaseOrder
from apps.organization.models import CostCenter, Department, Organization
from apps.sourcing.models import BidInvite, SourcingEvent, VendorBid
from apps.sourcing.services import approve_award_service
from apps.vendors.models import Vendor, VendorCategory

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def multi_org_invoice_env(db, db_roles):
    org_a = Organization.objects.create(name="Org Alpha Day90", code="ORG-A-D90")
    org_b = Organization.objects.create(name="Org Beta Day90", code="ORG-B-D90")
    dept_a = Department.objects.create(organization=org_a, name="Finance A", code="FIN-A-D90")
    dept_b = Department.objects.create(organization=org_b, name="Finance B", code="FIN-B-D90")
    cc_a = CostCenter.objects.create(department=dept_a, code="CC-A-D90", name="Cost Center A")
    cc_b = CostCenter.objects.create(department=dept_b, code="CC-B-D90", name="Cost Center B")
    cat = VendorCategory.objects.create(name="IT Equipment D90", code="CAT-D90-IT")

    vendor_a = Vendor.objects.create(
        legal_name="Alpha Supplies Ltd",
        vendor_number="VND-D90-A1",
        tax_identification_number="TIN-D90-A1",
        category=cat,
        organization=org_a,
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
    )
    po_a = PurchaseOrder.objects.create(
        po_number="PO-D90-A001",
        vendor=vendor_a,
        cost_center=cc_a,
        status=PurchaseOrder.STATUS_ISSUED,
        total_amount=Decimal("1000.00"),
    )
    po_line_a = POLine.objects.create(
        po=po_a,
        item_description="Enterprise Switch",
        quantity=Decimal("2.00"),
        unit_price=Decimal("500.00"),
        line_total=Decimal("1000.00"),
    )
    fin_a = User.objects.create_user(
        email="fin.a.d90@example.com",
        password="Password123!",
        role=db_roles[Role.FINANCE_AP],
        department=dept_a,
        organization=org_a,
    )
    fin_b = User.objects.create_user(
        email="fin.b.d90@example.com",
        password="Password123!",
        role=db_roles[Role.FINANCE_AP],
        department=dept_b,
        organization=org_b,
    )
    auditor_a = User.objects.create_user(
        email="auditor.a.d90@example.com",
        password="Password123!",
        role=db_roles[Role.AUDITOR],
        department=dept_a,
        organization=org_a,
    )

    today = timezone.now().date()
    inv_a = SupplierInvoice.objects.create(
        vendor=vendor_a,
        po=po_a,
        invoice_number="INV-D90-EXC-01",
        invoice_date=today,
        due_date=today + datetime.timedelta(days=30),
        status=SupplierInvoice.STATUS_EXCEPTION,
        subtotal=Decimal("1200.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("1200.00"),
    )
    InvoiceLine.objects.create(
        invoice=inv_a,
        po_line=po_line_a,
        item_description="Enterprise Switch",
        quantity=Decimal("2.00"),
        unit_price=Decimal("600.00"),
    )
    exc_a = MatchException.objects.create(
        invoice=inv_a,
        exception_type=MatchException.TYPE_PRICE_VARIANCE,
        status=MatchException.STATUS_OPEN,
        description="Unit price exceeds PO rate",
        variance_amount=Decimal("200.00"),
    )
    return {
        "org_a": org_a,
        "org_b": org_b,
        "cc_a": cc_a,
        "cc_b": cc_b,
        "cat": cat,
        "vendor_a": vendor_a,
        "po_a": po_a,
        "po_line_a": po_line_a,
        "fin_a": fin_a,
        "fin_b": fin_b,
        "auditor_a": auditor_a,
        "inv_a": inv_a,
        "exc_a": exc_a,
    }


@pytest.mark.django_db
def test_def_d90_001_cross_org_invoice_capture_blocked(multi_org_invoice_env):
    env = multi_org_invoice_env
    today = timezone.now().date()
    client = APIClient()
    client.force_authenticate(user=env["fin_b"])

    resp_custom = client.post(
        "/api/v1/invoices/create-invoice/",
        {
            "vendor_id": str(env["vendor_a"].id),
            "po_id": str(env["po_a"].id),
            "invoice_number": "INV-XORG-001",
            "invoice_date": today.isoformat(),
            "line_items": [
                {
                    "po_line_id": str(env["po_line_a"].id),
                    "description": "Enterprise Switch",
                    "quantity": "1.00",
                    "unit_price": "500.00",
                }
            ],
        },
        format="json",
    )
    assert resp_custom.status_code == status.HTTP_404_NOT_FOUND
    assert not SupplierInvoice.objects.filter(invoice_number="INV-XORG-001").exists()

    resp_rest = client.post(
        "/api/v1/invoices/",
        {
            "vendor": str(env["vendor_a"].id),
            "po": str(env["po_a"].id),
            "invoice_number": "INV-XORG-002",
            "invoice_date": today.isoformat(),
            "due_date": (today + datetime.timedelta(days=30)).isoformat(),
            "subtotal": "500.00",
            "tax_amount": "0.00",
            "total_amount": "500.00",
        },
        format="json",
    )
    assert resp_rest.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND)
    assert not SupplierInvoice.objects.filter(invoice_number="INV-XORG-002").exists()


@pytest.mark.django_db
def test_def_d90_002_cross_org_match_exception_isolation_and_resolve_blocked(
    multi_org_invoice_env,
):
    env = multi_org_invoice_env
    client = APIClient()
    client.force_authenticate(user=env["fin_b"])

    resp_list = client.get("/api/v1/invoices/exceptions/")
    assert resp_list.status_code == status.HTTP_200_OK
    results = resp_list.data.get("results", resp_list.data)
    assert all(item["id"] != str(env["exc_a"].id) for item in results)

    resp_detail = client.get(f"/api/v1/invoices/exceptions/{env['exc_a'].id}/")
    assert resp_detail.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)

    resp_resolve = client.post(
        f"/api/v1/invoices/exceptions/{env['exc_a'].id}/resolve/",
        {"action": "RESOLVE", "resolution_notes": "Cross-org hijack attempt"},
        format="json",
    )
    assert resp_resolve.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
    env["exc_a"].refresh_from_db()
    env["inv_a"].refresh_from_db()
    assert env["exc_a"].status == MatchException.STATUS_OPEN
    assert env["inv_a"].status == SupplierInvoice.STATUS_EXCEPTION


@pytest.mark.django_db
def test_def_d90_003_and_005_match_exception_delete_and_patch_blocked(multi_org_invoice_env):
    env = multi_org_invoice_env
    client = APIClient()
    client.force_authenticate(user=env["fin_a"])

    resp_patch = client.patch(
        f"/api/v1/invoices/exceptions/{env['exc_a'].id}/",
        {"status": MatchException.STATUS_RESOLVED, "resolution_notes": "Bypass"},
        format="json",
    )
    assert resp_patch.status_code == status.HTTP_200_OK
    env["exc_a"].refresh_from_db()
    assert env["exc_a"].status == MatchException.STATUS_OPEN
    assert env["exc_a"].resolved_by is None
    assert env["exc_a"].resolution_notes == ""

    resp_put = client.put(
        f"/api/v1/invoices/exceptions/{env['exc_a'].id}/",
        {"status": MatchException.STATUS_RESOLVED},
        format="json",
    )
    assert resp_put.status_code == status.HTTP_400_BAD_REQUEST
    env["exc_a"].refresh_from_db()
    assert env["exc_a"].status == MatchException.STATUS_OPEN

    # Cross-org finance user cannot delete another org's exception
    client_b = APIClient()
    client_b.force_authenticate(user=env["fin_b"])
    resp_del_cross = client_b.delete(f"/api/v1/invoices/exceptions/{env['exc_a'].id}/")
    assert resp_del_cross.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
    assert MatchException.objects.filter(pk=env["exc_a"].pk).exists()

    # Owning org FINANCE_AP can delete exception (TC-INV-019-P / TC-INV-039-P parity)
    resp_del = client.delete(f"/api/v1/invoices/exceptions/{env['exc_a'].id}/")
    assert resp_del.status_code == status.HTTP_204_NO_CONTENT
    assert not MatchException.objects.filter(pk=env["exc_a"].pk).exists()


@pytest.mark.django_db
def test_def_d90_004_captured_and_disputed_invoices_cannot_be_hard_deleted(multi_org_invoice_env):
    env = multi_org_invoice_env
    client = APIClient()
    client.force_authenticate(user=env["fin_a"])

    resp_del = client.delete(f"/api/v1/invoices/{env['inv_a'].id}/")
    assert resp_del.status_code == status.HTTP_400_BAD_REQUEST
    assert SupplierInvoice.objects.filter(pk=env["inv_a"].pk).exists()
    assert MatchException.objects.filter(pk=env["exc_a"].pk).exists()

    today = timezone.now().date()
    inv_recv = SupplierInvoice.objects.create(
        vendor=env["vendor_a"],
        po=env["po_a"],
        invoice_number="INV-D90-RECV-01",
        invoice_date=today,
        due_date=today + datetime.timedelta(days=30),
        status=SupplierInvoice.STATUS_RECEIVED,
        subtotal=Decimal("500.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("500.00"),
    )
    resp_del_recv = client.delete(f"/api/v1/invoices/{inv_recv.id}/")
    assert resp_del_recv.status_code == status.HTTP_400_BAD_REQUEST
    assert SupplierInvoice.objects.filter(pk=inv_recv.pk).exists()


@pytest.mark.django_db
def test_def_d90_014_approve_award_notifies_losing_vendors_without_error(
    multi_org_invoice_env, db_roles
):
    env = multi_org_invoice_env
    winner = env["vendor_a"]
    loser = Vendor.objects.create(
        legal_name="Loser Vendor Ltd",
        vendor_number="VND-D90-L1",
        tax_identification_number="TIN-D90-L1",
        category=env["cat"],
        organization=env["org_a"],
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
    )
    winner_user = User.objects.create_user(
        email="win.d90@example.com",
        password="Password123!",
        role=db_roles[Role.VENDOR_USER],
        vendor=winner,
        organization=env["org_a"],
    )
    loser_user = User.objects.create_user(
        email="lose.d90@example.com",
        password="Password123!",
        role=db_roles[Role.VENDOR_USER],
        vendor=loser,
        organization=env["org_a"],
    )
    proc_exec = User.objects.create_user(
        email="pe.d90@example.com",
        password="Password123!",
        role=db_roles[Role.PROC_EXEC],
        organization=env["org_a"],
    )
    proc_mgr = User.objects.create_user(
        email="pm.d90@example.com",
        password="Password123!",
        role=db_roles[Role.PROC_MGR],
        organization=env["org_a"],
    )
    now = timezone.now()
    event = SourcingEvent.objects.create(
        event_number="RFQ-D90-001",
        title="Switch Procurement",
        event_type=SourcingEvent.TYPE_RFQ,
        status=SourcingEvent.STATUS_AWARD_APPROVAL,
        bid_start_date=now - datetime.timedelta(days=5),
        bid_end_date=now - datetime.timedelta(days=1),
        created_by=proc_exec,
    )
    BidInvite.objects.create(event=event, vendor=winner)
    BidInvite.objects.create(event=event, vendor=loser)
    win_bid = VendorBid.objects.create(
        event=event,
        vendor=winner,
        bid_number="BID-D90-001",
        status=VendorBid.STATUS_SUBMITTED,
        total_bid_amount=Decimal("900.00"),
        submitted_at=now - datetime.timedelta(days=2),
    )
    VendorBid.objects.create(
        event=event,
        vendor=loser,
        bid_number="BID-D90-002",
        status=VendorBid.STATUS_SUBMITTED,
        total_bid_amount=Decimal("1100.00"),
        submitted_at=now - datetime.timedelta(days=2),
    )
    from apps.sourcing.models import AwardDecision

    AwardDecision.objects.create(
        event=event,
        winning_bid=win_bid,
        status=AwardDecision.STATUS_PENDING,
        recommended_by=proc_exec,
        award_reason="Lowest compliant bid",
    )

    decision = approve_award_service(
        event=event, approver=proc_mgr, comments="Approved by procurement board"
    )
    assert decision.status == AwardDecision.STATUS_APPROVED
    assert Notification.objects.filter(
        recipient=winner_user, notification_type=Notification.TYPE_APPROVAL_REQUIRED
    ).exists()
    assert Notification.objects.filter(
        recipient=loser_user, notification_type=Notification.TYPE_SYSTEM_ALERT
    ).exists()


def test_def_d90_007_008_010_011_release_and_db_hardening_artifacts():
    gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "!.env.example" in gitignore_text
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for required_key in (
        "DJANGO_SECRET_KEY=",
        "DATABASE_URL=",
        "REDIS_URL=",
        "BREVO_WEBHOOK_SECRET=",
    ):
        assert required_key in env_example
    assert "supabase" not in env_example.lower()
    assert "xkeysib-" not in env_example.lower()

    lock_text = (REPO_ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert "fastapi" not in lock_text.lower()
    assert "flask" not in lock_text.lower()
    assert "firebase_admin" not in lock_text.lower()
    assert "numpy" not in lock_text.lower()
    assert "Django==4.2." in lock_text

    for compose_name in ("docker-compose.yml", "docker-compose.prod.yml"):
        compose_text = (REPO_ROOT / compose_name).read_text(encoding="utf-8")
        assert "condition: service_healthy" in compose_text
        assert "restart: unless-stopped" in compose_text
        assert "web:\n" in compose_text and "healthcheck:" in compose_text

    loader = MigrationLoader(None, ignore_no_migrations=True)
    assert ("audit", "0005_auditlog_truncate_trigger") in loader.disk_migrations
    assert ("notifications", "0007_alter_notification_notification_type") in loader.disk_migrations
    trig_source = (
        REPO_ROOT / "src" / "apps" / "audit" / "migrations" / "0005_auditlog_truncate_trigger.py"
    ).read_text(encoding="utf-8")
    assert "BEFORE TRUNCATE ON audit_auditlog" in trig_source
    assert "REVOKE TRUNCATE ON TABLE audit_auditlog" in trig_source


@pytest.mark.django_db
def test_def_d90_011_auditlog_truncate_prohibited_at_runtime():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL BEFORE TRUNCATE trigger verification requires PostgreSQL backend.")

    with pytest.raises(Exception) as exc_info:
        with connection.cursor() as cur:
            cur.execute("TRUNCATE TABLE audit_auditlog;")
    msg = str(exc_info.value).lower()
    assert "truncate" in msg or "permission denied" in msg or "immutable" in msg


@pytest.mark.django_db
def test_def_d90_017_audit_dashboard_summary_within_query_budget(multi_org_invoice_env):
    client = APIClient()
    client.force_authenticate(user=multi_org_invoice_env["auditor_a"])

    with CaptureQueriesContext(connection) as ctx:
        res = client.get("/api/v1/audit/dashboard-summary/")
    assert res.status_code == status.HTTP_200_OK
    assert (
        len(ctx.captured_queries) <= 30
    ), f"Audit dashboard summary used {len(ctx.captured_queries)} queries (>30)"
