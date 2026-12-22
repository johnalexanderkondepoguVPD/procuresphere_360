# Core Module (`src/apps/core/`)

## Purpose
Shared infrastructure, base models, middleware, exception handling, file/input validators, health checks, and role-based portal/dashboard routing for ProcureSphere 360.

## Key Components
- **`models.py`**: Shared abstract base models (`TimeStampedModel`, `AuditTrackedModel` with `created_at`, `updated_at`, `created_by`, `updated_by`).
- **`middleware.py`**: Request correlation ID middleware (`X-Request-ID`) and audit context propagation (capturing actor, IP address, and user agent).
- **`exceptions.py`**: Structured DRF exception handler returning `{ "error": { "code", "message", "details" } }`.
- **`validators.py`**: File upload validation (extension, MIME type, size) and text/XSS sanitization helpers.
- **`pagination.py`**: Standard DRF pagination classes.
- **`cache.py` & `session_backend.py`**: Redis-backed caching helpers and session backend configuration.
- **`schema_hooks.py`**: `drf-spectacular` OpenAPI schema preprocessing/postprocessing hooks.
- **`views.py` & `urls.py`**: Health check endpoint (`/api/v1/health/`), core UI routing, and context processors (`context_processors.py`).
- **Portals**:
  - `superadmin_views.py` / `superadmin_urls.py` / `superadmin_forms.py`: Super Admin user, role, and system configuration views.
  - `manager_views.py` / `manager_urls.py` / `manager_api_views.py` / `manager_api_urls.py`: Procurement Manager portal views and APIs (`/api/v1/manager/...`).
  - `dashboard_api_views.py` / `dashboard_api_urls.py`: Role-scoped dashboard KPIs and summaries.
  - `landing_views.py` / `landing_urls.py` / `seo_views.py`: Public landing pages and SEO endpoints.
