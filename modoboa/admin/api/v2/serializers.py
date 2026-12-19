"""Admin API v2 serializers."""

import ipaddress
import os

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core import validators as dj_validators
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _

from django.contrib.auth import password_validation
from django.contrib.auth.models import Permission

from rest_framework import serializers

from modoboa.admin import signals as admin_signals
from modoboa.admin.api.v1 import serializers as v1_serializers
from modoboa.core import models as core_models, signals as core_signals
from modoboa.lib import email_utils
from modoboa.lib import exceptions as lib_exceptions
from modoboa.lib import fields as lib_fields
from modoboa.lib import validators, web_utils
from modoboa.lib.permissions import get_object_owner
from modoboa.lib.sysutils import exec_cmd
from modoboa.parameters import tools as param_tools
from modoboa.limits import constants as limits_constants
from modoboa.limits import models as limits_models
from modoboa.limits.lib import allocate_resources_from_user
from modoboa.transport import models as transport_models
from modoboa.transport.api.v2 import serializers as transport_serializers

from ... import constants, lib, models


class CreateDomainAdminSerializer(serializers.Serializer):
    """Sub serializer for domain administrator creation."""

    username = serializers.CharField()
    password = serializers.CharField(required=False)
    with_mailbox = serializers.BooleanField(default=False)
    with_aliases = serializers.BooleanField(default=False)

    def validate_username(self, value):
        """Lower case username, like for the other accounts."""
        return value.lower()


class DomainResourceSerializer(serializers.ModelSerializer):
    """Serializer for domain resource."""

    class Meta:
        fields = ("name", "label", "max_value", "current_value", "usage")
        model = limits_models.DomainObjectLimit


class DomainSerializer(v1_serializers.DomainSerializer):
    """Domain serializer for v2 API."""

    domain_admin = CreateDomainAdminSerializer(required=False, write_only=True)
    transport = transport_serializers.TransportSerializer(required=False)

    class Meta(v1_serializers.DomainSerializer.Meta):
        fields = v1_serializers.DomainSerializer.Meta.fields + (
            "domain_admin",
            "transport",
            "opened_alarms_count",
            "sent_messages",
            "sent_messages_in_percent",
            "last_dns_check_execution",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._plugin_field_names: set[str] = set()
        responses = admin_signals.extra_domain_serializer_fields.send(
            sender=self.__class__
        )
        for _receiver, fields in responses:
            if not fields:
                continue
            for name, field in fields.items():
                self.fields[name] = field
                self._plugin_field_names.add(name)
        if not param_tools.get_global_parameter("enable_domain_limits", app="limits"):
            return
        self.fields["resources"] = DomainResourceSerializer(
            many=True, source="domainobjectlimit_set", required=False
        )

    def _pop_plugin_data(self, validated_data: dict) -> dict:
        return {
            name: validated_data.pop(name)
            for name in self._plugin_field_names
            if name in validated_data
        }

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        responses = admin_signals.extra_domain_serializer_data.send(
            sender=self.__class__, domain=instance
        )
        for _receiver, data in responses:
            if data:
                representation.update(data)
        return representation

    def validate_enable_dkim(self, value):
        """Check prerequisites."""
        if not value:
            return value
        storage_dir = param_tools.get_global_parameter("dkim_keys_storage_dir")
        if not storage_dir:
            raise ValidationError(_("DKIM keys storage directory not configured"))
        return value

    def validate(self, data):
        result = super().validate(data)
        dtype = data.get("type", "domain")
        if dtype == "relaydomain" and not data.get("transport"):
            raise serializers.ValidationError(
                {"transport": _("This field is required")}
            )
        elif dtype == "domain" and data.get("transport"):
            raise serializers.ValidationError(
                {"transport": _("This field is valid when type is relaydomain")}
            )
        user = self.context["request"].user
        if user.role == "Resellers":
            limit = user.userobjectlimit_set.get(name="quota")
            if limit.max_value != 0:
                quota = data["quota"]
                msg = _("You can't define an unlimited quota.")
                if quota == 0:
                    raise serializers.ValidationError({"quota": msg})
                default_mailbox_quota = data["default_mailbox_quota"]
                if default_mailbox_quota == 0:
                    raise serializers.ValidationError({"default_mailbox_quota": msg})
        return result

    def create(self, validated_data):
        """Create administrator and other stuff if needed."""
        domain_admin = validated_data.pop("domain_admin", None)
        transport_def = validated_data.pop("transport", None)
        plugin_data = self._pop_plugin_data(validated_data)
        domain = super().create(validated_data)
        if domain.enable_dkim:
            domain.generate_dkim_key()
        if transport_def:
            transport = transport_models.Transport(**transport_def)
            transport.pattern = domain.name
            transport.save()
            domain.transport = transport
            domain.save()
        if not domain_admin:
            admin_signals.domain_post_create_via_api.send(
                sender=self.__class__,
                domain=domain,
                plugin_data=plugin_data,
                request=self.context.get("request"),
            )
            return domain

        # 0. Check user limit
        user = self.context["request"].user
        core_signals.can_create_object.send(
            self.__class__, context=user, object_type="domain_admins"
        )
        # 1. Create a domain administrator
        username = "{}@{}".format(domain_admin["username"], domain.name)
        if core_models.User.objects.filter(username__iexact=username).exists():
            raise lib_exceptions.Conflict(_("User '%s' already exists") % username)
        core_signals.can_create_object.send(
            self.__class__, context=user, klass=models.Mailbox
        )
        da = core_models.User(username=username, email=username, is_active=True)
        password = domain_admin.get("password")
        if password is None:
            password = param_tools.get_global_parameter("default_password", app="core")
        da.set_password(password)
        da.save()
        da.role = "DomainAdmins"
        da.post_create(user)

        # 2. Create mailbox if needed
        if domain_admin["with_mailbox"]:
            dom_admin_username = domain_admin["username"]
            mb = models.Mailbox(
                address=dom_admin_username,
                domain=domain,
                user=da,
                use_domain_quota=True,
            )
            mb.set_quota(override_rules=user.has_perm("admin.change_domain"))
            mb.save(creator=user)

            # 3. Create aliases if needed
            condition = (
                domain.type == "domain"
                and domain_admin["with_aliases"]
                and dom_admin_username != "postmaster"
            )
            if condition:
                core_signals.can_create_object.send(
                    self.__class__, context=user, klass=models.Alias
                )
                address = f"postmaster@{domain.name}"
                alias = models.Alias.objects.create(
                    address=address, domain=domain, enabled=True
                )
                alias.set_recipients([mb.full_address])
                alias.post_create(user)

        domain.add_admin(da)
        admin_signals.domain_post_create_via_api.send(
            sender=self.__class__,
            domain=domain,
            plugin_data=plugin_data,
            request=self.context.get("request"),
        )
        return domain

    def update(self, instance, validated_data):
        """Update domain and create/update transport."""
        transport_def = validated_data.pop("transport", None)
        resources = validated_data.pop("domainobjectlimit_set", None)
        plugin_data = self._pop_plugin_data(validated_data)
        instance = super().update(instance, validated_data)
        if (
            instance._loaded_values.get("enable_dkim") != instance.enable_dkim
            and instance.enable_dkim
        ) or (
            instance._loaded_values.get("dkim_key_length") != instance.dkim_key_length
        ):
            instance.generate_dkim_key()
        if transport_def and instance.type == "relaydomain":
            transport = getattr(instance, "transport", None)
            created = False
            if transport:
                for key, value in transport_def.items():
                    setattr(instance, key, value)
                transport._settings = transport_def["_settings"]
            else:
                transport = transport_models.Transport(**transport_def)
                created = True
            transport.pattern = instance.name
            transport.save()
            if created:
                instance.transport = transport
                instance.save()
        if resources:
            for resource in resources:
                instance.domainobjectlimit_set.filter(name=resource["name"]).update(
                    max_value=resource["max_value"]
                )
        admin_signals.domain_post_update_via_api.send(
            sender=self.__class__,
            domain=instance,
            plugin_data=plugin_data,
            request=self.context.get("request"),
        )
        return instance


class DeleteDomainSerializer(serializers.Serializer):
    """Serializer used with delete operation."""

    keep_folder = serializers.BooleanField(default=False)


class DomainBulkDeleteSerializer(serializers.Serializer):
    """Serializer used with bulk delete operation."""

    ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)
    keep_folder = serializers.BooleanField(default=False)


class AdminGlobalParametersSerializer(serializers.Serializer):
    """A serializer for global parameters."""

    # Domain settings
    enable_mx_checks = serializers.BooleanField(default=True)
    valid_mxs = serializers.CharField(default="", allow_blank=True)
    domains_must_have_authorized_mx = serializers.BooleanField(default=False)
    enable_ipv6_mx_checks = serializers.BooleanField(default=True)
    enable_spf_checks = serializers.BooleanField(default=True)
    enable_dkim_checks = serializers.BooleanField(default=True)
    enable_dmarc_checks = serializers.BooleanField(default=True)
    dmarc_check_is_critical = serializers.BooleanField(default=True)
    enable_autoconfig_checks = serializers.BooleanField(default=True)
    enable_dns_notifications = serializers.BooleanField(default=True)
    custom_dns_server = serializers.IPAddressField(allow_blank=True, allow_null=True)
    enable_dnsbl_checks = serializers.BooleanField(default=True)
    dkim_keys_storage_dir = serializers.CharField(allow_blank=True, allow_null=True)
    dkim_default_key_length = serializers.ChoiceField(
        default=2048, choices=constants.DKIM_KEY_LENGTHS
    )
    default_domain_quota = serializers.IntegerField(default=0)
    default_domain_message_limit = serializers.IntegerField(
        required=False, allow_null=True
    )

    # Mailboxes settings
    handle_mailboxes = serializers.BooleanField(default=False)
    default_mailbox_quota = serializers.IntegerField(default=0)
    default_mailbox_message_limit = serializers.IntegerField(
        required=False, allow_null=True
    )
    auto_account_removal = serializers.BooleanField(default=False)
    auto_create_domain_and_mailbox = serializers.BooleanField(default=True)
    create_alias_on_mbox_rename = serializers.BooleanField(default=False)

    # Aliases settings
    alias_can_target_any_domain = serializers.BooleanField(default=True)
    alias_target_block_list = serializers.CharField(required=False, allow_null=True)
    alias_target_allow_list = serializers.CharField(required=False, allow_null=True)

    def validate_default_domain_quota(self, value):
        """Ensure quota is a positive integer."""
        if value < 0:
            raise serializers.ValidationError(_("Must be a positive integer"))
        return value

    def validate_default_mailbox_quota(self, value):
        """Ensure quota is a positive integer."""
        if value < 0:
            raise serializers.ValidationError(_("Must be a positive integer"))
        return value

    def validate_dkim_keys_storage_dir(self, value):
        """Check that directory exists."""
        if value:
            code, output = exec_cmd(["which", "openssl"])
            if code:
                raise serializers.ValidationError(
                    _("openssl not found, please make sure it is installed.")
                )
            if not os.path.exists(value):
                raise serializers.ValidationError(_("Directory not found."))
        return value

    def validate_valid_mxs(self, value):
        """Make sure it only contains IP addresses."""
        if not value:
            return value
        try:
            [ipaddress.ip_network(v.strip()) for v in value.split() if v.strip()]
        except ValueError:
            raise serializers.ValidationError(
                _("This field only allows valid IP addresses (or networks)")
            ) from None
        return value

    def validate_auto_create_domain_and_mailbox(self, value):
        """
        Make sure the option does not get deactivated
        while imap migration is enabled.
        """
        if not value and param_tools.get_global_parameter(
            "enabled_imapmigration", "imap_migration"
        ):
            raise serializers.ValidationError(
                _("Please disable imap migration before disabling this option.")
            )
        return value

    def validate(self, data):
        """Check MX options."""
        condition = (
            data.get("enable_mx_checks")
            and data.get("domains_must_have_authorized_mx")
            and not data.get("valid_mxs")
        )
        if condition:
            raise serializers.ValidationError(
                {"valid_mxs": _("Define at least one authorized network / address")}
            )
        if not data.get("enable_mx_checks"):
            data["enable_ipv6_mx_checks"] = False
        return data


class DomainAdminSerializer(serializers.ModelSerializer):
    """Serializer used for administrator related routes."""

    class Meta:
        model = core_models.User
        fields = ("id", "username", "first_name", "last_name")


class SimpleDomainAdminSerializer(serializers.Serializer):
    """Serializer used for add/remove operations."""

    account = serializers.PrimaryKeyRelatedField(
        queryset=core_models.User.objects.all()
    )

    def validate_account(self, value):
        """Ensure the requester is allowed to manage the target account."""
        user = self.context["request"].user
        if not user.can_access(value):
            raise serializers.ValidationError(_("Permission denied."))
        return value


class TagSerializer(serializers.Serializer):
    """Serializer used to represent a tag."""

    name = serializers.CharField()
    label = serializers.CharField()
    type = serializers.CharField()


class IdPossibleActionsSerializer(serializers.Serializer):
    """Serialiser used to get possible actions related to identities."""

    name = serializers.CharField()
    icon = serializers.CharField()
    label = serializers.CharField()
    type = serializers.CharField()
    content_type = serializers.CharField(required=False)
    url = serializers.CharField(required=False)
    filename = serializers.CharField(required=False)


class IdentitySerializer(serializers.Serializer):
    """Serializer used for identities."""

    pk = serializers.IntegerField()
    type = serializers.CharField()
    identity = serializers.CharField()
    name_or_rcpt = serializers.CharField()
    tags = TagSerializer(many=True)
    enabled = serializers.BooleanField()
    possible_actions = serializers.SerializerMethodField()

    def get_possible_actions(self, identity) -> list[IdPossibleActionsSerializer]:
        if not isinstance(identity, core_models.User):
            # Return empty action list if identity type is an alias
            # (not used for now)
            return []
        actions = admin_signals.extra_account_identities_actions.send(
            self.__class__, account=identity
        )
        cleaned_actions = []
        for action in actions:
            try:
                serialized_data = IdPossibleActionsSerializer(action[1]).data
                cleaned_actions.append(serialized_data)
            except (ValidationError, AttributeError):
                continue
        return cleaned_actions


class AccountResourceSerializer(serializers.ModelSerializer):
    """Serializer for user resource."""

    class Meta:
        fields = ("name", "label", "max_value", "current_value", "usage")
        model = limits_models.UserObjectLimit


class AccountMeSerializer(v1_serializers.AccountSerializer):
    """Custom Account serializer for connected user."""

    permissions = serializers.SerializerMethodField()

    class Meta(v1_serializers.AccountSerializer.Meta):
        fields = v1_serializers.AccountSerializer.Meta.fields + ("permissions",)

    def get_permissions(self, user) -> list[str]:
        """Return available permissions for given user."""
        permissions = (
            user.user_permissions.all() | Permission.objects.filter(group__user=user)
        ).select_related("content_type")
        return [f"{p.content_type.app_label}.{p.codename}" for p in permissions]


class AccountMeUpdateSerializer(serializers.ModelSerializer):
    """Update serializer for connected user."""

    class Meta:
        model = core_models.User
        fields = (
            "first_name",
            "last_name",
            "language",
            "phone_number",
            "secondary_email",
        )


class AccountBadgeSerializer(serializers.Serializer):
    """A badge displayed next to an account, provided by a plugin."""

    name = serializers.CharField()
    label = serializers.CharField()
    color = serializers.CharField(default="default")
    icon = serializers.CharField(required=False)
    title = serializers.CharField(required=False)


class MailLoginSerializer(serializers.ModelSerializer):
    """Last IMAP/POP3 login from an address."""

    last_access = lib_fields.TimestampField()

    class Meta:
        model = core_models.MailLogin
        fields = ("service", "remote_ip", "last_access")


class AccountSerializer(v1_serializers.AccountSerializer):
    """Add support for user resources."""

    aliases = serializers.ListField(
        child=lib_fields.DRFEmailFieldUTF8(), source="mailbox.alias_addresses"
    )
    possible_actions = serializers.SerializerMethodField()
    badges = serializers.SerializerMethodField()
    locked_fields = serializers.SerializerMethodField()
    # Annotated by AccountViewSet.get_queryset()
    last_mail_login = lib_fields.TimestampField()

    class Meta(v1_serializers.AccountSerializer.Meta):
        fields = v1_serializers.AccountSerializer.Meta.fields + (
            "aliases",
            "possible_actions",
            "badges",
            "locked_fields",
            "last_mail_login",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not param_tools.get_global_parameter("enable_admin_limits", app="limits"):
            return
        self.fields["resources"] = serializers.SerializerMethodField()

    def to_representation(self, instance):
        # Prime the mailbox quota with the quota_bytes annotation set by
        # AccountViewSet.get_queryset() so quota_usage and quota_used do not
        # run one Quota query per row.
        if hasattr(instance, "quota_bytes") and hasattr(instance, "mailbox"):
            instance.mailbox.quota_value = models.Quota(
                username=instance.mailbox.full_address,
                bytes=instance.quota_bytes or 0,
            )
        data = super().to_representation(instance)
        # Not self.__class__: receivers expect it for details too
        responses = admin_signals.extra_account_serializer_data.send(
            sender=AccountSerializer, account=instance
        )
        for _receiver, extra in responses:
            if extra:
                data.update(extra)
        return data

    def get_possible_actions(self, identity) -> list[IdPossibleActionsSerializer]:
        actions = admin_signals.extra_account_identities_actions.send(
            AccountSerializer, account=identity
        )
        cleaned_actions = []
        for action in actions:
            try:
                serialized_data = IdPossibleActionsSerializer(action[1]).data
                cleaned_actions.append(serialized_data)
            except (ValidationError, AttributeError):
                continue
        return cleaned_actions

    def get_badges(self, account) -> list[AccountBadgeSerializer]:
        badges = self.context.get("badges")
        if badges is None:
            badges = lib.get_account_badges()
        result = []
        for index, badge in enumerate(badges):
            # Annotated by the accounts viewset, in the same order
            present = getattr(account, f"_badge_{index}", None)
            if present is None:
                present = core_models.User.objects.filter(
                    badge["filter"], pk=account.pk
                ).exists()
            if present:
                result.append(badge)
        return AccountBadgeSerializer(result, many=True).data

    def get_locked_fields(self, account) -> list[str]:
        return lib.get_account_locked_fields(account)

    def get_resources(self, account) -> list[AccountResourceSerializer]:
        if account.role == "SimpleUsers":
            return []
        resources = []
        for limit in account.userobjectlimit_set.all():
            tpl = limits_constants.DEFAULT_USER_LIMITS[limit.name]
            if "required_role" in tpl:
                if account.role != tpl["required_role"]:
                    continue
            resources.append(limit)
        return AccountResourceSerializer(resources, many=True).data


class MailboxSerializer(serializers.ModelSerializer):
    """Base mailbox serializer."""

    quota = serializers.CharField(required=False)

    class Meta:
        model = models.Mailbox
        fields = (
            "pk",
            "use_domain_quota",
            "quota",
            "message_limit",
            "is_send_only",
        )

    def validate_quota(self, value):
        """Convert quota to MB."""
        return web_utils.size2integer(value, output_unit="MB")

    def validate(self, data):
        """Check if quota is required."""
        method = self.context["request"].method
        if not data.get("use_domain_quota", False):
            if "quota" not in data and method != "PATCH":
                raise serializers.ValidationError(
                    {"quota": _("This field is required")}
                )
        return data


class WritableResourceSerializer(serializers.ModelSerializer):
    """Serializer used to update resource."""

    name = serializers.ChoiceField(choices=list(limits_constants.DEFAULT_USER_LIMITS))

    class Meta:
        fields = ("name", "max_value")
        model = limits_models.UserObjectLimit

    def validate(self, data):
        """Same bounds as the v1 limits API: -1 means unlimited."""
        min_value = 0 if data["name"] == "quota" else -1
        if data["max_value"] < min_value:
            raise serializers.ValidationError(
                {
                    "max_value": _("Ensure this value is greater than or equal to %s.")
                    % min_value
                }
            )
        return data


class AccountDetailSerializer(AccountSerializer):
    """Add the IMAP/POP3 logins, one query too many for lists."""

    mail_logins = serializers.SerializerMethodField()

    class Meta(AccountSerializer.Meta):
        fields = AccountSerializer.Meta.fields + ("mail_logins",)

    def get_mail_logins(self, account) -> list[MailLoginSerializer]:
        qset = core_models.MailLogin.objects.filter(username=account.username).order_by(
            "-last_access"
        )
        return MailLoginSerializer(qset, many=True).data


class WritableAccountSerializer(v1_serializers.WritableAccountSerializer):
    """Add support for aliases and sender addresses."""

    aliases = serializers.ListField(
        child=lib_fields.DRFEmailFieldUTF8AndEmptyUser(), required=False
    )
    mailbox = MailboxSerializer(required=False)

    class Meta(v1_serializers.WritableAccountSerializer.Meta):
        fields = tuple(
            field
            for field in v1_serializers.WritableAccountSerializer.Meta.fields
            if field not in ["random_password", "domains"]
        ) + ("aliases",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._plugin_field_names: set[str] = set()
        responses = admin_signals.extra_account_serializer_fields.send(
            sender=self.__class__
        )
        for _receiver, fields in responses:
            for name, field in (fields or {}).items():
                self.fields[name] = field
                self._plugin_field_names.add(name)
        if not param_tools.get_global_parameter("enable_admin_limits", app="limits"):
            return
        del self.fields["domains"]
        user = self.context["request"].user
        if not user.is_anonymous and user.role in ["Resellers", "SuperAdmins"]:
            self.fields["resources"] = WritableResourceSerializer(
                many=True, required=False
            )

    def validate_resources(self, value):
        """Resources come from the owner's pool: only the owner may change them."""
        user = self.context["request"].user
        if (
            self.instance is not None
            and not user.is_superuser
            and (self.instance == user or get_object_owner(self.instance) != user)
        ):
            raise serializers.ValidationError(
                _("You can't change the resources of this account.")
            )
        return value

    def validate_aliases(self, value):
        """Check if required domains are locals and user can access them."""
        aliases = []
        existing_aliases = (
            self.instance.mailbox.alias_addresses
            if self.instance and hasattr(self.instance, "mailbox")
            else []
        )
        user = self.context["request"].user
        for alias in value:
            # Stored addresses are lower case: compare the same form
            alias = alias.lower()
            alias_obj = models.Alias.objects.filter(
                address=alias, internal=False
            ).first()
            if alias_obj and not user.can_access(alias_obj):
                if alias in existing_aliases:
                    # Managed by another administrator: left untouched by update()
                    continue
                raise serializers.ValidationError(_("Permission denied."))
            localpart, domain = models.validate_alias_address(
                alias,
                user,
                ignore_existing=True,
                check_limits=alias not in existing_aliases,
            )
            aliases.append({"localpart": localpart, "domain": domain})
        return aliases

    def validate(self, data):
        """Check constraints."""
        self.check_locked_fields(data)
        master_user = data.get("master_user", False)
        role = data.get("role")
        if master_user and role != "SuperAdmins":
            raise serializers.ValidationError(
                {"master_user": _("Not allowed for this role.")}
            )
        if role == "SimpleUsers":
            username = data.get("username")
            if username:
                try:
                    validators.UTF8EmailValidator()(username)
                except ValidationError as err:
                    raise ValidationError({"username": err.message}) from None
            mailbox = data.get("mailbox")
            if mailbox is None:
                if not self.instance:
                    data["mailbox"] = {"use_domain_quota": True}
        username = data.get("username")
        has_mailbox = self.instance is not None and hasattr(self.instance, "mailbox")
        if has_mailbox:
            # update() renames the mailbox after the username
            check_mailbox = (
                username is not None and username != self.instance.mailbox.full_address
            )
        else:
            # create() and update() create a mailbox
            check_mailbox = (
                username is not None
                and "mailbox" in data
                and (not self.instance or bool(data["mailbox"]))
            )
        if check_mailbox:
            self.address, domain_name = email_utils.split_mailbox(username)
            if not domain_name:
                raise serializers.ValidationError(
                    {
                        "username": _(
                            "An account with a mailbox must use an email address as username."
                        )
                    }
                )
            self.domain = get_object_or_404(models.Domain, name=domain_name)
            creator = self.context["request"].user
            if not creator.can_access(self.domain):
                raise serializers.ValidationError({"mailbox": _("Permission denied.")})
            if not has_mailbox:
                try:
                    core_signals.can_create_object.send(
                        sender=self.__class__, context=creator, klass=models.Mailbox
                    )
                    core_signals.can_create_object.send(
                        sender=self.__class__,
                        context=self.domain,
                        object_type="mailboxes",
                    )
                except lib_exceptions.ModoboaException as inst:
                    raise serializers.ValidationError({"mailbox": str(inst)}) from None
            if len(self.address) > 64:
                raise serializers.ValidationError(
                    {
                        "username": _(
                            "The left part of an email address can't be more than 64 characters."
                        )
                    }
                )
        if data.get("password") or not self.partial:
            password = data.get("password")
            if password:
                try:
                    password_validation.validate_password(
                        data["password"], self.instance
                    )
                except ValidationError as exc:
                    raise serializers.ValidationError(
                        {"password": exc.messages[0]}
                    ) from None
            elif not self.instance:
                raise serializers.ValidationError(
                    {"password": _("This field is required.")}
                )
        aliases = data.get("aliases")
        if aliases and "mailbox" not in data and not hasattr(self.instance, "mailbox"):
            raise serializers.ValidationError(
                {"aliases": _("A mailbox is required to create aliases.")}
            )
        domain_names = data.get("domains")
        if not domain_names:
            return data
        domains = []
        creator = self.context["request"].user
        for name in domain_names:
            domain = models.Domain.objects.filter(name=name).first()
            if not domain:
                raise serializers.ValidationError(
                    {"domains": _("Local domain {} does not exist").format(name)}
                )
            if not creator.can_access(domain):
                raise serializers.ValidationError({"domains": _("Permission denied.")})
            domains.append(domain)
        data["domains"] = domains
        return data

    def _pop_plugin_data(self, validated_data: dict) -> dict:
        return {
            name: validated_data.pop(name)
            for name in self._plugin_field_names
            if name in validated_data
        }

    def create(self, validated_data):
        """Create account, mailbox and aliases."""
        creator = self.context["request"].user
        plugin_data = self._pop_plugin_data(validated_data)
        mailbox_data = validated_data.pop("mailbox", None)
        role = validated_data.pop("role")
        domains = validated_data.pop("domains", [])
        aliases = validated_data.pop("aliases", None)
        user = core_models.User(**validated_data)
        password = validated_data.pop("password")
        user.set_password(password)
        if "language" not in validated_data:
            user.language = settings.LANGUAGE_CODE
        user.save(creator=creator)
        # The role must be set before the mailbox is created since it
        # decides which administrators get access to the account.
        user.role = role
        if mailbox_data:
            mailbox_data["full_address"] = user.username
            self._create_mailbox(creator, user, mailbox_data)
            user.save(update_fields=["email"])
        self.set_permissions(user, domains)
        if aliases:
            for alias in aliases:
                models.Alias.objects.modify_or_create(
                    address="{}@{}".format(alias["localpart"], alias["domain"]),
                    recipients=[user.username],
                    creator=creator,
                    domain=alias["domain"],
                )
        admin_signals.account_post_create_via_api.send(
            sender=self.__class__,
            account=user,
            plugin_data=plugin_data,
            request=self.context.get("request"),
        )
        return user

    def update(self, instance, validated_data):
        """Update account and associated objects."""
        creator = self.context["request"].user
        # Popped first: the other values are set on the account
        plugin_data = self._pop_plugin_data(validated_data)
        mailbox_data = validated_data.pop("mailbox", None)
        password = validated_data.pop("password", None)
        aliases = validated_data.pop("aliases", None)
        resources = validated_data.pop("resources", None)
        for key, value in validated_data.items():
            setattr(instance, key, value)
        if password:
            instance.set_password(password)
            instance.revoke_oauth2_tokens(keep=self.context["request"].auth)
        if hasattr(instance, "mailbox"):
            # The mailbox follows the username, even if no mailbox data is sent
            mailbox_data = mailbox_data or {}
            if "username" in validated_data:
                mailbox_data["email"] = validated_data["username"]
                instance.email = validated_data["username"]
            if mailbox_data:
                instance.mailbox.update_from_dict(creator, mailbox_data)
        elif mailbox_data and "username" in validated_data:
            if "quota" not in mailbox_data:
                # Same default as account creation, not an unlimited quota
                mailbox_data.setdefault("use_domain_quota", True)
            mailbox_data["full_address"] = validated_data["username"]
            instance.email = validated_data["username"]
            self._create_mailbox(creator, instance, mailbox_data)
        if aliases is not None and hasattr(instance, "mailbox"):
            recipient = instance.mailbox.full_address
            # We create a list to keep track of alias we need to delete
            alias_recipients = instance.mailbox.alias_addresses
            for alias in aliases:
                address = "{}@{}".format(alias["localpart"], alias["domain"])
                models.Alias.objects.modify_or_create(
                    address=address,
                    recipients=[recipient],
                    creator=creator,
                    domain=alias["domain"],
                )
                try:
                    alias_recipients.remove(address)
                except ValueError:
                    continue
            for alias_address in alias_recipients:
                alias = models.Alias.objects.filter(
                    address=alias_address, internal=False
                ).first()
                # Aliases the user can't access (e.g. owned by another domain)
                # must not be modified or deleted
                if alias and creator.can_access(alias):
                    alias.remove_recipient_or_delete(recipient)
        instance.save()
        if resources:
            owner = get_object_owner(instance)
            for resource in resources:
                limit = instance.userobjectlimit_set.get(name=resource["name"])
                if owner and not owner.is_superuser:
                    allocate_resources_from_user(limit, owner, resource["max_value"])
                limit.max_value = resource["max_value"]
                limit.save()
        admin_signals.account_post_update_via_api.send(
            sender=self.__class__,
            account=instance,
            plugin_data=plugin_data,
            request=self.context.get("request"),
        )
        return instance


class DeleteAccountSerializer(serializers.Serializer):
    """Serializer used with delete operation."""

    keepdir = serializers.BooleanField(default=False)


class AccountBulkDeleteSerializer(serializers.Serializer):
    """Serializer used with bulk delete operation."""

    ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)
    keepdir = serializers.BooleanField(default=False)


class AliasSerializer(v1_serializers.AliasSerializer):
    """Alias serializer for v2 API."""

    class Meta(v1_serializers.AliasSerializer.Meta):
        # We remove 'internal' field
        fields = tuple(
            field
            for field in v1_serializers.AliasSerializer.Meta.fields
            if field != "internal"
        ) + ("expire_at", "description", "creation", "last_modification")


class UserForwardSerializer(serializers.Serializer):
    """Serializer to define user forward."""

    recipients = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    keepcopies = serializers.BooleanField(default=False)

    def validate_recipients(self, value):
        if not value:
            return value
        value = value.strip()
        recipients = []
        if not value:
            return recipients
        for recipient in value.split(","):
            dj_validators.validate_email(recipient)
            recipients.append(recipient)
        return recipients


class CSVImportSerializer(serializers.Serializer):
    """Base serializer for all CSV import endpoints."""

    sourcefile = serializers.FileField()
    sepchar = serializers.CharField(required=False, default=";")
    continue_if_exists = serializers.BooleanField(default=False)


class CSVIdentityImportSerializer(CSVImportSerializer):
    """Custom serializer for identity import."""

    crypt_passwords = serializers.BooleanField(default=False)


class AlarmDomainSerializer(serializers.ModelSerializer):
    """Minimal domain representation exposed through alarms."""

    class Meta:
        model = models.Domain
        fields = ("pk", "name")


class AlarmMailboxSerializer(serializers.ModelSerializer):
    """Minimal mailbox representation exposed through alarms."""

    class Meta:
        model = models.Mailbox
        fields = ("pk", "address")


class AlarmSerializer(serializers.ModelSerializer):
    """Serializer for Alarm related endpoints."""

    domain = AlarmDomainSerializer(read_only=True)
    mailbox = AlarmMailboxSerializer(read_only=True)

    class Meta:
        model = models.Alarm
        # Explicit fields only: a nested "__all__" with depth=1 used to leak
        # the whole related Domain (including dkim_private_key_path) and
        # Mailbox objects.
        fields = (
            "id",
            "domain",
            "mailbox",
            "created",
            "closed",
            "status",
            "title",
            "internal_name",
        )


class AlarmBulkDeleteSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.IntegerField())


class AlarmSwitchStatusSerializer(serializers.Serializer):
    """Serializer to switch the status of an Alarm."""

    status = serializers.IntegerField()

    def validate(self, data):
        if data["status"] not in [constants.ALARM_OPENED, constants.ALARM_CLOSED]:
            raise ValidationError(_("Unknown status"))
        return data
