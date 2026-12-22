# Database Guide — ProcureSphere 360

## 1. ER Diagram & Schema

- **ER Diagram:** Schema-derived ERD covering **67 procurement business entities across 11 functional domains** (Identity & Access, Organization & Structure, Vendor Management & Compliance, Approvals & Governance, Purchase Requisitions & Budget Control, Sourcing & Bid Management, Purchase Orders & Contracts, Invoices & Payment Tracking, Goods Receipts & Inventory, Vendor Performance & Reporting, Notifications/Audit/Enquiries) — see [ProcureSphere360_ERD_Client_Ready.pdf](engineering/ProcureSphere360_ERD_Client_Ready.pdf) or the updated PostgreSQL schema-derived ERD PDF.
- **Database Engine:** PostgreSQL 15+
- **Design Conventions:**
  - Normalized relational schema with explicit foreign keys (`on_delete=PROTECT` for transactional references).
  - `DecimalField` for all monetary and quantity fields (no floating-point arithmetic).
  - Timezone-aware timestamps (`created_at`, `updated_at`) and `created_by` audit fields.
  - Database-level `unique` and `check` constraints, plus indexes on status, foreign key, and date columns.
  - Append-only `AuditLog` table for immutable transaction history.

---

## 2. Migration History & Fresh-DB Setup

All migrations apply cleanly from zero on a fresh PostgreSQL database:

```powershell
python manage.py migrate
```

To verify migration consistency without pending model changes:

```powershell
python manage.py makemigrations --check --dry-run
```

---

## 3. Seed & Sample Data

To populate realistic simulated data (organizations, departments, cost centers, roles, users, vendors, budgets, and sample transactions) for UAT/demo:

```powershell
python manage.py seed_demo_data
```

> **Note:** Seed data is strictly for testing/demonstration 
