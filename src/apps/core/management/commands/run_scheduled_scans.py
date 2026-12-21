"""
Management command to run ProcureSphere's periodic background scans cleanly.

Supports both one-shot execution (``--once``) and continuous loop execution
(``--loop --interval 30``) as an in-container fallback when dedicated Celery Worker /
Beat containers are not provisioned (for example, single-container Render web
deployments). All invoked tasks are idempotent and safe to re-run.
"""

import logging
import os
import signal
import threading
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import close_old_connections

logger = logging.getLogger(__name__)

_LOCK_KEY = "procuresphere:run_scheduled_scans:lock"


def execute_all_scheduled_scans() -> dict[str, str]:
    """Execute each idempotent periodic scan once and return per-task outcomes."""
    from apps.contracts.tasks import scan_contract_expirations_and_milestones_task
    from apps.notifications.tasks import scan_overdue_approvals_and_escalate
    from apps.sourcing.tasks import sync_sourcing_bid_windows_task
    from apps.vendors.tasks import scan_vendor_document_expirations_task

    tasks = [
        ("sync_sourcing_bid_windows", sync_sourcing_bid_windows_task),
        ("scan_contract_expirations_and_milestones", scan_contract_expirations_and_milestones_task),
        ("scan_overdue_approvals_and_escalate", scan_overdue_approvals_and_escalate),
        ("scan_vendor_document_expirations", scan_vendor_document_expirations_task),
    ]

    results: dict[str, str] = {}
    for name, task_fn in tasks:
        try:
            close_old_connections()
            outcome = task_fn()
            results[name] = str(outcome)
            logger.info("Scheduled scan '%s' completed: %s", name, outcome)
        except Exception as exc:
            logger.exception("Scheduled scan '%s' failed: %s", name, exc)
            results[name] = f"ERROR: {exc}"
        finally:
            close_old_connections()
    return results


def _try_acquire_cycle_lock(ttl_seconds: int) -> bool:
    """Best-effort distributed lock so multi-replica web services avoid duplicate runs."""
    try:
        return bool(cache.add(_LOCK_KEY, str(os.getpid()), timeout=max(5, ttl_seconds)))
    except Exception as exc:
        logger.warning("Scheduled scan lock unavailable (%s); proceeding without lock.", exc)
        return True


class Command(BaseCommand):
    help = "Run periodic sourcing, contract alert, overdue approval, and vendor KYC scans."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once",
            action="store_true",
            help="Execute one scan cycle and exit (default unless --loop is specified).",
        )
        parser.add_argument(
            "--loop",
            action="store_true",
            help="Run continuously in a background loop every --interval seconds.",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=30,
            help="Polling interval in seconds when --loop is enabled (minimum 5, default 30).",
        )

    def handle(self, *args, **options):
        run_loop = bool(options.get("loop")) and not bool(options.get("once"))
        interval = max(5, int(options.get("interval") or 30))

        if not run_loop:
            results = execute_all_scheduled_scans()
            for name, outcome in results.items():
                self.stdout.write(f"{name}: {outcome}")
            return

        stop_event = threading.Event()

        def _handle_stop(signum, frame):
            logger.info("Received signal %s; stopping scheduled scan loop.", signum)
            stop_event.set()

        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_stop)
                except (ValueError, OSError):
                    pass

        self.stdout.write(
            self.style.SUCCESS(f"Started scheduled scan loop (interval={interval}s).")
        )
        # Short initial delay lets migrations and gunicorn finish booting cleanly.
        stop_event.wait(min(5, interval))

        while not stop_event.is_set():
            cycle_start = time.monotonic()
            lock_ttl = max(5, interval - 2)
            if _try_acquire_cycle_lock(lock_ttl):
                execute_all_scheduled_scans()
            elapsed = time.monotonic() - cycle_start
            sleep_for = max(1.0, interval - elapsed)
            stop_event.wait(sleep_for)
