import importlib
import os

from django.db.utils import ProgrammingError, OperationalError
from django.core.checks import register, Info, Warning, Error
from django.conf import settings
from django.utils.translation import gettext as _

from oauth2_provider.models import get_application_model
from oauth2_provider.settings import oauth2_settings
from rest_framework.settings import api_settings

from modoboa.core.oauth2_validators import OAuth2Validator
from modoboa.core.utils import (
    check_for_deprecated_password_schemes,
    generate_rsa_private_key,
)

W001 = Warning(
    _(
        "You have USE_TZ set to False, this may result in issues during "
        "transitions between summer/winter time (ie the same local time occuring "
        "twice due to clock change)."
    ),
    hint=_("Set `USE_TZ = True` in settings.py"),
    id="modoboa.core.W001",
)
W002 = Warning(
    _("The password scheme you are using is deprecated."),
    hint=_("Upgrade your password scheme to a stronger one"),
    id="modoboa.core.W002",
)
W003 = Warning(
    _(
        "Client addresses are read from a header clients can forge, which "
        "defeats rate limits and fail2ban."
    ),
    hint=_(
        "In settings.py, replace XForwardedForMiddleware with "
        "modoboa.lib.middleware.TrustedProxyMiddleware and set NUM_PROXIES in "
        "REST_FRAMEWORK. See the upgrade documentation."
    ),
    id="modoboa.core.W003",
)
W004 = Warning(
    _("OAuth2 tokens of disabled accounts are still accepted."),
    hint=_(
        "In settings.py, set 'OAUTH2_VALIDATOR_CLASS' to "
        "'modoboa.core.oauth2_validators.OAuth2Validator' in OAUTH2_PROVIDER. "
        "See the upgrade documentation."
    ),
    id="modoboa.core.W004",
)
W005 = Warning(
    _("Files holding secrets are readable by any user of the server."),
    hint=_(
        "Remove the permissions of other users on .env and settings.py: "
        "chmod o-rwx <file>"
    ),
    id="modoboa.core.W005",
)

E001 = Error(
    _(
        "Oauth2 application for dovecot has not been found."
        " Webmail and some other features won't be available."
    ),
    hint=_(
        "Visit : https://modoboa.readthedocs.io/en/latest/manual_installation/dovecot.html#dovecot-oauth2"
    ),
    id="modoboa.core.E001",
)

E002 = Error(
    _(
        "Oauth2 application for radicale has not been found."
        " Calendar and some other features won't be available."
    ),
    hint=_(
        "Visit :  https://modoboa.readthedocs.io/en/latest/manual_installation/radicale.html#radicale-oauth2"
    ),
    id="modoboa.core.E002",
)


def oauth_app_exists(app_name):
    oauth_application = get_application_model().objects.filter(name=app_name)
    return oauth_application.exists()


@register(deploy=True)
def check_use_tz_enabled(app_configs, **kwargs):
    """Ensure USE_TZ is enabled in settings.py

    When USE_TZ is enabled all date/times are stored in UTC.
    Fixes #1086 - https://github.com/modoboa/modoboa/issues/1086
    """
    errors = []
    if not settings.USE_TZ:
        errors.append(W001)
    return errors


@register(deploy=True)
def check_rsa_private_key_exists(app_configs, **kwargs):
    """
    Ensure an RSA private key exists to enable OIDC.
    """
    msgs = []
    if generate_rsa_private_key(settings.BASE_DIR):
        msgs.append(Info("An RSA private key has been generated for OIDC."))
    return msgs


@register(deploy=True)
def check_secret_files_permissions(app_configs, **kwargs):
    """Ensure other users can't read the secrets of the instance."""
    paths = [
        os.path.join(settings.BASE_DIR, ".env"),
        importlib.import_module(settings.SETTINGS_MODULE).__file__,
    ]
    for path in paths:
        if os.path.exists(path) and os.stat(path).st_mode & 0o007:
            return [W005]
    return []


@register()
def check_password_hasher(app_configs, **kwargs):
    msgs = []
    try:
        hasher = check_for_deprecated_password_schemes()
    except (ProgrammingError, OperationalError):
        # This is probably a fresh install...
        return []
    if hasher:
        msgs.append(W002)
    return msgs


@register()
def check_client_address_source(app_configs, **kwargs):
    forgeable = (
        api_settings.NUM_PROXIES is None
        or "x_forwarded_for.middleware.XForwardedForMiddleware" in settings.MIDDLEWARE
    )
    return [W003] if forgeable else []


@register()
def check_oauth2_validator(app_configs, **kwargs):
    if issubclass(oauth2_settings.OAUTH2_VALIDATOR_CLASS, OAuth2Validator):
        return []
    return [W004]


@register(deploy=True)
def check_dovecot_oauth_app(*args, **kwargs):
    error = []
    if not oauth_app_exists("Dovecot"):
        error.append(E001)
    return error


@register(deploy=True)
def check_radicale_oauth_app(*args, **kwargs):
    if (
        "modoboa.contacts" not in settings.MODOBOA_APPS
        and "modoboa.calendars" not in settings.MODOBOA_APPS
    ):
        return []
    error = []
    if not oauth_app_exists("Radicale"):
        error.append(E002)
    return error
