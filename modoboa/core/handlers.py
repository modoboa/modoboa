"""Modoboa core signal handlers."""

import logging
import threading

from reversion import revisions as reversion

from django.contrib.sites import models as sites_models
from django.db.models import signals
from django.dispatch import receiver
from django.utils import translation
from django.utils.text import capfirst
from django.utils.translation import gettext as _

from modoboa.core.utils import check_for_deprecated_password_schemes
from modoboa.lib import exceptions, permissions
from modoboa.lib.signals import get_request
from . import models, signals as core_signals, utils
from .loggers import audit


def _log_change(obj, verb: str, request) -> None:
    """Log a change of an object tracked by reversion.

    The message is always written in English (syslog, mixed-language
    admins): the translated label comes from the action catalog at display.
    """
    with translation.override("en"):
        object_type = capfirst(obj._meta.verbose_name)
    author = f"user {request.user.username}" if request else "management command"
    meta = obj._meta
    logging.getLogger("modoboa.admin").info(
        f"{object_type} '{obj}' {verb} by {author}",
        extra=audit(f"{meta.app_label}.{meta.model_name}.{verb}", request, obj=obj),
    )


# Objects created inside the current revision block. Counting versions is
# not enough: objects created outside of any revision (jobs, imports) have
# no version yet when they are first modified.
_created_objects = threading.local()


@receiver(signals.post_save)
def track_object_creation(sender, instance, created, **kwargs):
    if created and reversion.is_active() and reversion.is_registered(sender):
        if not hasattr(_created_objects, "keys"):
            _created_objects.keys = set()
        _created_objects.keys.add((sender, instance.pk))


@receiver(signals.post_save, sender=models.User)
def revoke_tokens_of_disabled_account(sender, instance, **kwargs):
    if not instance.is_active:
        instance.revoke_oauth2_tokens()


@receiver(signals.post_save, sender=models.User)
def rename_mail_logins(sender, instance, created, **kwargs):
    """Mail logins are keyed by username: follow renames."""
    if created or instance.old_username == instance.username:
        return
    models.MailLogin.objects.filter(username=instance.username).delete()
    models.MailLogin.objects.filter(username=instance.old_username).update(
        username=instance.username
    )


@receiver(signals.post_delete, sender=models.User)
def delete_mail_logins(sender, instance, **kwargs):
    """A new account with the same name must not inherit them."""
    models.MailLogin.objects.filter(username=instance.username).delete()


@receiver(reversion.post_revision_commit)
def post_revision_commit(sender, **kwargs):
    """Custom post-revision hook.

    We want to track all creations and modifications of admin. objects
    (alias, mailbox, user, domain, domain alias, etc.) so we use
    django-reversion for that.

    """
    request = get_request()
    created = getattr(_created_objects, "keys", set())
    # ponytail: keys left by a rolled back revision are only dropped here;
    # harmless unless a pk is reused by the next revision of the thread.
    _created_objects.keys = set()
    for version in kwargs["versions"]:
        obj = version.object
        if obj is None:
            continue
        verb = "created" if (obj.__class__, obj.pk) in created else "modified"
        _log_change(obj, verb, request)


@receiver(signals.post_delete)
def log_object_removal(sender, instance, **kwargs):
    """Custom post-delete hook.

    We want to know who was responsible for an object deletion, even when
    the object never had a version (created by a job, for example).
    """
    if reversion.is_registered(sender):
        _log_change(instance, "deleted", get_request())


def create_local_config(sender, **kwargs):
    """Create local config if needed."""
    using = kwargs.get("using")
    if using != "default":
        return
    if models.LocalConfig.objects.using(kwargs["using"]).exists():
        return
    models.LocalConfig.objects.create(site=sites_models.Site.objects.get_current())


@receiver(core_signals.account_role_changed)
def log_role_change(sender, account, role, **kwargs):
    """Log role changes: a new super administrator must not go unnoticed."""
    request = get_request()
    author = f"user {request.user.username}" if request else "management command"
    # Sent before the change: account.role is still the previous role
    extra = audit(
        "core.user.role_changed",
        request,
        obj=account,
        role=role,
        previous_role=account.role,
    )
    if role == "SuperAdmins":
        # Not a super administrator yet: keep it private like their activity
        extra["audit"]["domain"] = ""
    logging.getLogger("modoboa.admin").info(
        f"Role of '{account}' changed from {account.role} to {role} by {author}",
        extra=extra,
    )


@receiver(signals.pre_delete, sender=models.User)
def update_permissions(sender, instance, **kwargs):
    """Permissions cleanup."""
    request = get_request()
    # request migth be None (management command context)
    from_user = request.user if request else None
    if from_user is not None:
        if from_user == instance:
            raise exceptions.PermDeniedException(_("You can't delete your own account"))

        if not from_user.can_access(instance):
            raise exceptions.PermDeniedException

    # We send an additional signal before permissions are removed
    core_signals.account_deleted.send(sender="update_permissions", user=instance)
    # Change ownership of existing objects
    owner = permissions.get_object_owner(instance)
    if owner is None or owner == instance:
        # The default admin owns itself: fall back on the user asking for
        # the removal, then (inside transfer_ownership) on any other
        # active super admin.
        owner = from_user
    permissions.transfer_ownership(instance, owner)
    # Remove existing permissions on this user
    permissions.ungrant_access_to_object(instance)


@receiver(core_signals.get_top_notifications)
def check_for_new_versions(sender, include_all: bool, **kwargs) -> list:
    """Check if new versions are available."""
    request = get_request()
    if not request.user.is_superuser:
        return []
    result = []
    status, extensions = utils.check_for_updates()
    if status:
        result += [
            {
                "id": "newversionavailable",
                "text": _("One or more updates are available"),
                "color": "info",
                "url": "/admin/information",
                "target": "admin",
            }
        ]
    elif include_all:
        result += [{"id": "newversionavailable"}]
    hasher = check_for_deprecated_password_schemes()
    if hasher:
        result += [
            {
                "id": "deprecatedpasswordscheme",
                "text": _("You are still using a deprecated password scheme (%s)")
                % hasher.name,
                "color": "warning",
                "url": "/admin/information",
                "target": "admin",
            }
        ]
    return result
