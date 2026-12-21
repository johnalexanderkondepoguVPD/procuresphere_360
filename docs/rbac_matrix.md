# Role-Based Access Control (RBAC) Matrix — ProcureSphere 360

PRD Reference: HPE-PRD-2026-PROC01 (VER-1.0-DRAFT)  
Primary Auth Model: Django Custom User + Role/Permission Scoping + Object-Level Ownership Checks

---

## 1. System Roles Summary

1. **Super Admin (`SUPER_ADMIN`)**: System configuration, master data management, global roles, approval policy definitions, full audit log access.
2. **Requester (`REQUESTER`)**: Create, submit, track purchase requisitions within authorized department / cost center scope.
3. **Department Approver (`DEPT_APPROVER`)**: Review, approve, reject purchase requisitions within configured approval limit and department chain.
4. **Procurement Executive (`PROC_EXEC`)**: Vendor onboarding review, RFQ/RFP event management, bid evaluation, purchase order creation/amendment, goods receipt tracking.
5. **Procurement Manager (`PROC_MGR`)**: High-value approval oversight, vendor governance/status changes (hold/suspend/blacklist), sourcing award approval, PO approvals.
6. **Finance / AP (`FINANCE_AP`)**: Cost center budget oversight, invoice capture & validation, 3-way match exception resolution, payment status management.
7. **Stores / Receiver (`STORES_RECEIVER`)**: Goods Receipt Note (GRN) entry, service entry processing, quality inspection logging, rejection records.
8. **Legal / Contract Manager (`LEGAL_MGR`)**: Contract creation, legal review, contract versioning, obligations management, renewal/termination governance.
9. **Compliance / Auditor (`AUDITOR`)**: Read-only system-wide audit access, approval history verification, export generation.
10. **Vendor User (`VENDOR_USER`)**: Self-service onboarding portal, bid response submission (sealed), PO acknowledgement, invoice submission, milestone proof upload.

---

## 2. Module Permission Matrix

Legend: **C** = Create, **R** = Read, **U** = Update, **D** = Delete, **A** = Approve/Action, **V** = Vendor Scoped Read/Submit Only

| Module / Feature | SUPER_ADMIN | REQUESTER | DEPT_APPROVER | PROC_EXEC | PROC_MGR | FINANCE_AP | STORES_RECEIVER | LEGAL_MGR | AUDITOR | VENDOR_USER |
|---|---|---|---|---|---|---|---|---|---|---|
| User & System Config | C R U D | - | - | - | - | - | - | - | R | - |
| Org, Dept & Cost Centers | C R U D | R | R | R | R | R | R | R | R | - |
| Approval Policies | C R U D | R | R | R | R | R | - | - | R | - |
| Vendor Onboarding & KYC | C R U | - | - | C R U A | C R U A | R | - | R V (docs) | R | C R U (Self) |
| Vendor Risk & Status | C R U | - | - | R U | C R U A | R | - | - | R | R (Self) |
| Purchase Requisitions | R D | C R U (Dept) | R A (Dept) | R | R A | R | - | - | R | - |
| Budget & Spend Ledger | C R U | R (Dept) | R (Dept) | R | R | C R U A | - | - | R | - |
| Sourcing Events (RFQ/RFP) | C R U D | - | - | C R U A | C R U A | R | - | R | R | V (Invited) |
| Vendor Sealed Bids | R | - | - | R (Post-Close) | R (Post-Close) | - | - | - | R | C R U (Self, Bid Window) |
| Purchase Orders | C R U D | R (Dept) | R (Dept) | C R U | C R U A | R | R | R | R | R A (Acknowledged) |
| Goods Receipt & Inspection | C R U | - | - | R | R | R | C R U A | - | R | R (Self POs) |
| Invoices & 3-Way Match | C R U | - | - | R | R | C R U A | R | - | R | C R (Self) |
| Contracts & Versioning | C R U D | - | - | R | R | R | - | C R U D (Draft Only) A | R | R (Self) |
| Supplier Performance (calculate in app) | C R U | - | - | R U | C R U A | R | R | - | R | R (Self Summary) |
| Vendor Master / Governance (read scorecards) | R (Master: C R U D) | - | - | R | R | R | R | - | R | R (Self Summary) |
| Audit Logs & Exports | R | - | - | - | - | - | - | - | R | - |

Note on `Invoices & 3-Way Match`: hard deletion (`DELETE /api/v1/invoices/{id}/`) is blocked across all captured invoice states (`400 INVALID_STATE`, use reject/correction workflow — see `ASSUMP-039`), while unauthorized roles still receive `403 Forbidden`. Note on `Contracts & Versioning`: `DELETE /api/v1/contracts/{id}/` is allowed for `SUPER_ADMIN` and for `LEGAL_MGR` on `DRAFT` contracts only (non-`DRAFT` contract deletes return `403` for `LEGAL_MGR`).

---

## 3. Object-Level Scoping Rules

- **Requester**: Restricted to items created by user or owned by user's assigned Department / Cost Center.
- **Vendor User**: Enforced at database selector level (`Vendor.objects.filter(id=user.vendor_id)`). Bids from competing vendors return `403 Forbidden` / filtered out at ORM query level. Self-service portal endpoints (`/vendor/*`) block internal staff and enforce `403` via `VendorPortalIsolationMiddleware`.
- **Approver**: Restricted to requisitions/POs currently assigned in approval chain or department scope.
- **Stores Receiver & Legal Manager on Requisitions (`DEF-RBAC-011`)**: Explicitly denied `/api/v1/requisitions/` access (`403 Forbidden`).
- **Multi-Tenant Organization Isolation**: `scope_vendors_queryset` and `PurchaseRequisitionViewSet` isolate external tenant organizations strictly to their own records (returning `404` on cross-tenant ID lookups to avoid existence leakage, while primary `HPE-GLOBAL` / `ORG-HPE-01` retains access to unassigned legacy records).
- **Auditor**: Global read-only access; state-changing endpoints return `403 Forbidden`.

---

## 4. Procurement Executive — Sourcing & Vendor Governance (action level)

Enforced server-side in `apps/sourcing/permissions.py`, `apps/vendors/permissions.py`, `apps/scorecards/permissions.py`, and re-checked in the services for governance status changes and risk assessments.

| Action | Endpoint (UI / API) | PROC_EXEC | PROC_MGR | FINANCE_AP | AUDITOR | LEGAL_MGR | VENDOR_USER | Others |
|---|---|---|---|---|---|---|---|---|
| View RFQ/RFP register & event | `/sourcing-events/`, `GET /api/v1/sourcing-events/events/` | ✔ | ✔ | R | R | R | Invited & published only (API) | 403 |
| Create / edit draft event | `/sourcing-events/create/`, `/edit/`, `POST/PATCH events/` | ✔ | ✔ | – | – | – | – | 403 |
| Invite / publish / close / cancel / answer clarification | `/sourcing-events/{id}/actions/*`, `POST events/{id}/…` | ✔ | ✔ | – | – | – | – | 403 |
| Read bids (after close only; commercial at COMMERCIAL_REVIEW) | event detail, `events/{id}/bids/`, `bids/` | ✔ | ✔ | – | R | – | Own bids only | none |
| Technical / commercial scoring, negotiation notes | `actions/technical-score`, `commercial-score`, `negotiation-note` | ✔ | ✔ | – | – | – | – | 403 |
| Recommend award | `actions/recommend-award` | ✔ | ✔ | – | – | – | – | 403 |
| Approve / reject award | `actions/approve-award`, `reject-award` | **✘** | ✔ | – | – | – | – | 403 |
| Generate draft PO from approved award | `/purchase-orders/htmx/generate-from-award/{event}/`, `POST /api/v1/purchase-orders/generate-from-award/` | ✔ | ✔ | – | – | – | – | 403 |
| PO lifecycle: submit / approve / request changes / reject | `/purchase-orders/{id}/submit/`, `approve/`, `request-changes/`, `reject/` | submits | approves / returns / rejects | – | – | – | – | 403 |
| Edit draft PO before submission | `/purchase-orders/{id}/edit/` | ✔ | ✔ | – | – | – | – | 403 |
| Issue approved PO to vendor / cancel PO | `/purchase-orders/{id}/issue/`, `cancel/` | issues | cancels (releases commitment) | – | – | – | – | 403 |
| Vendor acknowledge / reject PO (portal) | `/vendor/purchase-orders/{id}/acknowledge/`, `reject/` | – | – | – | – | – | Own PO only | 403/404 |
| Withdraw bid (before close) | `POST /api/v1/sourcing-events/bids/{id}/withdraw/` | – | – | – | – | – | Own bid | 403/404 |
| Vendor governance pages | `/vendors/`, `/vendors/governance/`, `/vendors/onboarding/`, `/vendors/{id}/` (legacy = Overview) | ✔ | ✔ | R | R | – | – (portal only) | 403 |
| Vendor detail sub-pages (ASSUMP-038) | `/vendors/{id}/overview/`, `/status/`, `/risk/`, `/performance/`, `/documents/`, `/contacts/`, `/sourcing/`, `/history/` — all share `can_view_governance` + org-scoped lookup | ✔ | ✔ | R | R | – | – (portal only) | 403 |
| Vendor Master / Governance separation (ASSUMP-035) | `/vendors/` (master: register/import + read-only performance), `/vendors/governance/` (governance list only, no register/import) | ✔ | ✔ | R | R | – | – | 403 |
| Register vendor | `/vendors/create/`, `/vendors/htmx/register/` | ✔ | ✔ | – | – | – | – | 403 |
| Start KYC review; **activate vendor** (approve) | `/vendors/{id}/kyc/start-review/`, `/kyc/approve/`, `/vendors/{id}/htmx/kyc/*` | ✔ | ✔ | – | – | **403** | – | 403 |
| Verify / reject KYC document (reason required); request corrections | `/vendors/{id}/verify-document/`, `/reject-document/`, `/request-changes/` | ✔ | ✔ | – | – | ✔ | – | 403 |
| KYC activation gates (server-side, `approve_vendor_service`) | status SUBMITTED/KYC_REVIEW, ≥1 document, mandatory types present (`VENDOR_MANDATORY_KYC_DOC_TYPES`), every current document VERIFIED, none rejected/pending | applies to all roles |
| Record risk assessment (level + flags), audited service only | `/vendors/{id}/risk/assess/`, `POST /api/v1/vendors/{id}/risk/`, `POST /api/v1/vendors/{id}/assess-risk/` | ✔ | ✔ | – | – | – | – | 403 |
| Hold / release hold / reject registration | `/vendors/{id}/governance/transition/`, `POST …/set-status/` | ✔ | ✔ | – | – | – | – | 403 |
| Suspend (blacklist) / reinstate | same | **✘** | ✔ | – | – | – | – | 403 |
| Download vendor document | `/vendors/{id}/documents/{doc}/download/`, API `…/documents/{doc}/download/` | ✔ | ✔ | R | R | – | Own vendor only | 403/404 |
| Supplier scorecards (view / calculate) | `/scorecards/`, `/scorecards/calculate/`, `/scorecards/vendor/<id>/`, `/api/v1/scorecards/` (read-only + calculate action) | ✔ / ✔ | ✔ / ✔ | R | R | – | Own (API) | Stores R; others none |

Object-level rules: vendor users are scoped by `user.vendor_id` in every queryset (cross-vendor IDs return 404). Draft events are never exposed to vendors, even invited ones. Status fields are read-only in every serializer; state changes go only through explicit POST actions backed by transition tables (`SOURCING_TRANSITIONS`, `VENDOR_GOVERNANCE_TRANSITIONS`).
