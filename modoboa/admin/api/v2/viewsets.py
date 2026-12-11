"""Admin API v2 viewsets."""

import logging

from django.utils.translation import gettext as _

from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    Case,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    Func,
    IntegerField,
    OuterRef,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat
from django.utils.functional import cached_property

from django_filters import rest_framework as dj_filters
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import (
    filters,
    mixins,
    parsers,
    permissions,
    response,
    status,
    viewsets,
)
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied

from modoboa.admin.api.v1 import viewsets as v1_viewsets
from modoboa.core import constants as core_constants, models as core_models
from modoboa.core.loggers import audit
from modoboa.lib import permissions as lib_permissions
from modoboa.lib import pagination
from modoboa.lib import renderers as lib_renderers
from modoboa.lib import signals as lib_signals
from modoboa.lib import viewsets as lib_viewsets
from modoboa.lib.throttle import GetThrottleViewsetMixin
from modoboa.lib.exceptions import AliasExists

from ... import lib
from ... import models
from ... import constants
from . import serializers

logger = logging.getLogger("modoboa.admin")


def _count(queryset):
    """Return a subquery expression counting the rows of queryset."""
    return Subquery(
        queryset.order_by()
        .annotate(total=Func(F("pk"), function="COUNT"))
        .values("total"),
        output_field=IntegerField(),
    )


def set_keepdir(keepdir: bool) -> None:
    """Expose the keepdir intent to the mailbox pre_delete handler.

    The handler can only reach the request via the thread-local store and
    request.POST is empty for a JSON body.
    """
    current_request = lib_signals.get_request()
    if current_request is not None:
        current_request._keepdir = keepdir


@extend_schema_view(
    retrieve=extend_schema(
        description="Retrieve a particular domain",
        summary="Retrieve a particular domain",
    ),
    list=extend_schema(
        description="Retrieve a list of domains", summary="Retrieve a list of domains"
    ),
    create=extend_schema(
        description="Create a new domain", summary="Create a new domain"
    ),
    delete=extend_schema(
        description="Delete a particular domain", summary="Delete a particular domain"
    ),
)
class DomainViewSet(
    GetThrottleViewsetMixin,
    lib_viewsets.RevisionModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """V2 viewset."""

    filter_backends = (
        filters.OrderingFilter,
        filters.SearchFilter,
        dj_filters.DjangoFilterBackend,
    )
    pagination_class = pagination.CustomPageNumberPagination
    permission_classes = (
        permissions.IsAuthenticated,
        permissions.DjangoModelPermissions,
    )
    search_fields = [
        "^name",
    ]

    def get_queryset(self):
        """Filter queryset based on current user."""
        if not self.request.user or self.request.user.is_anonymous:
            return models.Domain.objects.none()
        queryset = models.Domain.objects.get_for_admin(self.request.user)
        if self.action not in ["list", "retrieve"]:
            # Writes must not serialize a value computed before the change
            return queryset
        # Compute in the main query what the serializer would otherwise fetch
        # with several queries per domain. allocated_quota takes precedence
        # over the cached_property, the "_" ones are read by Domain properties.
        mailboxes_quota = Subquery(
            models.Mailbox.objects.filter(domain=OuterRef("pk"))
            .order_by()
            .values("domain")
            .annotate(total=Sum("quota"))
            .values("total")
        )
        return (
            queryset.select_related("transport")
            .prefetch_related("mxrecord_set", "dnsrecord_set", "domainobjectlimit_set")
            .annotate(
                allocated_quota=Case(
                    When(quota=0, then=Value(0)),
                    default=Coalesce(mailboxes_quota, Value(0)),
                    output_field=IntegerField(),
                ),
                _mailbox_count=_count(
                    models.Mailbox.objects.filter(domain=OuterRef("pk"))
                ),
                _mbalias_count=_count(
                    models.Alias.objects.filter(domain=OuterRef("pk"), internal=False)
                ),
                _domainalias_count=_count(
                    models.DomainAlias.objects.filter(target=OuterRef("pk"))
                ),
                _opened_alarms_count=_count(
                    models.Alarm.objects.opened().filter(domain=OuterRef("pk"))
                ),
                _admins_count=_count(
                    core_models.User.objects.filter(
                        is_superuser=False,
                        objectaccess__content_type__model="domain",
                        objectaccess__object_id=OuterRef("pk"),
                    )
                ),
                _dnsbl_blacklisted=Exists(
                    models.DNSBLResult.objects.blacklisted().filter(
                        domain=OuterRef("pk")
                    )
                ),
            )
        )

    def get_permissions(self):
        if self.action in ["delete", "bulk_delete"]:
            # DjangoModelPermissions maps POST to the "add" permission, which
            # is not what a deletion endpoint must require.
            return [
                permissions.IsAuthenticated(),
                lib_permissions.CanDeleteDomain(),
            ]
        if self.action in [
            "generate_dkim_key",
            "add_administrator",
            "remove_administrator",
        ]:
            return [
                permissions.IsAuthenticated(),
                lib_permissions.CanChangeDomain(),
            ]
        return super().get_permissions()

    def get_serializer_class(self, *args, **kwargs):
        if self.action == "delete":
            return serializers.DeleteDomainSerializer
        if self.action == "bulk_delete":
            return serializers.DomainBulkDeleteSerializer
        if self.action == "administrators":
            return serializers.DomainAdminSerializer
        if self.action in ["add_administrator", "remove_administrator"]:
            return serializers.SimpleDomainAdminSerializer
        return serializers.DomainSerializer

    @action(methods=["post"], detail=True)
    def delete(self, request, **kwargs):
        """Custom delete method that accepts body arguments."""
        domain = self.get_object()
        if not request.user.can_access(domain):
            raise PermissionDenied(_("You don't have access to this domain"))
        mb = getattr(request.user, "mailbox", None)
        if mb and mb.domain == domain:
            raise PermissionDenied(_("You can't delete your own domain"))
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        set_keepdir(serializer.validated_data["keep_folder"])
        domain.delete(request.user, serializer.validated_data["keep_folder"])
        return response.Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=False)
    def bulk_delete(self, request, **kwargs):
        """Delete multiple domains at the same time."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data["ids"]
        domains = self.get_queryset().filter(pk__in=ids)
        if domains.count() != len(set(ids)):
            return response.Response(status=status.HTTP_404_NOT_FOUND)
        mb = getattr(request.user, "mailbox", None)
        if mb and mb.domain_id in ids:
            return response.Response(
                {"ids": [_("You can't delete your own domain")]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        keep_folder = serializer.validated_data["keep_folder"]
        set_keepdir(keep_folder)
        for domain in domains:
            domain.delete(request.user, keep_folder)
        return response.Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={202: None})
    @action(methods=["post"], detail=True, url_path="dkim/generate")
    def generate_dkim_key(self, request, **kwargs):
        """Queue the generation of a new DKIM key, replacing any existing one."""
        domain = self.get_object()
        if not domain.enable_dkim:
            return response.Response(
                {"enable_dkim": [_("DKIM signing is not enabled for this domain")]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        domain.generate_dkim_key(force=True)
        logger.info(
            f"DKIM key generation for domain '{domain.name}' requested by user "
            f"{request.user.username}",
            extra=audit("admin.domain.dkim_key_generated", request, obj=domain),
        )
        return response.Response(status=status.HTTP_202_ACCEPTED)

    @action(methods=["get"], detail=True)
    def administrators(self, request, **kwargs):
        """Retrieve all administrators of a domain."""
        domain = self.get_object()
        serializer = self.get_serializer(domain.admins, many=True)
        return response.Response(serializer.data)

    @action(methods=["post"], detail=True, url_path="administrators/add")
    def add_administrator(self, request, **kwargs):
        """Add an administrator to a domain."""
        domain = self.get_object()
        context = self.get_serializer_context()
        context["domain"] = domain
        serializer = self.get_serializer(data=request.data, context=context)
        serializer.is_valid(raise_exception=True)
        account = serializer.validated_data["account"]
        domain.add_admin(account)
        logger.info(
            f"User {account.username} made administrator of domain '{domain.name}' "
            f"by user {request.user.username}",
            extra=audit(
                "admin.domain.admin_added",
                request,
                obj=domain,
                account=account.username,
            ),
        )
        return response.Response()

    @action(methods=["post"], detail=True, url_path="administrators/remove")
    def remove_administrator(self, request, **kwargs):
        """Remove an administrator from a domain."""
        domain = self.get_object()
        context = self.get_serializer_context()
        context["domain"] = domain
        serializer = self.get_serializer(data=request.data, context=context)
        serializer.is_valid(raise_exception=True)
        account = serializer.validated_data["account"]
        domain.remove_admin(account)
        logger.info(
            f"User {account.username} removed from administrators of domain "
            f"'{domain.name}' by user {request.user.username}",
            extra=audit(
                "admin.domain.admin_removed",
                request,
                obj=domain,
                account=account.username,
            ),
        )
        return response.Response()

    @action(
        methods=["get"], detail=False, renderer_classes=(lib_renderers.CSVRenderer,)
    )
    def export(self, request, **kwargs):
        """Export domains and aliases to CSV."""
        result = []
        for domain in self.get_queryset():
            result += domain.to_csv_rows()
        return response.Response(result)

    @extend_schema(request=serializers.CSVImportSerializer)
    @action(
        methods=["post"],
        detail=False,
        parser_classes=(parsers.MultiPartParser, parsers.FormParser),
        url_path="import",
    )
    def import_from_csv(self, request, **kwargs):
        """Import domains and aliases from CSV file."""
        serializer = serializers.CSVImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        status, msg = lib.import_data(
            request.user, request.FILES["sourcefile"], serializer.validated_data
        )
        return response.Response({"status": status, "message": msg})


class AccountFilterSet(dj_filters.FilterSet):
    """Custom FilterSet for Account."""

    domain = dj_filters.ModelChoiceFilter(
        queryset=lambda request: models.Domain.objects.get_for_admin(request.user),
        field_name="mailbox__domain",
    )
    role = dj_filters.MultipleChoiceFilter(
        choices=core_constants.ROLES, method="filter_role"
    )

    class Meta:
        model = core_models.User
        fields = ["domain", "role"]

    badge = dj_filters.CharFilter(method="filter_badge")

    def filter_role(self, queryset, name, value):
        return queryset.filter(groups__name__in=value)

    def filter_badge(self, queryset, name, value):
        for badge in lib.get_account_badges():
            if badge["name"] == value:
                # A subquery: the filter may follow multi-valued relations
                return queryset.filter(
                    pk__in=core_models.User.objects.filter(badge["filter"])
                )
        return queryset.none()


class NullsLastOrderingFilter(filters.OrderingFilter):
    """Accounts without a date (never logged in) come last.

    PostgreSQL puts NULL first in descending order, SQLite and MySQL in
    ascending order.
    """

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset
        return queryset.order_by(
            *[
                (
                    F(field[1:]).desc(nulls_last=True)
                    if field.startswith("-")
                    else F(field).asc(nulls_last=True)
                )
                for field in ordering
            ]
        )


class AccountViewSet(v1_viewsets.AccountViewSet):
    """ViewSet for User/Mailbox."""

    filter_backends = (
        NullsLastOrderingFilter,
        filters.SearchFilter,
        dj_filters.DjangoFilterBackend,
    )
    search_fields = ["^first_name", "^last_name", "^email", "username"]
    ordering_fields = [
        "username",
        "first_name",
        "last_name",
        "is_active",
        "quota_usage",
        "last_login",
        "last_mail_login",
    ]
    pagination_class = pagination.CustomPageNumberPagination
    filterset_class = AccountFilterSet

    def get_serializer_class(self):
        if self.action in ["create", "validate", "update", "partial_update"]:
            return serializers.WritableAccountSerializer
        if self.action == "delete":
            return serializers.DeleteAccountSerializer
        if self.action == "bulk_delete":
            return serializers.AccountBulkDeleteSerializer
        if self.action == "list":
            return serializers.AccountSerializer
        if self.action == "retrieve":
            return serializers.AccountDetailSerializer
        return super().get_serializer_class()

    def get_queryset(self):
        """Filter queryset based on current user."""
        user = self.request.user
        if not user or user.is_anonymous:
            return core_models.User.objects.none()
        ids = user.objectaccess_set.filter(
            content_type=ContentType.objects.get_for_model(user)
        ).values_list("object_id", flat=True)
        # Quota has no FK to Mailbox: it is joined on
        # Quota.username == Mailbox.full_address (local part + "@" + domain).
        quota_bytes = Subquery(
            models.Quota.objects.filter(
                username=Concat(
                    OuterRef("mailbox__address"),
                    Value("@"),
                    OuterRef("mailbox__domain__name"),
                )
            ).values("bytes")[:1]
        )
        # Mirror Mailbox.get_quota_in_percent() at the DB level so results can
        # be ordered by quota usage and served without a per-row Quota query.
        queryset = (
            lib_permissions.exclude_higher_roles(
                user, core_models.User.objects.filter(pk__in=ids)
            )
            .select_related("mailbox", "mailbox__domain")
            .prefetch_related("userobjectlimit_set")
            .annotate(quota_bytes=quota_bytes)
            .annotate(
                last_mail_login=Subquery(
                    core_models.MailLogin.objects.filter(username=OuterRef("username"))
                    .order_by("-last_access")
                    .values("last_access")[:1]
                )
            )
            .annotate(
                quota_usage=Case(
                    When(mailbox__quota=0, then=Value(0.0)),
                    When(mailbox__quota__isnull=True, then=Value(0.0)),
                    # Multiply by a float so PostgreSQL does not compute
                    # quota * 1048576 as integer * integer, which overflows
                    # for quotas above 2047MB.
                    default=ExpressionWrapper(
                        F("quota_bytes") * 100.0 / (F("mailbox__quota") * 1048576.0),
                        output_field=FloatField(),
                    ),
                    output_field=FloatField(),
                )
            )
        )
        # Which accounts of the page have each badge, in the same query
        return queryset.annotate(
            **{
                f"_badge_{index}": Exists(
                    core_models.User.objects.filter(badge["filter"], pk=OuterRef("pk"))
                )
                for index, badge in enumerate(self.badges)
            }
        )

    def get_permissions(self):
        if self.action in ["delete", "bulk_delete"]:
            # DjangoModelPermissions maps POST to the "add" permission.
            return [
                permissions.IsAuthenticated(),
                lib_permissions.CanDeleteUser(),
            ]
        return super().get_permissions()

    @cached_property
    def badges(self) -> list[dict]:
        return lib.get_account_badges()

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["badges"] = self.badges
        return context

    @action(methods=["post"], detail=False)
    def validate(self, request, **kwargs):
        """Validate given account without creating it."""
        serializer = self.get_serializer(
            data=request.data, context=self.get_serializer_context(), partial=True
        )
        serializer.is_valid(raise_exception=True)
        return response.Response(status=204)

    @action(methods=["get"], detail=False)
    def random_password(self, request, **kwargs):
        """Generate a random password."""
        password = lib.make_password()
        return response.Response({"password": password})

    @action(methods=["post"], detail=True)
    def delete(self, request, **kwargs):
        """Custom delete method that accepts body arguments."""
        account = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        set_keepdir(serializer.validated_data["keepdir"])
        account.delete()
        return response.Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=False)
    def bulk_delete(self, request, **kwargs):
        """Delete multiple accounts at the same time."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data["ids"]
        if request.user.pk in ids:
            return response.Response(
                {"ids": [_("You can't delete your own account")]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        accounts = self.get_queryset().filter(pk__in=ids)
        if accounts.count() != len(set(ids)):
            return response.Response(status=status.HTTP_404_NOT_FOUND)
        set_keepdir(serializer.validated_data["keepdir"])
        accounts.delete()
        return response.Response(status=status.HTTP_204_NO_CONTENT)


class IdentityViewSet(GetThrottleViewsetMixin, viewsets.ViewSet):
    """Viewset for identities."""

    permission_classes = (permissions.IsAuthenticated,)

    @extend_schema(responses=serializers.IdentitySerializer(many=True))
    def list(self, request, **kwargs):
        """Return all identities."""
        serializer = serializers.IdentitySerializer(
            lib.get_identities(request.user), many=True
        )
        return response.Response(serializer.data)

    @action(
        methods=["get"], detail=False, renderer_classes=(lib_renderers.CSVRenderer,)
    )
    def export(self, request, **kwargs):
        """Export accounts and aliases to CSV."""
        result = []
        idtfilter = request.GET.get("type")
        for idt in lib.get_identities(request.user, idtfilter=idtfilter):
            result.append(idt.to_csv_row())
        return response.Response(result)

    @extend_schema(request=serializers.CSVIdentityImportSerializer)
    @action(
        methods=["post"],
        detail=False,
        parser_classes=(parsers.MultiPartParser, parsers.FormParser),
        url_path="import",
    )
    def import_from_csv(self, request, **kwargs):
        """Import accounts and aliases from CSV file."""
        serializer = serializers.CSVIdentityImportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        status, msg = lib.import_data(
            request.user, request.FILES["sourcefile"], serializer.validated_data
        )
        return response.Response({"status": status, "message": msg})


class AliasFilter(dj_filters.FilterSet):
    domain = dj_filters.ModelChoiceFilter(
        queryset=lambda request: models.Domain.objects.get_for_admin(request.user),
        to_field_name="name",
    )

    class Meta:
        model = models.Alias
        fields = ["domain"]


class AliasViewSet(v1_viewsets.AliasViewSet):
    """Viewset for Alias."""

    filter_backends = [
        dj_filters.DjangoFilterBackend,
        filters.OrderingFilter,
        filters.SearchFilter,
    ]
    filterset_class = AliasFilter
    pagination_class = pagination.CustomPageNumberPagination
    search_fields = ["address"]
    serializer_class = serializers.AliasSerializer

    @action(methods=["post"], detail=False)
    def validate(self, request, **kwargs):
        """Validate given alias without creating it."""
        serializer = self.get_serializer(
            data=request.data, context=self.get_serializer_context(), partial=True
        )
        try:
            serializer.is_valid(raise_exception=True)
        except AliasExists as e:
            return response.Response(
                data={"id": e.alias_id, "status": _("This alias already exists")},
                status=409,
            )
        return response.Response(status=204)

    @action(methods=["get"], detail=False)
    def random_address(self, request, **kwargs):
        return response.Response({"address": models.Alias.generate_random_address()})


class UserAccountViewSet(
    GetThrottleViewsetMixin, lib_viewsets.RevisionModelMixin, viewsets.ViewSet
):
    """Viewset for current user operations."""

    permission_classes = (permissions.IsAuthenticated, lib_viewsets.HasMailbox)

    @action(methods=["get", "post"], detail=False)
    def forward(self, request, **kwargs):
        """Get or define user forward."""
        mb = request.user.mailbox
        alias = models.Alias.objects.filter(
            address=mb.full_address, internal=False
        ).first()
        data = {}
        if request.method == "GET":
            if alias is not None and alias.recipients:
                recipients = list(alias.recipients)
                if alias.aliasrecipient_set.filter(r_mailbox=mb).exists():
                    data["keepcopies"] = True
                    recipients.remove(mb.full_address)
                data["recipients"] = "\n".join(recipients)
            serializer = serializers.UserForwardSerializer(data)
            return response.Response(serializer.data)
        serializer = serializers.UserForwardSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        recipients = serializer.validated_data.get("recipients")
        if not recipients:
            models.Alias.objects.filter(
                address=mb.full_address, internal=False
            ).delete()
            # Make sure internal self-alias is enabled
            models.Alias.objects.filter(address=mb.full_address, internal=True).update(
                enabled=True
            )
        else:
            if alias is None:
                alias = models.Alias.objects.create(
                    address=mb.full_address, domain=mb.domain, enabled=mb.user.is_active
                )
                alias.post_create(request.user)
            if serializer.validated_data["keepcopies"]:
                # Make sure internal self-alias is enabled
                models.Alias.objects.filter(
                    address=mb.full_address, internal=True
                ).update(enabled=True)
                recipients.append(mb.full_address)
            else:
                # Deactivate internal self-alias to avoid storing
                # local copies...
                models.Alias.objects.filter(
                    address=mb.full_address, internal=True
                ).update(enabled=False)
            alias.set_recipients(recipients)
        return response.Response(serializer.validated_data)


class AlarmFilterSet(dj_filters.FilterSet):
    """Custom FilterSet for Alarms."""

    min_date = dj_filters.DateTimeFilter(method="filter_date")

    class Meta:
        model = models.Alarm
        fields = ["created", "status"]

    def filter_date(self, queryset, name, value):
        return queryset.filter(created__gt=value)


class AlarmViewSet(
    GetThrottleViewsetMixin,
    lib_viewsets.RevisionModelMixin,
    mixins.DestroyModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """Viewset for Alarm."""

    filter_backends = (
        filters.OrderingFilter,
        filters.SearchFilter,
        dj_filters.DjangoFilterBackend,
    )
    filterset_class = AlarmFilterSet
    ordering_fields = ["creation", "status", "title"]
    pagination_class = pagination.CustomPageNumberPagination
    permission_classes = (permissions.IsAuthenticated,)
    search_fields = ["domain__name", "title"]
    serializer_class = serializers.AlarmSerializer

    def get_queryset(self):
        if self.request.user.is_anonymous:
            return models.Alarm.objects.none()
        return (
            models.Alarm.objects.select_related("domain")
            .filter(domain__in=models.Domain.objects.get_for_admin(self.request.user))
            .order_by("-created")
        )

    def get_serializer_class(self, *args, **kwargs):
        if self.action == "bulk_delete":
            return serializers.AlarmBulkDeleteSerializer
        elif self.action == "switch":
            return serializers.AlarmSwitchStatusSerializer
        return serializers.AlarmSerializer

    @action(methods=["patch"], detail=True)
    def switch(self, request, **kwargs):
        """Custom update method that switch status of an alarm."""
        alarm = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.data["status"] == constants.ALARM_CLOSED:
            alarm.close()
        else:
            alarm.reopen()
        return response.Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["post"], detail=False)
    def bulk_delete(self, request, **kwargs):
        """Delete multiple alarms at the same time."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.get_queryset().filter(pk__in=serializer.validated_data["ids"]).delete()
        return response.Response(status=204)
