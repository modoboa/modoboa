"""Amavis viewsets."""

import logging

from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _

import django_rq
from rest_framework import (
    exceptions,
    filters,
    mixins,
    permissions,
    response,
    viewsets,
)
from rest_framework.decorators import action

from modoboa.amavis.sql_connector import SQLconnector
from modoboa.core.loggers import audit
from modoboa.lib.paginator import Paginator
from modoboa.lib.permissions import CanViewDomain

from modoboa.admin import models as admin_models
from modoboa.amavis import models, serializers, tasks
from modoboa.amavis.lib import (
    AMrelease,
    get_user_recipients_filter,
    manual_learning_enabled,
    SelfServiceAuthentication,
)
from modoboa.amavis.sql_email import SQLemail
from modoboa.amavis.utils import smart_str
from modoboa.parameters import tools as param_tools


SELFSERVICE_ACTIONS = ["retrieve", "headers", "delete", "release"]


def log_quarantine_action(request, action: str, what: str, messages, **extra):
    """Log an operation on quarantined messages.

    :param messages: (mailid, recipient) pairs; one entry is written per
                     recipient domain, so each domain only sees its messages
    """
    user = getattr(request, "user", None)
    author = user.username if user and user.is_authenticated else "self-service"
    by_domain = {}
    for mailid, rcpt in messages:
        by_domain.setdefault(rcpt.rpartition("@")[2], []).append(mailid)
    for domain, mailids in by_domain.items():
        logging.getLogger("modoboa.admin").info(
            f"{len(mailids)} quarantined message(s) {what} by {author}",
            extra=audit(
                action,
                request,
                actor_name=author,
                domain=domain,
                mailids=mailids,
                **extra,
            ),
        )


class QuarantineViewSet(viewsets.GenericViewSet):

    filter_backends = (filters.OrderingFilter,)
    ordering_fields = [
        "datetime",
        "from_address",
        "score",
        "subject",
        "to_address",
        "type",
    ]
    permission_classes = (permissions.IsAuthenticated,)

    def _check_message_access(self, request, mail_id, rcpt=None):
        """Check that the current user can access the given message.

        For selfservice auth, SelfServiceAuthentication only validated
        the (pk, rcpt, secret_id) triplet from the URL/request: make
        sure the operation actually targets that exact message and
        recipient, not identifiers taken from the request body.
        For authenticated users, check that at least one recipient of
        the message matches the user's valid addresses / domains.

        When ``rcpt`` is provided, the check is narrowed to that specific
        recipient. This is required for write actions (delete/release)
        which act on a single recipient and must not be allowed to target
        a recipient outside the user's scope.
        """
        if request.auth == "selfservice":
            if request.method == "GET":
                auth_rcpt = request.GET.get("rcpt")
            else:
                auth_rcpt = request.data.get("rcpt")
            if mail_id != self.kwargs.get("pk") or (
                rcpt is not None and rcpt != auth_rcpt
            ):
                raise Http404
            return
        if not request.user or request.user.is_superuser:
            return
        from modoboa.amavis.models import Msgrcpt
        from modoboa.amavis.utils import ConvertFrom

        rcpts = Msgrcpt.objects.annotate(str_email=ConvertFrom("rid__email")).filter(
            mail=mail_id.encode("ascii")
        )
        if rcpt is not None:
            rcpts = rcpts.filter(str_email=rcpt)
        if request.user.role == "SimpleUsers":
            if not rcpts.filter(get_user_recipients_filter(request.user)).exists():
                raise Http404
        else:
            domains = admin_models.Domain.objects.get_for_admin(
                request.user
            ).values_list("name", flat=True)
            domain_suffixes = [f"@{name}" for name in domains]
            domain_filter = None
            for suffix in domain_suffixes:
                q = Q(str_email__endswith=suffix)
                domain_filter = q if domain_filter is None else domain_filter | q
            if domain_filter is None or not rcpts.filter(domain_filter).exists():
                raise Http404

    def get_serializer_class(self):
        if self.action == "retrieve":
            return serializers.MessageSerializer
        if self.action == "headers":
            return serializers.MessageHeadersSerializer
        if self.action == "mark_selection":
            return serializers.MarkMessageSelectionSerializer
        if self.action in ["release_selection", "delete_selection"]:
            return serializers.MessageSelectionSerializer
        if self.action in ["delete", "release"]:
            return serializers.MessageIdentifierSerializer
        return serializers.PaginatedMessageListSerializer

    def get_authenticators(self):
        result = [auth() for auth in self.authentication_classes]
        if self.request:
            action = self.action_map.get(self.request.method.lower())
            if action in SELFSERVICE_ACTIONS:
                result = [SelfServiceAuthentication()] + result
        return result

    def get_permissions(self):
        if self.request.auth == "selfservice" and self.action in SELFSERVICE_ACTIONS:
            return []
        return super().get_permissions()

    def list(self, request):
        ordering = request.GET.get("ordering")
        connector = SQLconnector(user=request.user, ordering=ordering)
        try:
            page_size = int(request.GET.get("page_size"))
        except (TypeError, ValueError):
            page_size = request.user.parameters.get_value("messages_per_page")
        total = connector.messages_count(request)
        if page_size < 1:
            # -1 means "All" in the frontend table
            page_size = max(total, 1)
        paginator = Paginator(total, page_size)
        page_num = int(request.GET.get("page", 1))
        page = paginator.getpage(page_num)
        if not page:
            serializer = self.get_serializer(
                {
                    "count": 0,
                    "first_index": 0,
                    "last_index": 0,
                    "prev_page": None,
                    "next_page": None,
                    "results": [],
                }
            )
            return response.Response(serializer.data)
        email_list = connector.fetch(page.id_start, page.id_stop)
        serializer = self.get_serializer(
            {
                "count": total,
                "first_index": page_num * page_size,
                "last_index": (page_num * page_size) + len(email_list),
                "prev_page": page.previous_page_number if page.has_previous else None,
                "next_page": page.next_page_number if page.has_next else None,
                "results": email_list,
            }
        )
        return response.Response(serializer.data)

    def retrieve(self, request, pk):
        rcpt = request.GET.get("rcpt")
        if rcpt is None:
            return response.Response({"error": _("Invalid request")}, status=400)
        self._check_message_access(request, pk)
        if request.user:
            if request.user.email == rcpt:
                SQLconnector().set_msgrcpt_status(rcpt, pk, "V")
            elif hasattr(request.user, "mailbox"):
                mb = request.user.mailbox
                if rcpt == mb.full_address or rcpt in mb.alias_addresses:
                    SQLconnector().set_msgrcpt_status(rcpt, pk, "V")
        mail = SQLemail(pk.encode("ascii"), dformat="plain")
        serializer = self.get_serializer(mail)
        return response.Response(serializer.data)

    @action(methods=["get"], detail=True)
    def headers(self, request, pk):
        self._check_message_access(request, pk)
        email = SQLemail(pk.encode("ascii"))
        headers = []
        for name in email.msg.keys():
            headers.append({"name": name, "value": email.get_header(email.msg, name)})
        serializer = self.get_serializer({"headers": headers})
        return response.Response(serializer.data)

    def _release_selection(self, request, selection):
        connector = SQLconnector()
        msgrcpts = []
        for item in selection:
            self._check_message_access(request, item["mailid"], item["rcpt"])
            msgrcpts += [
                (
                    item["mailid"],
                    connector.get_recipient_message(item["rcpt"], item["mailid"]),
                )
            ]
        if (
            not request.user or request.user.role == "SimpleUsers"
        ) and not param_tools.get_global_parameter("user_can_release"):
            for i, msgrcpt in msgrcpts:
                connector.set_msgrcpt_status(smart_str(msgrcpt.rid.email), i, "p")
            log_quarantine_action(
                request,
                "amavis.quarantine.release_requested",
                "release requested",
                [(i, smart_str(msgrcpt.rid.email)) for i, msgrcpt in msgrcpts],
            )
            return response.Response({"status": "pending"})

        amr = AMrelease()
        error = None
        released = []
        for mid, rcpt in msgrcpts:
            # we can't use the .mail relation on rcpt because it leads to
            # an error on Postgres (memoryview pickle error).
            mail = models.Msgs.objects.get(pk=mid.encode("ascii"))
            result = amr.sendreq(mid, mail.secret_id, rcpt.rid.email)
            if result:
                connector.set_msgrcpt_status(smart_str(rcpt.rid.email), mid, "R")
                released.append((mid, smart_str(rcpt.rid.email)))
            else:
                error = result
                break

        if released:
            log_quarantine_action(
                request, "amavis.quarantine.released", "released", released
            )
        if error:
            return response.Response({"status": error})

        return response.Response({"status": "released"})

    @action(methods=["post"], detail=False)
    def release_selection(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._release_selection(request, serializer.validated_data["selection"])

    @action(methods=["post"], detail=True)
    def release(self, request, pk):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._release_selection(request, [serializer.validated_data])

    def _delete_selection(self, request, selection):
        connector = SQLconnector()
        for item in selection:
            self._check_message_access(request, item["mailid"], item["rcpt"])
            connector.set_msgrcpt_status(item["rcpt"], item["mailid"], "D")
        log_quarantine_action(
            request,
            "amavis.quarantine.deleted",
            "deleted",
            [(item["mailid"], item["rcpt"]) for item in selection],
        )
        return response.Response(status=204)

    @action(methods=["post"], detail=False)
    def delete_selection(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._delete_selection(request, serializer.validated_data["selection"])

    @action(methods=["post"], detail=True)
    def delete(self, request, pk):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._delete_selection(request, [serializer.validated_data])

    @action(methods=["post"], detail=False)
    def mark_selection(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        for item in serializer.validated_data["selection"]:
            self._check_message_access(request, item["mailid"], item["rcpt"])
        if not manual_learning_enabled(request.user):
            return response.Response({"status": "ok"})
        if request.user.role == "SimpleUsers":
            # SpamassassinClient always uses the user's own database here
            recipient_db = "user"
        else:
            conf = dict(param_tools.get_global_parameters("amavis"))
            allowed = [
                db
                for db, enabled in (
                    ("global", request.user.role == "SuperAdmins"),
                    ("domain", conf["domain_level_learning"]),
                    ("user", conf["user_level_learning"]),
                )
                if enabled
            ]
            # never empty: manual_learning_enabled() checked above
            recipient_db = serializer.validated_data.get("database") or allowed[0]
            if recipient_db not in allowed:
                raise exceptions.ValidationError(
                    {"database": _("You are not allowed to use this database")}
                )
        queue = django_rq.get_queue("modoboa")
        queue.enqueue(
            tasks.manual_learning,
            request.user.pk,
            serializer.validated_data["type"],
            serializer.validated_data["selection"],
            recipient_db,
        )
        log_quarantine_action(
            request,
            "amavis.quarantine.marked",
            f"marked as {serializer.validated_data['type']}",
            [
                (item["mailid"], item["rcpt"])
                for item in serializer.validated_data["selection"]
            ],
            type=serializer.validated_data["type"],
        )
        return response.Response(status=204)


class PolicyViewSet(
    mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet
):

    permission_classes = (permissions.IsAuthenticated, CanViewDomain)
    serializer_class = serializers.PolicySerializer

    def get_queryset(self):
        domains = [
            f"@{name}"
            for name in admin_models.Domain.objects.get_for_admin(
                self.request.user
            ).values_list("name", flat=True)
        ]
        return models.Policy.objects.filter(users__email__in=domains)

    def get_object(self):
        """Return the object the view is displaying."""
        domain = get_object_or_404(admin_models.Domain, pk=self.kwargs["pk"])
        queryset = self.filter_queryset(self.get_queryset())
        obj = queryset.filter(users__email=f"@{domain.name}").first()
        if obj is None:
            raise Http404

        # May raise a permission denied
        self.check_object_permissions(self.request, obj)

        return obj
