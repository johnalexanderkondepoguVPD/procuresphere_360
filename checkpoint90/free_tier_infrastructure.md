# Free-Tier Infrastructure & Service Plans — ProcureSphere 360

PRD Reference: `HPE-PRD-2026-PROC01` · Day 90 (Checkpoint 90)

## Overview

The Day-90 staging/demonstration deployment of **ProcureSphere 360** runs entirely on **free-tier plans** for external hosting and transactional email services.

| Service | Provider | Plan Tier | Purpose |
|---|---|---|---|
| **Web Application Hosting** | Render (`procuresphere-360-7ogr`) | Free Tier | Hosts the Django + Gunicorn Docker web service (512 MB RAM) |
| **Transactional Email** | Brevo | Free Tier | Sends transactional emails (welcome credentials, notifications) via HTTP API v3 (`https://api.brevo.com/v3/smtp/email`) |

---

## Service Notes & Free-Tier Limitations

### 1. Render (Free Tier)
- **Active Service:** Only the main **web service** (`procuresphere-360-7ogr`) is deployed and verified **Live** on Render.
- **No Background Workers:** Render's free tier does **not** run **Celery Worker** or **Celery Beat** services (separate background worker services require a paid plan).
  - Scheduled and asynchronous tasks (daily contract expiry checks, 48h/72h reminders and escalations, async report exports) do **not** run automatically on Render free tier.
  - Full Celery Worker + Beat execution is supported via `docker-compose.prod.yml` or paid Render worker services.
- **Memory Limit:** Runs within the **512 MB** memory limit (no OOM restarts or resource exhaustion observed during verification).
- **SMTP Port Restriction:** Outbound SMTP port `587` is blocked on Render, so email delivery uses Brevo's **HTTP API v3** via `requests` instead of SMTP.

### 2. Brevo (Free Tier)
- **Integration Layer:** `src/apps/notifications/email_service.py`
- **Delivery Mode:** HTTP API v3 (`POST https://api.brevo.com/v3/smtp/email`) authenticated via `BREVO_API_KEY`; SMTP relay (`smtp-relay.brevo.com:587`) is supported when an `xsmtpsib-` SMTP key is configured in environments that allow port `587`.
- **Configuration Variables:** `BREVO_API_KEY`, `BREVO_WEBHOOK_SECRET`, `BREVO_SENDER_EMAIL`, `BREVO_SENDER_NAME`, `BREVO_SMTP_LOGIN`.
- **Non-Production Defaults:** Local development uses `console.EmailBackend`; automated tests use `locmem.EmailBackend` (live Brevo calls are skipped).

---

## Production Upgrade Path

When moving from the Day-90 free-tier staging setup to full production:
- Upgrade **Render** to paid Web + Worker + Beat plans (or deploy using `docker-compose.prod.yml` with Nginx, Gunicorn, PostgreSQL 15, Redis 7, Celery Worker, and Celery Beat).
- Upgrade **Brevo** if higher daily transactional email volume or dedicated IP/deliverability features are required.
