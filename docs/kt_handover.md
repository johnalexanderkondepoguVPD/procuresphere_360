# Knowledge Transfer (KT) Guide — ProcureSphere 360

## 1. Architecture Walkthrough

- **System Architecture:** See [architecture.md](architecture.md) and [ProcureSphere360_Backend_Architecture.pdf](engineering/ProcureSphere360_Backend_Architecture.pdf).
- **Pattern:** Layered Django + DRF architecture:
  - `models.py`: Normalized PostgreSQL schema and constraints.
  - `services.py`: All business logic, state-machine transitions, `transaction.atomic()` blocks, and audit logging.
  - `selectors.py`: Optimized read queries (`select_related`, `prefetch_related`, org/role scoping).
  - `permissions.py`: Backend-enforced RBAC and object-level scoping.
  - `api_views.py` / `views.py`: Thin DRF API endpoints and Django Template + HTMX views.

---

## 2. Module Ownership Notes

All 16 domain apps under `src/apps/` follow the same per-app layout (`models.py`, `services.py`, `selectors.py`, `permissions.py`, `api_views.py`, `views.py`, `tasks.py`):
- **Core & Access:** `core`, `accounts`, `organization`, `approvals`
- **Source-to-Pay:** `vendors`, `requisitions`, `sourcing`, `orders`, `receipts`, `invoices`
- **Governance & Analytics:** `contracts`, `budgets`, `scorecards`, `notifications`, `reports`, `audit`

Detailed module documentation is maintained in `docs/modules/<module>.md`.

---

## 3. Deployment Walkthrough

- **Containerized (Docker):** See [docker_setup.md](docker_setup.md) (`docker compose up --build`).
- **Production (Gunicorn + Nginx):** See [deployment_nginx.md](deployment_nginx.md) and [gunicorn.conf.py](../gunicorn.conf.py).
- **Environment Variables:** Configured via `.env` based on `.env.example`.

---

## 4. Final Q&A Record

- **Q: How are state transitions protected against invalid updates?**  
  A: All workflow state changes go through explicit transition tables in `services.py` (never raw `PATCH status`), writing an `ApprovalAction` and/or immutable `AuditLog` entry.
- **Q: How is multi-tenant / organization isolation enforced?**  
  A: Querysets in `selectors.py` and `api_views.py` scope records by `user.organization`, `department`, or `vendor` ownership on the backend. In addition, Row-Level Security (RLS) is enabled in Supabase to enforce isolation at the database level.
- **Q: How are sealed bids protected?**  
  A: Competitor bids are filtered out in `selectors.py` and `serializers.py` until the sourcing event's configured close/review stage.
