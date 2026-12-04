"""LDAP related functions."""

import base64
import logging
import os

import ldap
import ldap.modlist as modlist
from ldap.dn import escape_dn_chars
from ldap.filter import escape_filter_chars

from django.conf import settings
from django.utils.encoding import force_bytes, force_str
from django.utils.translation import gettext as _

from modoboa.core import models as core_models
from modoboa.lib.email_utils import split_mailbox
from modoboa.lib.exceptions import InternalError

logger = logging.getLogger("modoboa.ldapsync")

# crypt() rejects this salt, so no password can match
DISABLED_PASSWORD = b"{CRYPT}!"


def create_connection(srv_address, srv_port, config, username, password):
    """Create a new connection with given server."""
    uri = f"{srv_address}:{srv_port}"
    uri = "{}://{}".format("ldaps" if config["ldap_secured"] == "ssl" else "ldap", uri)
    conn = ldap.initialize(uri)
    conn.protocol_version = 3
    conn.set_option(ldap.OPT_X_TLS_DEMAND, True)
    conn.set_option(ldap.OPT_DEBUG_LEVEL, 255)
    conn.set_option(ldap.OPT_REFERRALS, 0)
    conn.simple_bind_s(
        force_str(username if username else config["ldap_sync_bind_dn"]),
        force_str(password if password else config["ldap_sync_bind_password"]),
    )
    return conn


def get_connection(config, username=None, password=None):
    """Get a new connection to the LDAP directory."""
    try:
        conn = create_connection(
            config["ldap_server_address"],
            config["ldap_server_port"],
            config,
            username,
            password,
        )
    except ldap.LDAPError:
        if not config["ldap_enable_secondary_server"]:
            raise
        conn = create_connection(
            config["ldap_secondary_server_address"],
            config["ldap_secondary_server_port"],
            config,
            username,
            password,
        )
    return conn


def get_user_password(user, disable=False):
    """Convert the stored (dovecot formatted) password to a userPassword value."""
    if disable:
        return DISABLED_PASSWORD
    match = user.password_expr.match(user.password)
    scheme, password = match.groups() if match else (None, None)
    if scheme == "PLAIN":
        return force_bytes(password)
    if scheme == "MD5":
        # Stored as an hex digest, LDAP expects the base64 encoded digest
        return b"{MD5}" + base64.b64encode(bytes.fromhex(password))
    if scheme is not None and (scheme.endswith("CRYPT") or scheme == "ARGON2ID"):
        return b"{CRYPT}" + force_bytes(password)
    if scheme in ("SSHA", "SHA256"):
        # Same format on both sides
        return force_bytes(f"{{{scheme}}}{password}")
    # Never pass an unknown scheme through ({SASL} delegates authentication...)
    logger.warning("Unsupported password scheme for %s, LDAP login disabled", user)
    return DISABLED_PASSWORD


def create_ldap_account(user, dn, conn):
    """Create new account."""
    attrs = {
        "objectClass": [
            force_bytes("inetOrgPerson"),
            force_bytes("organizationalPerson"),
        ],
        "uid": [force_bytes(user.username)],
        "sn": [force_bytes(user.last_name)],
        "givenName": [force_bytes(user.first_name)],
        "cn": [force_bytes(user.username)],
        "displayName": [force_bytes(user.fullname)],
        "mail": [force_bytes(user.email), force_bytes(user.secondary_email)],
        "homePhone": [force_bytes(user.phone_number)],
    }
    if user.password:
        attrs["userPassword"] = [get_user_password(user)]
    ldif = modlist.addModlist(attrs)
    try:
        conn.add_s(dn, ldif)
    except ldap.LDAPError as e:
        raise InternalError(_("Failed to create LDAP account: {}").format(e)) from None


def check_if_dn_exists(conn, dn):
    """Check if DN already exists in directory."""
    try:
        res = conn.search_s(
            force_str(dn),
            ldap.SCOPE_SUBTREE,
            force_str("(&(objectClass=inetOrgPerson))"),
        )
        res = res[0][0]
    except ldap.LDAPError:
        return False
    return True


def _account_dn(config, username):
    """Build the account DN, escaping the username to prevent DN injection.

    Without escaping, a username containing DN metacharacters (``,``, ``=``,
    ``+`` ...) could retarget the operation to another directory entry.
    """
    return config["ldap_sync_account_dn_template"] % {"user": escape_dn_chars(username)}


def _move_entry(conn, dn, new_dn):
    str_dn = ldap.dn.str2dn(new_dn)
    conn.rename_s(dn, ldap.dn.dn2str(str_dn[:1]), ldap.dn.dn2str(str_dn[1:]))


def rename_ldap_account(user, config, conn, dn):
    """Move the entry of a renamed account to its new DN.

    If the new DN is already taken (by an entry left over by an older
    version), the old entry is removed or disabled instead.
    Return the old DN if the entry was moved.
    """
    old_dn = _account_dn(config, user.old_username)
    if old_dn == dn or not check_if_dn_exists(conn, old_dn):
        return None
    if check_if_dn_exists(conn, dn):
        remove_ldap_entry(user, config, conn, old_dn)
        return None
    try:
        _move_entry(conn, old_dn, dn)
    except ldap.LDAPError as e:
        raise InternalError(_("Failed to rename LDAP account: {}").format(e)) from None
    return old_dn


def update_ldap_account(user, config):
    """Update existing account."""
    dn = _account_dn(config, user.username)
    conn = get_connection(config)
    old_dn = rename_ldap_account(user, config, conn, dn)
    if not check_if_dn_exists(conn, dn):
        create_ldap_account(user, dn, conn)
        return
    ldif = [
        (ldap.MOD_REPLACE, "uid", force_bytes(user.username)),
        (ldap.MOD_REPLACE, "sn", force_bytes(user.last_name)),
        (ldap.MOD_REPLACE, "givenName", force_bytes(user.first_name)),
        (ldap.MOD_REPLACE, "cn", force_bytes(user.username)),
        (ldap.MOD_REPLACE, "displayName", force_bytes(user.fullname)),
        (ldap.MOD_REPLACE, "mail", force_bytes(user.email)),
        (ldap.MOD_REPLACE, "homePhone", force_bytes(user.phone_number)),
    ]
    if user.password:
        password = get_user_password(user, not user.is_active)
        ldif.append((ldap.MOD_REPLACE, "userPassword", password))
    try:
        conn.modify_s(dn, ldif)
    except ldap.LDAPError as e:
        if old_dn:
            # The database change is rolled back: undo the rename too
            try:
                _move_entry(conn, dn, old_dn)
            except ldap.LDAPError:
                logger.exception("Failed to restore LDAP entry %s", old_dn)
        raise InternalError(_("Failed to update LDAP account: {}").format(e)) from None


def delete_ldap_account(user, config):
    """Delete remote LDAP account."""
    dn = _account_dn(config, user.username)
    conn = get_connection(config)
    if not check_if_dn_exists(conn, dn):
        return
    remove_ldap_entry(user, config, conn, dn)


def remove_ldap_entry(user, config, conn, dn):
    """Delete or disable the given entry, depending on configuration."""
    if config["ldap_sync_delete_remote_account"]:
        try:
            conn.delete_s(dn)
        except ldap.LDAPError as e:
            raise InternalError(
                _("Failed to delete LDAP account: {}").format(e)
            ) from None
    else:
        password = get_user_password(user, True)
        ldif = [(ldap.MOD_REPLACE, "userPassword", password)]
        try:
            conn.modify_s(dn, ldif)
        except ldap.LDAPError as e:
            raise InternalError(
                _("Failed to disable LDAP account: {}").format(e)
            ) from None


def find_user_groups(conn, config, dn, entry):
    """Retrieve groups for given user."""
    condition = (
        config["ldap_is_active_directory"]
        or config["ldap_group_type"] == "groupofnames"
    )
    if condition:
        flt = f"(member={escape_filter_chars(dn)})"
    elif config["ldap_group_type"] == "posixgroup":
        uid = escape_filter_chars(force_str(entry["uid"][0]))
        flt = f"(memberUid={uid})"

    result = conn.search_s(config["ldap_groups_search_base"], ldap.SCOPE_SUBTREE, flt)
    groups = []
    for dn, _entry in result:
        if not dn:
            continue
        groups.append(dn.split(",")[0].split("=")[1])
    return groups


def user_is_disabled(config, entry):
    """Check if LDAP user is disabled or not."""
    if config["ldap_is_active_directory"]:
        if "userAccountControl" in entry:
            value = int(force_str(entry["userAccountControl"][0]))
            return value == 514
    # FIXME: is there a way to detect a disabled user with OpenLDAP?
    return False


def import_accounts_from_ldap(config):
    """Import user accounts from LDAP directory."""
    conn = get_connection(config)
    result = conn.search_s(
        config["ldap_import_search_base"],
        ldap.SCOPE_SUBTREE,
        config["ldap_import_search_filter"],
    )
    admin_groups = config["ldap_admin_groups"].split(";")
    for dn, entry in result:
        if dn is None:
            continue
        role = "SimpleUsers"
        groups = find_user_groups(conn, config, dn, entry)
        for grp in admin_groups:
            if grp.strip() in groups:
                role = "DomainAdmins"
                break
        username = force_str(entry[config["ldap_import_username_attr"]][0])
        lpart, domain = split_mailbox(username)
        if domain is None:
            # Try to find associated email
            email = None
            for attr in ["mail", "userPrincipalName"]:
                if attr in entry:
                    email = force_str(entry[attr][0])
                    break
            if email is None:
                if grp == "SimpleUsers":
                    print(f"Skipping {dn} because no email found")
                    continue
            else:
                username = email
        defaults = {
            "username": username.lower(),
            "is_local": False,
            "language": settings.LANGUAGE_CODE,
        }
        user, created = core_models.User.objects.get_or_create(
            username__iexact=username, defaults=defaults
        )
        if created:
            core_models.populate_callback(user, role)

        attr_map = {"first_name": "givenName", "email": "mail", "last_name": "sn"}
        for attr, ldap_attr in attr_map.items():
            if ldap_attr in entry:
                setattr(user, attr, force_str(entry[ldap_attr][0]))
            user.is_active = not user_is_disabled(config, entry)
            user.save()

        # FIXME: handle delete and rename operations?


def build_ldap_uri(config, node=""):
    """Building LDAP uris for dovecot conf"""
    if node:
        node += "_"
    return "{}://{}:{}".format(
        "ldaps" if config["ldap_secured"] == "ssl" else "ldap",
        config[f"ldap_{node}server_address"],
        config[f"ldap_{node}server_port"],
    )


def _check_dovecot_conf_value(name, value):
    """Reject values that could inject directives into the generated file."""
    if any(c in value for c in ("\r", "\n", "\x00")):
        raise InternalError(
            _("LDAP parameter {} contains forbidden characters").format(name)
        )


def update_dovecot_config_file(config):
    """Update dovecot configuration file from LDAP parameters."""
    conf_file = config["ldap_dovecot_conf_file"]
    _check_dovecot_conf_value("ldap_dovecot_conf_file", conf_file)
    if not os.path.isabs(conf_file) or not conf_file.endswith(".conf"):
        raise InternalError(
            _("ldap_dovecot_conf_file must be an absolute path ending with '.conf'")
        )

    # Hosts conf
    uris = build_ldap_uri(config)
    if config["ldap_enable_secondary_server"]:
        uris += " " + build_ldap_uri(config, "secondary")

    # Auth conf
    bind_dn = config["ldap_bind_dn"]
    bind_pwd = config["ldap_bind_password"]

    # Search conf
    base = config["ldap_search_base"]
    user_filter = config["ldap_search_filter"].replace("(user)s", "u")

    for name, value in (
        ("uris", uris),
        ("ldap_bind_dn", bind_dn),
        ("ldap_bind_password", bind_pwd),
        ("ldap_search_base", base),
        ("ldap_search_filter", user_filter),
    ):
        _check_dovecot_conf_value(name, value)
    # The dn/dnpass values are quoted below: a quote would break out
    if '"' in bind_dn or "'" in bind_pwd:
        raise InternalError(
            _("LDAP bind DN and password cannot contain quote characters")
        )

    with open(conf_file, "w") as fp:
        fp.write(
            f"""uris = {uris}
dn = "{bind_dn}"
dnpass = '{bind_pwd}'
base = {base}
user_filter = {user_filter}
pass_filter = {user_filter}
"""
        )
