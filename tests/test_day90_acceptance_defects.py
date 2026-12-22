import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone
from rest_framework import status

from apps.accounts.models import Role, User
from apps.audit.models import AuditLog
from apps.audit.services import create_audit_log_service
from apps.contracts.models import Contract, ContractAlert, ContractMilestone
from apps.contracts.services import (
    activate_contract_service,
    approve_business_service,
    approve_legal_review_service,
    create_contract_service,
    submit_for_legal_review_service,
)
from apps.notifications.models import Notification
from apps.sourcing.models import AwardDecision, BidInvite, SourcingEvent, VendorBid
from apps.sourcing.selectors import get_all_sourcing_events, get_sealed_vendor_bids
from apps.sourcing.services import (
    advance_to_commercial_review_service,
    approve_award_service,
    create_sourcing_event_service,
    publish_sourcing_event_service,
    recommend_award_service,
    record_commercial_evaluation_service,
    record_technical_evaluation_service,
)
from apps.vendors.models import Vendor, VendorCategory, VendorDocument
from apps.vendors.selectors import get_vendor_kyc_summary
from apps.vendors.services import (
    approve_vendor_service,
    register_vendor_service,
    upload_vendor_document_service,
    verify_vendor_document_decision_service,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
VALID_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<<>>\n%%EOF\n"


@pytest.mark.django_db
def test_def_d90d_001_scheduled_scan_command_and_render_config(db_roles):
    """
    DEF-D90D-001 (TC-DEMO-06-13-P / 14-P / 15-P):
    - CELERY_BEAT_SCHEDULE contract alert scan interval <= 60s.
    - render.yaml declares web + celery worker + celery beat services without hardcoded secrets.
    - entrypoint.sh starts run_scheduled_scans in standalone web mode unless disabled.
    - `manage.py run_scheduled_scans --once` triggers ContractAlert + Notifications on active contract.
    """
    schedule_cfg = settings.CELERY_BEAT_SCHEDULE["scan-contract-expirations-and-milestones"]
    assert float(schedule_cfg["schedule"]) <= 60.0

    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "celery -A config worker" in render_yaml
    assert "celery -A config beat" in render_yaml
    assert "ENABLE_WEB_SCHEDULER" in render_yaml
    assert 'value: "true"' in render_yaml

    entrypoint = (REPO_ROOT / "scripts" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "run_scheduled_scans" in entrypoint
    assert "ENABLE_WEB_SCHEDULER" in entrypoint

    cat = VendorCategory.objects.create(name="D90D Cloud", code="D90D-CLD")
    legal_user = User.objects.create_user(
        email="d90d.legal@test.local", password="Password123!", role=db_roles[Role.LEGAL_MGR]
    )
    proc_mgr = User.objects.create_user(
        email="d90d.procmgr@test.local", password="Password123!", role=db_roles[Role.PROC_MGR]
    )
    vendor = Vendor.objects.create(
        legal_name="Day90 Cloud Vendor",
        tax_identification_number="TIN-D90D-C1",
        email="cloudvendor@test.local",
        address="10 Cloud Way",
        category=cat,
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
        event_eligibility_status=Vendor.ELIGIBILITY_ELIGIBLE,
    )

    today = timezone.localdate()
    contract = create_contract_service(
        title="Day 90 Celery Scan Verification Contract",
        vendor=vendor,
        contract_value=Decimal("75000.00"),
        start_date=today - datetime.timedelta(days=350),
        end_date=today + datetime.timedelta(days=10),
        renewal_notice_days=30,
        contract_owner=legal_user,
    )
    ContractMilestone.objects.create(
        contract=contract,
        title="Upcoming Annual SLA Audit",
        due_date=today + datetime.timedelta(days=3),
        amount=Decimal("5000.00"),
    )
    submit_for_legal_review_service(contract=contract, user=legal_user)
    approve_legal_review_service(contract=contract, user=legal_user)
    approve_business_service(contract=contract, user=proc_mgr)

    call_command("run_scheduled_scans", "--once")

    contract.refresh_from_db()
    assert contract.status == Contract.STATUS_RENEWAL_DUE
    assert ContractAlert.objects.filter(
        contract=contract, alert_type=ContractAlert.ALERT_RENEWAL
    ).exists()
    assert ContractAlert.objects.filter(
        contract=contract, alert_type=ContractAlert.ALERT_MILESTONE
    ).exists()
    assert Notification.objects.filter(
        recipient=legal_user, target_url=f"/contracts/{contract.id}/"
    ).exists()

    # Running a second cycle remains idempotent
    before_count = ContractAlert.objects.filter(contract=contract).count()
    call_command("run_scheduled_scans", "--once")
    assert ContractAlert.objects.filter(contract=contract).count() == before_count


@pytest.mark.django_db
def test_def_d90d_002_approve_award_transitions_winning_and_losing_bid_statuses(procurement_world):
    """
    DEF-D90D-002 (TC-DEMO-03-24-P):
    Approving an award updates winning bid -> AWARDED and non-winning SUBMITTED/AMENDED bids -> NOT_AWARDED,
    while keeping all post-submission bids visible to evaluators and counted on the event.
    """
    now = timezone.now()
    event = create_sourcing_event_service(
        title="Award Bid Status Transition RFQ",
        event_type=SourcingEvent.TYPE_RFQ,
        description="Award bid status transition verification",
        bid_start_date=now - datetime.timedelta(days=2),
        bid_end_date=now + datetime.timedelta(days=2),
        created_by_user=procurement_world["exec"],
    )
    BidInvite.objects.create(event=event, vendor=procurement_world["vendor_a"])
    BidInvite.objects.create(event=event, vendor=procurement_world["vendor_b"])
    BidInvite.objects.create(event=event, vendor=procurement_world["vendor_c"])
    publish_sourcing_event_service(event=event, user=procurement_world["exec"])

    bid_win = VendorBid.objects.create(
        event=event,
        vendor=procurement_world["vendor_a"],
        bid_number="BID-WIN-001",
        status=VendorBid.STATUS_SUBMITTED,
        total_bid_amount=Decimal("10000.00"),
        submitted_at=now - datetime.timedelta(days=1),
    )
    bid_lose_sub = VendorBid.objects.create(
        event=event,
        vendor=procurement_world["vendor_b"],
        bid_number="BID-LOSE-002",
        status=VendorBid.STATUS_SUBMITTED,
        total_bid_amount=Decimal("12500.00"),
        submitted_at=now - datetime.timedelta(days=1),
    )
    bid_lose_amended = VendorBid.objects.create(
        event=event,
        vendor=procurement_world["vendor_c"],
        bid_number="BID-LOSE-003",
        status=VendorBid.STATUS_AMENDED,
        total_bid_amount=Decimal("13000.00"),
        submitted_at=now - datetime.timedelta(days=1),
    )

    SourcingEvent.objects.filter(pk=event.pk).update(
        status=SourcingEvent.STATUS_TECHNICAL_REVIEW,
        bid_end_date=now - datetime.timedelta(hours=1),
    )
    event.refresh_from_db()

    for bid_obj, tech_score in (
        (bid_win, Decimal("92.00")),
        (bid_lose_sub, Decimal("78.00")),
        (bid_lose_amended, Decimal("74.00")),
    ):
        record_technical_evaluation_service(
            event=event,
            bid=bid_obj,
            evaluator=procurement_world["exec"],
            score=tech_score,
            comments="Technical review completed.",
        )
    advance_to_commercial_review_service(event=event, user=procurement_world["exec"])
    for bid_obj, comm_score in (
        (bid_win, Decimal("95.00")),
        (bid_lose_sub, Decimal("80.00")),
        (bid_lose_amended, Decimal("76.00")),
    ):
        record_commercial_evaluation_service(
            event=event,
            bid=bid_obj,
            evaluator=procurement_world["exec"],
            score=comm_score,
            comments="Commercial review completed.",
        )
    decision = recommend_award_service(
        event=event,
        winning_bid=bid_win,
        recommended_by=procurement_world["exec"],
        award_reason="Best evaluated value.",
    )
    assert decision.status == AwardDecision.STATUS_PENDING

    approve_award_service(
        event=event,
        approver=procurement_world["mgr"],
        comments="Approved.",
    )

    bid_win.refresh_from_db()
    bid_lose_sub.refresh_from_db()
    bid_lose_amended.refresh_from_db()
    assert bid_win.status == VendorBid.STATUS_AWARDED
    assert bid_lose_sub.status == VendorBid.STATUS_NOT_AWARDED
    assert bid_lose_amended.status == VendorBid.STATUS_NOT_AWARDED

    visible_bids = list(get_sealed_vendor_bids(event, procurement_world["exec"]))
    assert {b.id for b in visible_bids} == {bid_win.id, bid_lose_sub.id, bid_lose_amended.id}

    annotated_event = get_all_sourcing_events().get(pk=event.pk)
    assert annotated_event.submitted_bid_count == 3


@pytest.mark.django_db
def test_def_d90d_003_audit_log_persists_and_exposes_actor_role(api_client, db_roles):
    """
    DEF-D90D-003 (TC-DEMO-01-14-P):
    - AuditLog persists actor_role as a column on creation and survives actor deletion.
    - /api/v1/vendors/{id}/history/ and /api/v1/audit/logs/ expose `actor_role`.
    """
    cat = VendorCategory.objects.create(name="D90D Hardware", code="D90D-HW")
    proc_exec = User.objects.create_user(
        email="d90d.exec@test.local",
        password="Password123!",
        role=db_roles[Role.PROC_EXEC],
    )
    auditor = User.objects.create_user(
        email="d90d.auditor@test.local",
        password="Password123!",
        role=db_roles[Role.AUDITOR],
    )
    vendor = register_vendor_service(
        legal_name="Audit Role Vendor Pvt Ltd",
        tax_identification_number="TIN-D90D-AUD1",
        category=cat,
        email="auditvendor@test.local",
        address="42 Audit St",
        created_by_user=proc_exec,
    )

    log_entry = AuditLog.objects.filter(
        target_model="Vendor", target_object_id=str(vendor.id)
    ).first()
    assert log_entry is not None
    assert log_entry.actor_role == Role.PROC_EXEC

    sys_log = create_audit_log_service(
        actor=None,
        action=AuditLog.ACTION_CREATE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        new_state={"status": "SYSTEM_EVENT"},
    )
    assert sys_log.actor_role == "SYSTEM"

    # API exposure on /api/v1/vendors/{id}/history/
    api_client.force_authenticate(user=auditor)
    hist_res = api_client.get(f"/api/v1/vendors/{vendor.id}/history/")
    assert hist_res.status_code == status.HTTP_200_OK
    roles_in_hist = {item["actor_role"] for item in hist_res.data}
    assert Role.PROC_EXEC in roles_in_hist
    assert "SYSTEM" in roles_in_hist

    # API exposure on /api/v1/audit/logs/ and detail
    logs_res = api_client.get("/api/v1/audit/logs/")
    assert logs_res.status_code == status.HTTP_200_OK
    results = logs_res.data.get("results", logs_res.data)
    matching = [row for row in results if str(row["id"]) == str(log_entry.id)]
    assert matching
    assert matching[0]["actor_role"] == Role.PROC_EXEC

    detail_res = api_client.get(f"/api/v1/audit/logs/{log_entry.id}/")
    assert detail_res.status_code == status.HTTP_200_OK
    assert detail_res.data["actor_role"] == Role.PROC_EXEC

    # Persisted snapshot remains intact even when an actor user is deleted
    temp_actor = User.objects.create_user(
        email="d90d.temp.mgr@test.local",
        password="Password123!",
        role=db_roles[Role.PROC_MGR],
    )
    preserved_log = create_audit_log_service(
        actor=temp_actor,
        action=AuditLog.ACTION_APPROVE,
        target_model="Vendor",
        target_object_id=str(vendor.id),
        new_state={"status": "SNAPSHOT_CHECK"},
    )
    saved_pk = preserved_log.pk
    temp_actor.delete()
    preserved = AuditLog.objects.get(pk=saved_pk)
    assert preserved.actor is None
    assert preserved.actor_role == Role.PROC_MGR


@pytest.mark.django_db
def test_def_d90d_004_expired_vendor_kyc_document_blocked_at_upload_verify_and_activate(
    api_client, procurement_world
):
    """
    DEF-D90D-004 (TC-DEMO-01-19-N):
    - Uploading a KYC doc with expiry_date < today fails at service & API level.
    - Verifying or activating a vendor with an expired mandatory KYC document is blocked.
    """
    vendor = register_vendor_service(
        legal_name="Expired KYC Test Vendor",
        tax_identification_number="TIN-D90D-EXP1",
        category=procurement_world["hardware"],
        email="expiredkyc@test.local",
        address="99 Expiry Blvd",
        created_by_user=procurement_world["exec"],
    )
    past_date = timezone.localdate() - datetime.timedelta(days=5)

    # 1. Service-level upload block
    with pytest.raises(ValidationError, match="past"):
        upload_vendor_document_service(
            vendor=vendor,
            user=procurement_world["exec"],
            file=SimpleUploadedFile("tax.pdf", VALID_PDF, content_type="application/pdf"),
            document_type=VendorDocument.DOC_TYPE_TAX,
            title="Expired Tax Cert",
            expiry_date=past_date,
        )

    # 2. API-level upload block
    api_client.force_authenticate(user=procurement_world["exec"])
    upload_res = api_client.post(
        f"/api/v1/vendors/{vendor.id}/documents/",
        {
            "file": SimpleUploadedFile("tax_api.pdf", VALID_PDF, content_type="application/pdf"),
            "document_type": VendorDocument.DOC_TYPE_TAX,
            "title": "Expired Tax API",
            "expiry_date": past_date.isoformat(),
        },
        format="multipart",
    )
    assert upload_res.status_code == status.HTTP_400_BAD_REQUEST

    # 3. Simulate an existing KYC document whose validity date elapsed -> VERIFY & ACTIVATE blocked
    Vendor.objects.filter(pk=vendor.pk).update(status=Vendor.STATUS_KYC_REVIEW)
    vendor.refresh_from_db()
    expired_doc = VendorDocument.objects.create(
        vendor=vendor,
        document_type=VendorDocument.DOC_TYPE_TAX,
        title="Tax Registration",
        file="vendor_docs/test_expired.pdf",
        expiry_date=past_date,
        status=VendorDocument.STATUS_PENDING,
        review_status=VendorDocument.REVIEW_PENDING,
    )
    # Create unexpired remaining mandatory docs (CERT + BANK) so ONLY expiry blocks
    VendorDocument.objects.create(
        vendor=vendor,
        document_type=VendorDocument.DOC_TYPE_CERT,
        title="Certificate of Incorporation",
        file="vendor_docs/test_cert.pdf",
        expiry_date=timezone.localdate() + datetime.timedelta(days=180),
        status=VendorDocument.STATUS_VERIFIED,
        review_status=VendorDocument.REVIEW_VERIFIED,
        is_verified=True,
    )
    VendorDocument.objects.create(
        vendor=vendor,
        document_type=VendorDocument.DOC_TYPE_BANK,
        title="Cancelled Cheque",
        file="vendor_docs/test_bank.pdf",
        expiry_date=timezone.localdate() + datetime.timedelta(days=180),
        status=VendorDocument.STATUS_VERIFIED,
        review_status=VendorDocument.REVIEW_VERIFIED,
        is_verified=True,
    )

    with pytest.raises(ValidationError, match="expired"):
        verify_vendor_document_decision_service(
            document=expired_doc,
            reviewer=procurement_world["mgr"],
            decision="VERIFY",
        )

    # Even if an expired doc was verified before expiring, get_vendor_kyc_summary & activate block
    VendorDocument.objects.filter(pk=expired_doc.pk).update(
        status=VendorDocument.STATUS_VERIFIED,
        review_status=VendorDocument.REVIEW_VERIFIED,
        is_verified=True,
    )
    summary = get_vendor_kyc_summary(vendor)
    assert summary["can_activate"] is False
    assert any("expired" in b.lower() for b in summary["blockers"])

    with pytest.raises(ValidationError, match="expired"):
        approve_vendor_service(vendor=vendor, manager=procurement_world["mgr"])

    vendor.refresh_from_db()
    assert vendor.status == Vendor.STATUS_KYC_REVIEW


@pytest.mark.django_db
def test_def_d90d_005_expired_contract_cannot_be_submitted_or_activated(api_client, db_roles):
    """
    DEF-D90D-005 (TC-DEMO-06-12-N):
    A contract whose end_date is in the past cannot be submitted, legally approved,
    business-approved, or activated via services or API.
    """
    cat = VendorCategory.objects.create(name="D90D Services", code="D90D-SVC")
    legal = User.objects.create_user(
        email="d90d.contract.legal@test.local",
        password="Password123!",
        role=db_roles[Role.LEGAL_MGR],
    )
    exec_user = User.objects.create_user(
        email="d90d.contract.exec@test.local",
        password="Password123!",
        role=db_roles[Role.PROC_EXEC],
    )
    mgr = User.objects.create_user(
        email="d90d.contract.mgr@test.local",
        password="Password123!",
        role=db_roles[Role.PROC_MGR],
    )
    vendor = Vendor.objects.create(
        legal_name="Expired Contract Vendor",
        tax_identification_number="TIN-D90D-CON1",
        email="convendor@test.local",
        address="12 Contract Ln",
        category=cat,
        status=Vendor.STATUS_ACTIVE,
        is_event_eligible=True,
        event_eligibility_status=Vendor.ELIGIBILITY_ELIGIBLE,
    )
    today = timezone.localdate()
    expired_contract = create_contract_service(
        title="Backdated Expired SLA Contract",
        vendor=vendor,
        contract_value=Decimal("50000.00"),
        start_date=today - datetime.timedelta(days=100),
        end_date=today - datetime.timedelta(days=1),
        contract_owner=exec_user,
    )

    with pytest.raises(ValidationError, match="expired"):
        submit_for_legal_review_service(contract=expired_contract, user=exec_user)

    api_client.force_authenticate(user=legal)
    sub_res = api_client.post(f"/api/v1/contracts/{expired_contract.id}/submit-legal/", {})
    assert sub_res.status_code == status.HTTP_400_BAD_REQUEST

    # Even if forced into BUSINESS_APPROVAL, approval/activation still blocks (both service and API)
    Contract.objects.filter(pk=expired_contract.pk).update(status=Contract.STATUS_LEGAL_REVIEW)
    expired_contract.refresh_from_db()
    with pytest.raises(ValidationError, match="expired"):
        approve_legal_review_service(contract=expired_contract, user=legal)

    Contract.objects.filter(pk=expired_contract.pk).update(status=Contract.STATUS_BUSINESS_APPROVAL)
    expired_contract.refresh_from_db()
    with pytest.raises(ValidationError, match="expired"):
        approve_business_service(contract=expired_contract, user=mgr)
    with pytest.raises(ValidationError, match="expired"):
        activate_contract_service(contract=expired_contract, user=mgr)

    api_client.force_authenticate(user=mgr)
    act_res = api_client.post(f"/api/v1/contracts/{expired_contract.id}/business-approve/", {})
    assert act_res.status_code == status.HTTP_400_BAD_REQUEST

    expired_contract.refresh_from_db()
    assert expired_contract.status != Contract.STATUS_ACTIVE


@pytest.mark.django_db
def test_run_scheduled_scans_loop_lock_and_error_resilience():
    """Cover run_scheduled_scans error handling, cycle lock fallback, and --loop exit path."""
    from unittest.mock import patch

    from django.core.management import call_command

    from apps.core.management.commands import run_scheduled_scans

    with patch.object(
        run_scheduled_scans.cache, "add", side_effect=[True, False, RuntimeError("redis down")]
    ):
        assert run_scheduled_scans._try_acquire_cycle_lock(30) is True
        assert run_scheduled_scans._try_acquire_cycle_lock(30) is False
        assert run_scheduled_scans._try_acquire_cycle_lock(30) is True

    with (
        patch(
            "apps.sourcing.tasks.sync_sourcing_bid_windows_task", side_effect=RuntimeError("boom")
        ),
        patch(
            "apps.contracts.tasks.scan_contract_expirations_and_milestones_task",
            return_value="ok-contracts",
        ),
        patch(
            "apps.notifications.tasks.scan_overdue_approvals_and_escalate",
            return_value="ok-notif",
        ),
        patch(
            "apps.vendors.tasks.scan_vendor_document_expirations_task",
            return_value="ok-vendors",
        ),
    ):
        outcomes = run_scheduled_scans.execute_all_scheduled_scans()
        assert outcomes["sync_sourcing_bid_windows"].startswith("ERROR:")
        assert outcomes["scan_contract_expirations_and_milestones"] == "ok-contracts"

    class _OneShotEvent:
        def __init__(self):
            self.checks = 0

        def is_set(self):
            self.checks += 1
            return self.checks > 1

        def wait(self, timeout):
            return None

        def set(self):
            self.checks = 99

    captured_handlers = []

    def _capture_signal(sig, fn):
        captured_handlers.append(fn)

    with (
        patch.object(run_scheduled_scans.threading, "Event", _OneShotEvent),
        patch.object(run_scheduled_scans.signal, "signal", side_effect=_capture_signal),
        patch.object(run_scheduled_scans, "_try_acquire_cycle_lock", return_value=True),
        patch.object(
            run_scheduled_scans,
            "execute_all_scheduled_scans",
            return_value={"scan": "ok"},
        ) as mock_exec,
    ):
        call_command("run_scheduled_scans", "--loop", "--interval", "5")
        assert mock_exec.call_count == 1
        assert captured_handlers
        captured_handlers[0](15, None)


@pytest.mark.django_db
def test_audit_role_and_kyc_contract_date_edge_cases(db_roles):
    """Cover AuditLog.resolve_actor_role fallback, contract expiry formats, and KYC summary branches."""
    from types import SimpleNamespace

    from apps.contracts.services import _assert_contract_not_expired

    fake_actor = SimpleNamespace(role_code=None, role=SimpleNamespace(code=Role.FINANCE_AP))
    assert AuditLog.resolve_actor_role(fake_actor) == Role.FINANCE_AP

    today = timezone.localdate()
    future_dt = timezone.now() + datetime.timedelta(days=30)
    future_str = (today + datetime.timedelta(days=30)).isoformat()
    _assert_contract_not_expired(SimpleNamespace(end_date=None), "submit")
    _assert_contract_not_expired(SimpleNamespace(end_date=future_dt), "submit")
    _assert_contract_not_expired(SimpleNamespace(end_date=future_str), "submit")

    cat = VendorCategory.objects.create(name="D90D Edge", code="D90D-EDGE")
    proc_user = User.objects.create_user(
        email="d90d.edge.proc@test.local", password="Password123!", role=db_roles[Role.PROC_EXEC]
    )
    vendor = Vendor.objects.create(
        legal_name="Day90 Edge Vendor",
        tax_identification_number="TIN-D90D-EDGE",
        email="edgevendor@test.local",
        address="99 Edge Rd",
        category=cat,
        status=Vendor.STATUS_SUBMITTED,
    )

    doc_dt = upload_vendor_document_service(
        vendor=vendor,
        user=proc_user,
        file=SimpleUploadedFile("cert.pdf", VALID_PDF, content_type="application/pdf"),
        document_type=VendorDocument.DOC_TYPE_CERT,
        title="Cert DT",
        expiry_date=future_dt,
    )
    doc_dt.refresh_from_db()
    assert doc_dt.expiry_date == future_dt.date()

    with pytest.raises(ValidationError, match="Invalid expiry date format"):
        upload_vendor_document_service(
            vendor=vendor,
            user=proc_user,
            file=SimpleUploadedFile("bad.pdf", VALID_PDF, content_type="application/pdf"),
            document_type=VendorDocument.DOC_TYPE_BANK,
            title="Bad Expiry",
            expiry_date="not-a-date",
        )

    past = today - datetime.timedelta(days=10)
    VendorDocument.objects.create(
        vendor=vendor,
        document_type=VendorDocument.DOC_TYPE_TAX,
        title="Expired Tax",
        file=SimpleUploadedFile("tax.pdf", VALID_PDF, content_type="application/pdf"),
        expiry_date=past,
        review_status=VendorDocument.REVIEW_VERIFIED,
        is_verified=True,
    )
    VendorDocument.objects.create(
        vendor=vendor,
        document_type=VendorDocument.DOC_TYPE_GST,
        title="Pending GST",
        file=SimpleUploadedFile("gst.pdf", VALID_PDF, content_type="application/pdf"),
        expiry_date=today + datetime.timedelta(days=60),
        review_status=VendorDocument.REVIEW_PENDING,
        is_verified=False,
    )
    VendorDocument.objects.create(
        vendor=vendor,
        document_type=VendorDocument.DOC_TYPE_OTHER,
        title="Expired Other",
        file=SimpleUploadedFile("other.pdf", VALID_PDF, content_type="application/pdf"),
        expiry_date=past,
        review_status=VendorDocument.REVIEW_VERIFIED,
        is_verified=True,
    )
    summary = get_vendor_kyc_summary(vendor)
    assert summary["can_activate"] is False
    assert not any("Mandatory documents expired" in b for b in summary["blockers"])
    assert any("expired and must be replaced" in b for b in summary["blockers"])
