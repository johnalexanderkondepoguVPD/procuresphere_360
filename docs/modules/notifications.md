# Notifications Module (`src/apps/notifications/`)

## Purpose
In-app and email notification delivery, read/unread state management, and asynchronous Celery reminders/escalations across procurement workflows.

## Key Components
- **`models.py`**: `Notification` model (recipient, `notification_type`, `title`, `message`, `is_read`, `created_at`, `updated_at`).
- **`services.py`**: Notification creation and state-transition helpers.
- **`selectors.py`**: User-scoped notification queries (`scope_notifications_for_user`) ensuring users only access their own notifications.
- **`email_service.py`**: Email dispatch wrapper for workflow alerts.
- **`tasks.py`**: Celery background tasks for asynchronous notification delivery and scheduled escalation/reminder jobs.
- **`api_urls.py`**: DRF `NotificationViewSet` (`/api/v1/notifications/`) with:
  - `GET /api/v1/notifications/` & `GET /api/v1/notifications/{id}/`
  - `POST /api/v1/notifications/{id}/mark-read/` & `mark-unread/`
  - `POST /api/v1/notifications/mark-all-read/`
  - `GET /api/v1/notifications/summary/`
  - RBAC: Authenticated users manage their own notifications; `COMPLIANCE_AUDITOR` is blocked from creating notifications (`403 Forbidden`).
- **`views.py` & `urls.py`**: Server-rendered UI and HTMX partials for the notification bell/inbox, plus `context_processors.py` for unread badge counts.
