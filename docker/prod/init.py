"""Prepare the database and the files served by nginx. Safe to run again."""

import os
from pathlib import Path
import shutil

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "instance.settings")
django.setup()

from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402

from oauth2_provider.models import get_application_model  # noqa: E402

from instance.settings import env  # noqa: E402

# Read first: a missing secret must not leave a half initialised database
oauth2_secrets = {
    name: env.str(f"{name.upper()}_OAUTH2_SECRET") for name in ("Dovecot", "Radicale")
}

call_command("migrate", interactive=False)
call_command("load_initial_data")
call_command("set_default_site", settings.MODOBOA_HOSTNAME)

# Both services use these credentials to validate OAuth2 tokens
Application = get_application_model()
for name, secret in oauth2_secrets.items():
    Application.objects.update_or_create(
        name=name,
        defaults={
            "client_id": name.lower(),
            "client_secret": secret,
            "client_type": Application.CLIENT_CONFIDENTIAL,
            "authorization_grant_type": Application.GRANT_CLIENT_CREDENTIALS,
            "skip_authorization": True,
        },
    )

# load_initial_data creates links to the Python package, which don't exist in
# the nginx container: publish real files
for name in ("frontend", "sitestatic"):
    target = Path(settings.BASE_DIR, "public", name)
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(Path(settings.BASE_DIR, name), target)
