#!/bin/sh
set -e

if [ "$RUN_MIGRATIONS" = "1" ]; then
  echo "Running database migrations..."
  python -m alembic upgrade head

  echo "Seeding admin user..."
  python -m scripts.seed_admin
fi

if [ "$#" -eq 0 ]; then
  set -- uvicorn app.main:app --host 0.0.0.0 --port 8000
fi

echo "Starting: $*"
exec "$@"
