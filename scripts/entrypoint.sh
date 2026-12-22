#!/bin/bash
set -e

if [ "$1" = 'python' ] && [ "$2" = 'manage.py' ] && [ "$3" = 'runserver' ] || [[ "$*" == *"gunicorn"* ]]; then
    echo "Running database migrations..."
    python manage.py migrate --noinput

    echo "Collecting static files..."
    python manage.py collectstatic --noinput
fi

_scheduler_flag=$(printf '%s' "${ENABLE_WEB_SCHEDULER:-true}" | tr '[:upper:]' '[:lower:]')
if [[ "$*" == *"gunicorn"* ]] && { [ "$_scheduler_flag" = "true" ] || [ "$_scheduler_flag" = "1" ] || [ "$_scheduler_flag" = "yes" ]; }; then
    echo "Starting scheduled background scanner loop (interval=${WEB_SCHEDULER_INTERVAL:-30}s)..."
    export _WEB_SCHEDULER_STARTED=1
    python manage.py run_scheduled_scans --loop --interval "${WEB_SCHEDULER_INTERVAL:-30}" &
fi

echo "Starting the application..."
exec "$@"
