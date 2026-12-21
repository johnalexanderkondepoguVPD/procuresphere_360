#!/bin/bash
set -e

if [ "$1" = 'python' ] && [ "$2" = 'manage.py' ] && [ "$3" = 'runserver' ] || [[ "$1" == *"gunicorn"* ]]; then
    echo "Running database migrations..."
    python manage.py migrate --noinput

    echo "Collecting static files..."
    python manage.py collectstatic --noinput
fi

if [[ "$1" == *"gunicorn"* ]] && [ "${ENABLE_WEB_SCHEDULER:-true}" = "true" ]; then
    echo "Starting scheduled background scanner loop (interval=${WEB_SCHEDULER_INTERVAL:-30}s)..."
    python manage.py run_scheduled_scans --loop --interval "${WEB_SCHEDULER_INTERVAL:-30}" &
fi

echo "Starting the application..."
exec "$@"
