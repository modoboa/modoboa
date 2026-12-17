#!/bin/sh
# Roles of the production image:
#   init               prepare the database and the public files, then exit;
#                      to run before the other roles, on install and upgrade
#   api                HTTP API, port 8000. Trusts X-Forwarded-*: only expose
#                      it to the reverse proxy
#   worker QUEUE...    RQ worker (queues: modoboa, privileged, dkim, dovecot)
#   scheduler          periodic jobs
#   policyd            Postfix policy daemon, port 9999
# Anything else is run as a command.
set -e

case "$1" in
init)
    exec python init.py
    ;;
api)
    # Number of processes, read by gunicorn
    export WEB_CONCURRENCY="${WEB_CONCURRENCY:-4}"
    exec gunicorn --bind 0.0.0.0:8000 --timeout 120 --max-requests 5000 \
        --worker-tmp-dir /dev/shm --no-control-socket instance.wsgi
    ;;
worker)
    shift
    exec python manage.py rqworker "$@"
    ;;
scheduler)
    # Rendered on start and not in the image: it holds a random time for the
    # calls to the public API, which must differ between installations
    python render.py cron_config.py /tmp/cron_config.py
    exec python manage.py rqcron /tmp/cron_config.py
    ;;
policyd)
    exec python manage.py policy_daemon --host 0.0.0.0
    ;;
*)
    exec "$@"
    ;;
esac
