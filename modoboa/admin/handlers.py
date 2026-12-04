"""Django signal handlers for admin."""

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import signals
from django.dispatch import receiver
from django.utils.translation import gettext as _

import django_rq

from modoboa.core import models as core_models, signals as core_signals
from modoboa.lib import exceptions, permissions, signals as lib_signals
from modoboa.lib.email_utils import split_mailbox
from modoboa.parameters import tools as param_tools
from . import jobs, lib, models, postfix_maps, signals as admin_signals


# The audit trail is filtered by domain name for domain administrators:
# keep the history of a renamed domain, hide the one of a deleted domain
# from whoever creates a domain with the same name later.
@receiver(signals.post_save, sender=models.Domain)
def rename_domain_in_audit_trail(sender, instance, **kwargs):
    if kwargs.get("created") or instance.oldname == instance.name:
        return
    core_models.Log.objects.filter(domain=instance.oldname).update(domain=instance.name)


@receiver(signals.post_delete, sender=models.Domain)
def hide_audit_trail_of_deleted_domain(sender, instance, **kwargs):
    name = instance.name
    # On commit: entries written during the deletion (cascade, the domain
    # itself) must be hidden too. Entries stay readable by super admins.
    transaction.on_commit(
        lambda: core_models.Log.objects.filter(domain=name).update(domain="")
    )


@receiver(signals.post_save, sender=models.Domain)
def update_domain_mxs_and_mailboxes(sender, instance, **kwargs):
    """Update associated MXs and mailboxes."""
    if kwargs.get("created"):
        return
    instance.mailbox_set.filter(use_domain_quota=True).update(
        quota=instance.default_mailbox_quota
    )
    if instance.old_mail_homes is None:
        return
    qset = models.Quota.objects.filter(username__contains=f"@{instance.oldname}")
    for q in qset:
        username = q.username.replace(f"@{instance.oldname}", f"@{instance.name}")
        models.Quota.objects.create(
            username=username, bytes=q.bytes, messages=q.messages
        )
        q.delete()
    for mb in instance.mailbox_set.select_related("user"):
        mb.rename_dir(instance.old_mail_homes[mb.pk])
        lib.rename_account_of_mailbox(mb, f"{mb.address}@{instance.oldname}")
    # FIXME: could be replaced by
    # .update(address=Concat("local_part", Value(instance.name)))
    # if the local_part was stored aside the address...
    for alias in instance.alias_set.all():
        alias.address = "{}@{}".format(alias.address.split("@", 1)[0], instance.name)
        alias.save(update_fields=["address"])


@receiver(signals.post_save, sender=models.DomainAlias)
def manage_alias_for_domainalias(sender, instance, **kwargs):
    """Create or update the dedicated alias for domain alias."""
    created = kwargs.get("created")
    if (
        not created
        and instance.oldname == instance.name
        and instance.old_target_id == instance.target_id
    ):
        return
    if models.Domain.objects.filter(name=instance.name).exists():
        # Never turn an existing domain into an alias
        return
    alias = None
    if not created:
        alias = lib.get_domainalias_internal_aliases(instance.oldname).first()
    # Remove any stale record left behind for the new name
    stale = lib.get_domainalias_internal_aliases(instance.name)
    if alias is not None:
        stale = stale.exclude(pk=alias.pk)
    stale.delete()
    if alias is None:
        lib.create_domainalias_internal_alias(instance.name, instance.target.name)
        return
    alias.address = f"@{instance.name}"
    alias.save(update_fields=["address"])
    alias.aliasrecipient_set.update(address=f"@{instance.target.name}")


@receiver(signals.post_save, sender=models.Domain)
def update_aliases_for_domainaliases(sender, instance, **kwargs):
    """Make the aliases of domain aliases follow a renamed target."""
    if kwargs.get("created") or instance.oldname == instance.name:
        return
    addresses = [
        f"@{name}" for name in instance.domainalias_set.values_list("name", flat=True)
    ]
    models.AliasRecipient.objects.filter(
        alias__address__in=addresses, alias__internal=True, alias__domain__isnull=True
    ).update(address=f"@{instance.name}")


@receiver(signals.post_delete, sender=models.DomainAlias)
def remove_alias_for_domainalias(sender, instance, **kwargs):
    """Remove the alias associated to domain alias."""
    lib.get_domainalias_internal_aliases(instance.name).delete()


@receiver(signals.post_save, sender=models.Mailbox)
def manage_alias_for_mailbox(sender, instance, **kwargs):
    """Create or update a "self alias" for mailbox (catchall)."""
    if kwargs.get("created"):
        alias, created = models.Alias.objects.get_or_create(
            address=instance.full_address,
            domain=instance.domain,
            internal=True,
            defaults={"enabled": instance.user.enabled},
        )
        models.AliasRecipient.objects.create(
            address=instance.full_address, alias=alias, r_mailbox=instance
        )
        return
    old_address = getattr(instance, "old_full_address", None)
    if old_address is None or old_address == instance.full_address:
        return
    # Update old self alias
    alr = models.AliasRecipient.objects.get(
        alias__address=old_address,
        address=old_address,
        r_mailbox=instance,
        alias__internal=True,
    )
    alr.address = instance.full_address
    alr.save()
    alr.alias.address = instance.full_address
    alr.alias.domain = instance.domain
    alr.alias.save()

    # Update AliasRecipient instances
    instance.aliasrecipient_set.filter(alias__internal=False).update(
        address=instance.full_address
    )


@receiver(signals.pre_delete, sender=models.Mailbox)
def mailbox_deleted_handler(sender, **kwargs):
    """``Mailbox`` pre_delete signal receiver.

    In order to properly handle deletions (ie. we don't want to leave
    orphan records into the db), we define this custom receiver.

    It manually removes the mailbox from the aliases it is linked to
    and then remove all empty aliases.
    """
    from modoboa.lib.permissions import ungrant_access_to_object

    mb = kwargs["instance"]
    ungrant_access_to_object(mb)
    for ralias in mb.aliasrecipient_set.select_related("alias"):
        alias = ralias.alias
        ralias.delete()
        if not alias.aliasrecipient_set.exists():
            alias.delete()
    models.Quota.objects.filter(username=mb.full_address).delete()
    request = lib_signals.get_request()
    if request:
        if not request.localconfig.parameters.get_value(
            "handle_mailboxes", raise_exception=False
        ):
            return
        keepdir = getattr(request, "_keepdir", None)
        if keepdir is None:
            keepdir = request.POST.get("keepdir", "false") == "true"
        if keepdir:
            return
        mb.delete_dir()
    else:
        # Management command context
        localconfig = core_models.LocalConfig.objects.first()
        if not localconfig.parameters.get_value(
            "handle_mailboxes", raise_exception=False
        ):
            return
        mb.delete_dir()


@receiver(signals.post_delete, sender=models.Mailbox)
def remove_alias_for_mailbox(sender, instance, **kwargs):
    """Remove "self alias" for this mailbox."""
    models.Alias.objects.filter(address=instance.full_address).delete()


def replace_acl_identifier(address: str, new_address: str | None = None) -> None:
    """Update the folders shared with an address, once the change is saved.

    Left as is, a new account created with this address would get the
    access.
    """
    owners = list(
        models.UserShare.objects.filter(to_user=address).values_list(
            "from_user", flat=True
        )
    )
    if not owners:
        return
    new = f"user={new_address}" if new_address else None
    transaction.on_commit(
        lambda: django_rq.get_queue("dovecot").enqueue(
            jobs.replace_acl_identifier, owners, f"user={address}", new
        )
    )


@receiver(signals.pre_delete, sender=models.Mailbox)
def remove_mailbox_shares(sender, instance, **kwargs):
    """Remove the shares made by or with a deleted mailbox."""
    address = instance.full_address
    # Dovecot can't update them anymore: the owner is gone
    models.UserShare.objects.filter(from_user=address).delete()
    models.AnyoneShare.objects.filter(from_user=address).delete()
    replace_acl_identifier(address)


def rename_shares(old_address: str, address: str) -> None:
    """Follow the address change of a mailbox in the shares."""
    # Entries left by a former owner of the new address
    models.UserShare.objects.filter(from_user=address).delete()
    models.AnyoneShare.objects.filter(from_user=address).delete()
    # ACL files are stored with the mailbox, only the dictionary changes
    models.UserShare.objects.filter(from_user=old_address).update(from_user=address)
    models.AnyoneShare.objects.filter(from_user=old_address).update(from_user=address)
    replace_acl_identifier(old_address, address)


@receiver(signals.post_save, sender=models.Mailbox)
def rename_mailbox_shares(sender, instance, created, **kwargs):
    old_address = getattr(instance, "old_full_address", None)
    if created or old_address is None or old_address == instance.full_address:
        return
    rename_shares(old_address, instance.full_address)


@receiver(signals.post_save, sender=models.Domain)
def rename_domain_shares(sender, instance, created, **kwargs):
    """Mailboxes are not saved when their domain is renamed."""
    if created or instance.old_mail_homes is None:
        return
    for mailbox in instance.mailbox_set.all():
        rename_shares(f"{mailbox.address}@{instance.oldname}", mailbox.full_address)


@receiver(core_signals.register_postfix_maps)
def register_postfix_maps(sender, **kwargs):
    """Register admin map files."""
    return [
        postfix_maps.DomainsMap,
        postfix_maps.DomainsAliasesMap,
        postfix_maps.AliasesMap,
        postfix_maps.MaintainMap,
        postfix_maps.SenderLoginMap,
    ]


@receiver(core_signals.account_auto_created)
def account_auto_created(sender, user, **kwargs):
    """New account has been auto-created, build the rest."""
    if not param_tools.get_global_parameter("auto_create_domain_and_mailbox"):
        return
    localpart, domname = split_mailbox(user.username)
    if user.role != "SimpleUsers" and domname is None:
        return
    sadmins = core_models.User.objects.filter(is_superuser=True)
    try:
        domain = models.Domain.objects.get(name=domname)
    except models.Domain.DoesNotExist:
        label = lib.check_if_domain_exists(
            domname, [(models.DomainAlias, _("domain alias"))]
        )
        if label is not None:
            return
        domain = models.Domain(name=domname, enabled=True, default_mailbox_quota=0)
        domain.save(creator=sadmins[0])
        for su in sadmins[1:]:
            permissions.grant_access_to_object(su, domain)
    qset = models.Mailbox.objects.filter(domain=domain, address=localpart)
    if not qset.exists():
        mb = models.Mailbox(
            address=localpart, domain=domain, user=user, use_domain_quota=True
        )
        mb.set_quota(override_rules=True)
        mb.save(creator=sadmins[0])
        user.email = mb.full_address
        user.save(update_fields=["email"])
        for su in sadmins[1:]:
            permissions.grant_access_to_object(su, mb)


@receiver(core_signals.account_exported)
def export_admin_domains(sender, user, **kwargs):
    """Export administered domains too."""
    result = [user.mailbox.quota] if hasattr(user, "mailbox") else [""]
    if user.role != "DomainAdmins":
        return result
    return result + [dom.name for dom in models.Domain.objects.get_for_admin(user)]


@receiver(core_signals.account_imported)
def import_account_mailbox(sender, user, account, row, **kwargs):
    """Handle extra fields when an account is imported.

    Expected fields:

    email address; quota; [domain; ...]

    :param User user: user importing the account
    :param User account: account being imported
    :param list rom: list of fields (strings)
    """
    account.email = row[0].strip().lower()
    if account.email:
        mailbox, domname = split_mailbox(account.email)
        domain = models.Domain.objects.filter(name=domname).first()
        if not domain:
            raise exceptions.BadRequest(
                _("Account import failed (%s): domain does not exist")
                % account.username
            )
        if not user.can_access(domain):
            raise exceptions.PermDeniedException
        core_signals.can_create_object.send(
            sender="import", context=user, klass=models.Mailbox
        )
        core_signals.can_create_object.send(
            sender="import", context=domain, object_type="mailboxes"
        )
        account.save()
        if len(row) == 1:
            quota = None
        else:
            try:
                quota = int(row[1].strip())
            except ValueError:
                raise exceptions.BadRequest(
                    _("Account import failed (%s): wrong quota value")
                    % account.username
                ) from None
        use_domain_quota = True if not quota else False
        mb = models.Mailbox(
            address=mailbox,
            domain=domain,
            user=account,
            use_domain_quota=use_domain_quota,
        )
        mb.set_quota(quota, override_rules=user.has_perm("admin.change_domain"))
        mb.save(creator=user)
    if account.role == "DomainAdmins":
        for domname in row[2:]:
            try:
                dom = models.Domain.objects.get(name=domname.strip())
            except models.Domain.DoesNotExist:
                continue
            if not user.can_access(dom):
                raise exceptions.PermDeniedException
            dom.add_admin(account)


@receiver(core_signals.account_role_changed)
def grant_access_to_all_objects(sender, account, role, **kwargs):
    """Grant all permissions if new role is SuperAdmin."""
    if role != "SuperAdmins":
        return
    querysets = [
        core_models.User.objects.all(),
        models.Domain.objects.all(),
        models.DomainAlias.objects.all(),
        models.Mailbox.objects.all(),
        models.Alias.objects.filter(internal=False),
    ]
    # All or nothing: a partially promoted super admin would silently
    # lack access to some objects.
    with transaction.atomic():
        for queryset in querysets:
            permissions.grant_access_to_objects(
                account, queryset, ContentType.objects.get_for_model(queryset.model)
            )


@receiver(admin_signals.import_object)
def get_import_func(sender, objtype, **kwargs):
    """Return function used to import objtype."""
    if objtype == "domain":
        return lib.import_domain
    elif objtype == "domainalias":
        return lib.import_domainalias
    elif objtype == "account":
        return lib.import_account
    elif objtype == "alias":
        return lib.import_alias
    elif objtype == "forward":
        return lib.import_forward
    elif objtype == "dlist":
        return lib.import_dlist
    return None


@receiver(signals.post_save, sender=core_models.User)
def disable_aliases_on_account_disabled(sender, instance, created, **kwargs):
    """Make sure aliases of a disabled account are also disabled."""
    if created or not hasattr(instance, "mailbox") or instance.is_active:
        return
    for alr in instance.mailbox.aliasrecipient_set.all().select_related("alias"):
        if alr.alias.recipients_count == 1:
            alr.alias.enabled = False
            alr.alias.save()
