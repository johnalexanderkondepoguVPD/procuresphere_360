# Operations Guide — ProcureSphere 360

## 1. Admin Guide

- **System Configuration:** Super Admin manages Organizations, Departments, Cost Centers, Fiscal Periods, Approval Policies, and User/Role assignments via the Admin UI or `/api/v1/organization/` and `/api/v1/accounts/`.
- **Health Check:** `GET /health/` returns application and database connectivity status.
- **Background Jobs (Celery + Celery Beat):**
  - Worker: `celery -A config worker -l info` (use `-P solo` on Windows).
  - Scheduler: `celery -A config beat -l info` (handles contract expiry/renewal alerts, overdue approval reminders, and async report exports).

---

## 2. User Guide (By Role)

| Role | Primary Workflows |
|---|---|
| **Requester** | Create and submit Purchase Requisitions (`PR`), attach supporting documents, track approval status. |
| **Department Approver** | Review pending PRs in the Approvals Inbox; approve or reject with comments within configured limits. |
| **Procurement Executive / Manager** | Onboard/approve Vendors (KYC), run RFQ/RFP sourcing events, evaluate bids, award, and issue/amend POs. |
| **Stores / Receiver** | Record Goods Receipts (`GRN`), perform quality/quantity inspections, log rejections/returns, and hand off stock. |
| **Finance / AP** | Monitor budgets, capture Supplier Invoices, run 3-way matching, resolve tolerance exceptions, mark payment-ready. |
| **Legal / Contract Manager** | Draft, review, version, and renew Contracts; track milestones, obligations, and expiry alerts. |
| **Compliance / Auditor** | Read-only access to all modules, dashboards, transaction lifecycle graphs, and immutable audit log exports. |
| **Vendor User** | Self-service portal for KYC onboarding, responding to RFQ/RFP invites, and acknowledging POs. |

---

## 3. Backup & Restore (PostgreSQL)

- **Backup:**
  ```bash
  pg_dump -Fc -h <DB_HOST> -U <DB_USER> -d <DB_NAME> -f procuresphere_backup.dump
  ```
- **Restore:**
  ```bash
  pg_restore -h <DB_HOST> -U <DB_USER> -d <DB_NAME> --clean --if-exists procuresphere_backup.dump
  ```

---

## 4. Basic Troubleshooting

- **502 / App Not Responding:** Check Gunicorn process logs and verify `DATABASE_URL` and `REDIS_URL` environment variables.
- **Scheduled Alerts Not Firing:** Verify `celery beat` and `celery worker` processes are running and connected to Redis.
- **Static Files Missing:** Run `python manage.py collectstatic --noinput`.
