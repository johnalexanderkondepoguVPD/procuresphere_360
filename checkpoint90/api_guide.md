# API Guide — ProcureSphere 360

## 1. OpenAPI / Swagger Documentation

- **Swagger UI:** `/api/docs/`
- **OpenAPI Schema (JSON/YAML):** `/api/schema/`
- **Base API Prefix:** `/api/v1/`

---

## 2. Authentication

ProcureSphere 360 uses **JWT (JSON Web Token)** authentication via `djangorestframework-simplejwt` alongside Django session authentication for server-rendered views.

- **Obtain Token:** `POST /api/v1/auth/token/`
  ```json
  {
    "email": "requester@example.com",
    "password": "your-password"
  }
  ```
- **Refresh Token:** `POST /api/v1/auth/token/refresh/`
  ```json
  {
    "refresh": "<refresh_token>"
  }
  ```
- **Authenticated Requests:** Include header `Authorization: Bearer <access_token>`.

---

## 3. Standard Error Format

All API validation, permission, and domain errors return a structured JSON envelope:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Human-readable summary of the error.",
    "details": {}
  }
}
```

Common error codes: `VALIDATION_ERROR` (400), `AUTHENTICATION_FAILED` (401), `PERMISSION_DENIED` (403), `NOT_FOUND` (404), `INVALID_TRANSITION` (400/409).

---

## 4. Core Endpoint Groups

| Group | Base Path | Key Actions |
|---|---|---|
| **Accounts & Auth** | `/api/v1/auth/`, `/api/v1/accounts/` | Token issue/refresh, user/role management |
| **Organization** | `/api/v1/organization/` | Organizations, departments, cost centers, fiscal periods |
| **Vendors** | `/api/v1/vendors/` | Onboarding, KYC documents, approve/suspend/blacklist, scorecards |
| **Requisitions** | `/api/v1/requisitions/` | Create PR, `/submit/`, `/approve/`, `/reject/` |
| **Sourcing** | `/api/v1/sourcing-events/`, `/api/v1/bids/` | Publish RFQ/RFP, sealed bid submission, evaluation, award |
| **Purchase Orders** | `/api/v1/purchase-orders/` | Generate PO, `/amend/`, `/acknowledge/` |
| **Receipts** | `/api/v1/receipts/` | GRN creation, inspection, partial/final acceptance, rejection |
| **Invoices** | `/api/v1/invoices/` | Invoice capture, 3-way match, `/exceptions/`, payment readiness |
| **Contracts** | `/api/v1/contracts/` | Versioning, milestones, obligations, renewals, alerts |
| **Budgets** | `/api/v1/budgets/` | Budget allocation, reservations, spend ledger |
| **Reports & Audit** | `/api/v1/reports/`, `/api/v1/audit/` | Spend/aging/scorecard reports, immutable audit logs, exports |
