# ProcureSphere 360

> **Enterprise Procurement, Vendor & Contract Management ERP (Source-to-Pay + AP Workflow)**  
> **PRD Ref:** HPE-PRD-2026-PROC01 (VER-1.0-DRAFT)  
> **Issuing Authority:** HPE Team — Enterprise Technology Solutions & Delivery Oversight  
> **Development Partner:** VPD Technologies Pvt. Ltd.

---

## 1. Project Overview

ProcureSphere 360 is a fully traceable, database-backed enterprise ERP replacing email/spreadsheet procurement workflows. Every requisition, sourcing event, sealed vendor bid, purchase order, receipt note, invoice, contract, and approval is traceable to actor, state, timestamp, and supporting evidence in PostgreSQL.

---

## 2. Tech Stack

Exact pinned versions (from `requirements.lock`, `Dockerfile`, and `docker-compose.prod.yml`):

- **Backend:** Python `3.11` (`python:3.11-slim`), Django `4.2.30` (4.2 LTS), Django REST Framework `3.15.1`, Gunicorn `22.0.0`
- **Database:** PostgreSQL `15` (`postgres:15-alpine`, driver `psycopg==3.3.6`, `psycopg-binary==3.3.6`) — normalized schema, check constraints, FKs, index optimization
- **Async & Scheduling:** Redis `7` (`redis:7-alpine`, client `redis==5.2.1`), Celery `5.4.0`, `django-celery-beat` `2.9.0`
- **Frontend:** Django Templates + HTMX, HTML5/CSS3/ES6+, Bootstrap 5
- **API & Docs:** Versioned REST (`/api/v1/`), OpenAPI/Swagger via `drf-spectacular` `0.30.0`, `django-filter` `24.2`
- **Security:** `django-axes` `8.3.1` login throttling, `django-cors-headers` `4.3.1`, HTTP-Only session cookie auth (`sessionid`) with CSRF protection, append-only `AuditLog`, role-based access control (RBAC)
- **Email & Exports:** Brevo transactional email API (`requests` `2.34.2`), `openpyxl` `3.1.5` (XLSX), `reportlab` `4.2.5` (PDF), `whitenoise` `6.12.0`
- **Testing & Quality:** `pytest` `9.1.1`, `pytest-django` `4.14.0`, `pytest-cov` `7.1.0`, `ruff` `0.16.10`, `black` `26.10.0`
- **Containerization & Proxy:** Docker & Docker Compose, Nginx `1.25-alpine`

---

## 3. Local Development Setup

### Quickstart (PowerShell on Windows)

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Environment configuration
copy .env.example .env

# 4. Run database migrations
python manage.py migrate

# 5. Seed realistic demonstration data
python manage.py seed_demo_data

# 6. Start development server
python manage.py runserver
```

### Async Worker & Scheduler

```powershell
# Run Celery Worker (Windows pool: solo)
celery -A config worker -l info -P solo

# Run Celery Beat Scheduler
celery -A config beat -l info
```

### Docker Setup

For complete step-by-step instructions, see the **[Docker Setup & Troubleshooting Guide](docs/docker_setup.md)**.

```powershell
# 1. Build and boot all 5 containers
docker compose up --build -d

# 2. Seed realistic demonstration dataset & 10 role accounts
docker exec procuresphere_web python manage.py seed_demo_data
```

---

## 4. Testing & Quality Commands

```powershell
# Run full test suite with coverage
pytest --cov=src

# Run linter and code style checks
ruff check .
black --check .
```

---

## 5. Documentation Map

- [`docs/docker_setup.md`](docs/docker_setup.md): Complete Docker Setup & Troubleshooting Guide
- [`docs/assumptions.md`](docs/assumptions.md): Clarification & Query Register
- [`docs/rbac_matrix.md`](docs/rbac_matrix.md): System Roles & Access Matrix
- [`docs/security_checklist.md`](docs/security_checklist.md): OWASP Top 10 Security Controls
- [`docs/demo_scripts.md`](docs/demo_scripts.md): Day-90 Technical Acceptance Demonstrations
- [`docs/architecture.md`](docs/architecture.md): Architecture & Data Model Topology
- [`docs/deployment_nginx.md`](docs/deployment_nginx.md): Production Nginx & Gunicorn Deployment Guide
- [`docs/modules/`](docs/modules/): Per-Module Technical Reference (all 16 Django apps)
