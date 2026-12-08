"""Utility functions."""

import environ
import os
from packaging.version import parse
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from django.conf import settings
from django.utils.translation import gettext as _

from modoboa.core.extensions import exts_pool
from modoboa.core.password_hashers import get_configured_password_hasher, PasswordHasher
from modoboa.lib import dovecot
from modoboa.lib.api_client import ModoAPIClient
from modoboa.rspamd.utils import get_rspamd_options


def parse_map_file(path):
    """Parse a postfix map file and return values."""
    content = {}
    with open(path) as fp:
        for line in fp:
            if not line or line.startswith("#"):
                continue
            name, value = line.split("=", 1)
            content[name.strip()] = value.strip()
    return content


def check_for_updates():
    """Check if a new version of Modoboa is available."""
    from . import models

    local_config = models.LocalConfig.objects.first()
    client = ModoAPIClient()
    extensions = exts_pool.list_all()
    extensions = [
        {
            "label": "Modoboa",
            "name": "modoboa",
            "description": _("The core part of Modoboa"),
            "version": client.local_core_version,
        }
    ] + extensions
    update_avail = False
    for extension in extensions:
        pkgname = extension["name"].replace("_", "-")
        for api_extension in local_config.api_versions:
            if api_extension["name"] != pkgname:
                continue
            extension["last_version"] = api_extension["version"]
            if parse(api_extension["version"]) > parse(extension["version"]):
                extension["update"] = True
                extension["changelog_url"] = api_extension["url"]
                update_avail = True
                break
    return update_avail, extensions


def write_secret_file(path: str, content: bytes) -> None:
    """Write a file holding secrets, never readable by other users.

    The group keeps read access: some workers run under other users.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    # The mode above only applies when the file is created
    os.fchmod(fd, os.fstat(fd).st_mode & 0o770)
    with os.fdopen(fd, "wb") as fp:
        fp.write(content)


def generate_rsa_private_key(storage_path: str) -> bool:
    """Generate RSA private key for OIDC support.

    :return: False if the key was not generated
    and True if it was."""

    env_path = os.path.join(storage_path, ".env")

    env = environ.Env(OIDC_RSA_PRIVATE_KEY=(str, "NONE"))
    environ.Env.read_env(env_path)

    if env("OIDC_RSA_PRIVATE_KEY") not in ("NONE", ""):
        return False

    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=4096,
    )
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    content = bytes(pem)
    content = content.replace(b"\n", b"\\n")
    lines = []
    if os.path.exists(env_path):
        # Other variables of the file must survive
        with open(env_path, "rb") as fp:
            lines = [
                line
                for line in fp.read().splitlines()
                if not line.startswith(b"OIDC_RSA_PRIVATE_KEY=")
            ]
    lines.append(b'OIDC_RSA_PRIVATE_KEY="' + content + b'"')
    write_secret_file(env_path, b"\n".join(lines) + b"\n")
    return True


def check_for_deprecated_password_schemes() -> Optional[type[PasswordHasher]]:  # NOQA
    """Check if deprecated password scheme is still in use."""
    from modoboa.core import models

    hasher = get_configured_password_hasher()
    if hasher.deprecated:
        return hasher
    deprecated_hashers = PasswordHasher.get_deprecated_password_hashers()
    for dhasher in deprecated_hashers:
        if models.User.objects.is_password_scheme_in_use(dhasher):
            return dhasher
    return None


def add_allowed_hosts(hostnames) -> bool:
    """Register hostnames on the frontend OAuth2 application.

    Returns True if the application was found, False otherwise.
    """
    from oauth2_provider.models import get_application_model

    app = get_application_model().objects.filter(name="modoboa_frontend").first()
    if app is None:
        return False
    redirect_uris = app.redirect_uris.split() if app.redirect_uris else []
    post_logout_redirect_uris = (
        app.post_logout_redirect_uris.split() if app.post_logout_redirect_uris else []
    )
    changed = False
    for hostname in hostnames:
        uri = f"https://{hostname}/login/logged"
        if uri not in redirect_uris:
            redirect_uris.append(uri)
            changed = True
        uri = f"https://{hostname}"
        if uri not in post_logout_redirect_uris:
            post_logout_redirect_uris.append(uri)
            changed = True
    if changed:
        app.redirect_uris = " ".join(redirect_uris)
        app.post_logout_redirect_uris = " ".join(post_logout_redirect_uris)
        app.save()
    return True


def get_capabilities():
    """Return the list of capabilities of this modoboa instance."""
    capabilities = {}
    # Rspamd
    is_rspamd_installed = "modoboa.rspamd" in settings.MODOBOA_APPS
    if is_rspamd_installed:
        rspamd_options = get_rspamd_options()
        capabilities.update({"rspamd": rspamd_options})
    # Amavis
    if "modoboa.amavis" in settings.MODOBOA_APPS:
        capabilities.update({"amavis": {}})
    # IMAP migration
    if "modoboa.imap_migration" in settings.MODOBOA_APPS:
        capabilities.update({"imap_migration": {}})
    # Modoboa Pro promotion (menu entry and presentation)
    from modoboa.parameters import tools as param_tools

    if not param_tools.get_global_parameter("hide_pro_promotion", app="core"):
        capabilities.update({"pro_promotion": {}})
    # Mailbox directories are managed (the deletion dialogs offer to keep them).
    # A remote Dovecot is out of reach: see Mailbox.delete_dir
    if (
        param_tools.get_global_parameter("handle_mailboxes", app="admin")
        and dovecot.get_dovecot_operation_mode() == dovecot.DOVECOT_OPERATION_MODE_CMD
    ):
        capabilities.update({"handle_mailboxes": {}})
    return capabilities
