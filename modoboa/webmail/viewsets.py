"""Webmail viewsets."""

from email.mime.text import MIMEText

from django import forms
from django.conf import settings
from django.core.validators import validate_email
from django.http import Http404, HttpResponse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _

from rest_framework import mixins, parsers, response, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated

from modoboa.admin import models as admin_models
from modoboa.lib import exceptions
from modoboa.lib.paginator import Paginator
from modoboa.lib.web_utils import size2integer
from modoboa.lib.viewsets import HasMailbox
from modoboa.parameters import tools as param_tools
from modoboa.webmail import constants, lib, models, serializers
from modoboa.webmail.exceptions import ImapError, WebmailInternalError
from modoboa.webmail.lib import attachments
from modoboa.webmail.lib.utils import allowed_sender_addresses, convert_body
from modoboa.webmail.lib.imaputils import UID_RE, PARTNUM_RE
from modoboa.webmail.lib.sendmail import send_mail, schedule_email


def _validate_mailid(value):
    """Reject message identifiers that could inject IMAP commands."""
    if not value or not UID_RE.match(value):
        raise exceptions.BadRequest(_("Invalid message identifier"))
    return value


def _validate_page(value: str) -> int:
    """Return a page number, rejecting values that aren't one."""
    if not value.isdigit():
        raise exceptions.BadRequest(_("Invalid page number"))
    return int(value)


def _validate_partnum(value):
    """Reject MIME part numbers that could inject IMAP commands."""
    if not value or not PARTNUM_RE.match(value):
        raise exceptions.BadRequest(_("Invalid part number"))
    return value


def _validate_search(value):
    """Reject control characters that could inject IMAP commands."""
    if value and any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise exceptions.BadRequest(_("Invalid search pattern"))
    return value


def is_special_mailbox(user, name: str) -> bool:
    """Is the given mailbox one the webmail relies on?

    INBOX (case-insensitive, as defined by RFC 3501), the folder holding
    scheduled messages and the folders chosen in the user preferences.
    """
    if name.upper() == "INBOX" or name == constants.MAILBOX_NAME_SCHEDULED:
        return True
    return name in {
        user.parameters.get_value(parameter)
        for parameter in constants.SPECIAL_MAILBOX_PARAMETERS
    }


class ImapConnectionMixin:
    """Close the IMAP connection of the request once it is over.

    Every operation of a request shares one connection (see
    ``get_imapconnector``); it is closed here, even if the view raised.
    """

    def dispatch(self, request, *args, **kwargs):
        try:
            return super().dispatch(request, *args, **kwargs)
        finally:
            lib.close_imapconnector(request)


class UserMailboxViewSet(ImapConnectionMixin, viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated, HasMailbox)

    def get_serializer_class(self):
        if self.action == "quota":
            return serializers.UserMailboxQuotaSerializer
        if self.action == "unseen":
            return serializers.UserMailboxUnseenSerializer
        if self.action == "status":
            return serializers.UserMailboxStatusSerializer
        if self.action in ["create", "compress", "empty", "delete"]:
            return serializers.UserMailboxInputSerializer
        if self.action == "rename":
            return serializers.UserMailboxUpdateSerializer
        if self.action == "subscriptions":
            if self.request.method == "POST":
                return serializers.SubscriptionUpdateSerializer
            return serializers.SubscriptionsSerializer
        if self.action == "acl":
            if self.request.method == "PUT":
                return serializers.MailboxShareInputSerializer
            if self.request.method == "DELETE":
                return serializers.MailboxShareDeleteSerializer
            return serializers.MailboxSharesSerializer
        if self.action == "rights":
            return serializers.MailboxRightsSerializer
        if self.action == "share_candidates":
            return serializers.ShareCandidateSerializer
        return serializers.UserMailboxesSerializer

    def list(self, request):
        parent_mailbox = request.GET.get("mailbox")
        with lib.get_imapconnector(request) as imapc:
            mboxes = imapc.getmboxes(
                request.user,
                parent_mailbox,
                subscribed_only=request.user.parameters.get_value(
                    "subscribed_folders_only"
                ),
            )
        serializer = self.get_serializer(
            {
                "mailboxes": mboxes,
                "hdelimiter": imapc.hdelimiter,
                "sharing_enabled": imapc.sharing_enabled,
            }
        )
        return response.Response(serializer.data)

    @action(methods=["get"], detail=False)
    def quota(self, request):
        mailbox = request.GET.get("mailbox")
        if mailbox is None:
            raise Http404
        with lib.get_imapconnector(request) as imapc:
            imapc.getquota(mailbox)
            serializer = self.get_serializer(imapc)
        return response.Response(serializer.data)

    @action(methods=["get"], detail=False)
    def unseen(self, request):
        """Get unseen messages counter for given mailbox."""
        mailbox = request.GET.get("mailbox")
        if mailbox is None:
            raise Http404
        with lib.get_imapconnector(request) as imapc:
            serializer = self.get_serializer(
                {"counter": imapc.unseen_messages(mailbox)}
            )
        return response.Response(serializer.data)

    @action(methods=["get"], detail=False)
    def status(self, request):
        """Tell whether the content of a mailbox changed, cheaply.

        Meant to be polled: the listing is only requested again when the
        state differs from the one it came with.
        """
        mailbox = request.GET.get("mailbox")
        if mailbox is None:
            raise Http404
        with lib.get_imapconnector(request) as imapc:
            serializer = self.get_serializer(imapc.mailbox_state(mailbox))
        return response.Response(serializer.data)

    def create(self, request):
        serializer = serializers.UserMailboxInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with lib.get_imapconnector(request) as imapc:
            imapc.create_folder(
                serializer.validated_data["name"],
                serializer.validated_data.get("parent_mailbox") or None,
            )
        return response.Response(serializer.validated_data, status=201)

    @action(methods=["post"], detail=False)
    def rename(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Moving a mailbox under another parent is a rename too
        if is_special_mailbox(request.user, serializer.validated_data["oldname"]):
            raise exceptions.BadRequest(
                _("This mailbox is used by the webmail and can't be renamed")
            )
        with lib.get_imapconnector(request) as imapc:
            oldname, oldparent = lib.separate_mailbox(
                serializer.validated_data["oldname"], sep=imapc.hdelimiter
            )
            name = serializer.validated_data["name"]
            parent = serializer.validated_data.get("parent_mailbox") or None
            if name != oldname or parent != oldparent:
                newname = (
                    name if parent is None else imapc.hdelimiter.join([parent, name])
                )
                imapc.rename_folder(oldname, newname)
        return response.Response(serializer.validated_data)

    @action(methods=["post"], detail=False)
    def compress(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with lib.get_imapconnector(request) as imapc:
            imapc.compact(serializer.validated_data["name"])
        return response.Response(status=204)

    @action(methods=["post"], detail=False)
    def empty(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mailbox = serializer.validated_data["name"]
        if mailbox != request.user.parameters.get_value("trash_folder"):
            raise Http404
        with lib.get_imapconnector(request) as imapc:
            imapc.empty(mailbox)
        return response.Response(status=204)

    @action(methods=["post"], detail=False)
    def delete(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        name = serializer.validated_data["name"]
        if is_special_mailbox(request.user, name):
            raise exceptions.BadRequest(
                _("This mailbox is used by the webmail and can't be deleted")
            )
        with lib.get_imapconnector(request) as imapc:
            imapc.delete_folder(name)
        return response.Response(status=204)

    @action(methods=["get", "post"], detail=False)
    def subscriptions(self, request):
        """List or update IMAP folder subscriptions for the current user."""
        if request.method == "GET":
            with lib.get_imapconnector(request) as imapc:
                mboxes = imapc.get_subscriptions()
                serializer = self.get_serializer(
                    {"mailboxes": mboxes, "hdelimiter": imapc.hdelimiter}
                )
            return response.Response(serializer.data)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with lib.get_imapconnector(request) as imapc:
            for change in serializer.validated_data["changes"]:
                if change["subscribed"]:
                    imapc.subscribe_folder(change["name"])
                else:
                    imapc.unsubscribe_folder(change["name"])
        return response.Response(status=204)

    def _check_sharing(self, imapc) -> None:
        if not imapc.sharing_enabled:
            raise exceptions.BadRequest(_("Folder sharing is not available"))

    @action(methods=["get", "put", "delete"], detail=False)
    def acl(self, request):
        """List, set or remove the shares of a folder.

        Shares apply to the existing subfolders too: new ones inherit
        the rights of their parent.
        """
        with lib.get_imapconnector(request) as imapc:
            self._check_sharing(imapc)
            if request.method == "GET":
                mailbox = request.GET.get("mailbox")
                if mailbox is None:
                    raise Http404
                shares = [
                    {
                        "grantee": grantee,
                        "level": constants.get_sharing_level(rights),
                        "rights": rights,
                    }
                    for grantee, rights in imapc.get_acl(mailbox).items()
                    if grantee != request.user.username
                ]
                serializer = self.get_serializer({"mailbox": mailbox, "shares": shares})
                return response.Response(serializer.data)
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            mailbox = serializer.validated_data["mailbox"]
            grantee = serializer.validated_data["grantee"]
            for name in [mailbox] + imapc.get_subfolders(mailbox):
                if request.method == "PUT":
                    level = serializer.validated_data["level"]
                    imapc.set_acl(name, grantee, constants.SHARING_LEVELS[level])
                else:
                    imapc.delete_acl(name, grantee)
        return response.Response(status=204)

    @action(methods=["get"], detail=False)
    def rights(self, request):
        """Rights of the current user on a folder (RFC 4314 letters)."""
        mailbox = request.GET.get("mailbox")
        if mailbox is None:
            raise Http404
        with lib.get_imapconnector(request) as imapc:
            self._check_sharing(imapc)
            serializer = self.get_serializer({"rights": imapc.get_my_rights(mailbox)})
        return response.Response(serializer.data)

    @action(methods=["get"], detail=False, url_path="share-candidates")
    def share_candidates(self, request):
        """Accounts the current user can share folders with."""
        candidates = admin_models.Mailbox.objects.get_share_candidates(
            request.user.mailbox
        ).select_related("user", "domain")
        serializer = self.get_serializer(candidates, many=True)
        return response.Response(serializer.data)


class UserEmailViewSet(ImapConnectionMixin, viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated, HasMailbox)

    def get_serializer_class(self):
        if self.action == "list":
            return serializers.PaginatedEmailListSerializer
        if self.action == "threads":
            return serializers.PaginatedThreadListSerializer
        if self.action == "thread":
            return serializers.ThreadSerializer
        if self.action in ["move", "delete", "mark_as_junk", "mark_as_not_junk"]:
            return serializers.MoveSelectionSerializer
        if self.action == "flag":
            return serializers.FlagSelectionSerializer
        if self.action == "tag":
            return serializers.TagSelectionSerializer
        if self.action == "invitation":
            return serializers.InvitationSerializer
        return serializers.EmailSerializer

    def list(self, request):
        mailbox = request.GET.get("mailbox", "INBOX")
        search = _validate_search(request.GET.get("search"))
        with lib.get_imapconnector(request) as imapc:
            # Read before the listing: a change made in between is seen
            # as a change by the next poll, never missed.
            status = imapc.mailbox_state(mailbox)
            if search:
                # The single search field of the interface looks for the
                # pattern in the headers and in the body
                imapc.parse_search_parameters("all", search)
            if request.GET.get("tag"):
                imapc.filter_by_keyword(request.GET["tag"])
            total = imapc.messages_count(mbox=mailbox)
            messages_per_page = request.user.parameters.get_value("messages_per_page")
            paginator = Paginator(total, messages_per_page)
            page_num = _validate_page(request.GET.get("page", "1"))
            page = paginator.getpage(page_num)
            if not page:
                serializer = self.get_serializer(
                    {
                        "count": 0,
                        "first_index": 0,
                        "last_index": 0,
                        "prev_page": None,
                        "next_page": None,
                        **status,
                        "results": [],
                    }
                )
                return response.Response(serializer.data)

            content = imapc.fetch(page.id_start, page.id_stop, mbox=mailbox)
        content = [dict(msg) for msg in content]
        first_index = (page_num - 1) * messages_per_page + 1
        serializer = self.get_serializer(
            {
                "count": total,
                "first_index": first_index,
                "last_index": first_index + len(content) - 1,
                "prev_page": page.previous_page_number if page.has_previous else None,
                "next_page": page.next_page_number if page.has_next else None,
                **status,
                "results": content,
            }
        )
        return response.Response(serializer.data)

    @action(methods=["get"], detail=False)
    def threads(self, request):
        """List the conversations of a mailbox, page by page.

        The pagination applies to the threads, not to the messages: a
        page holds ``messages_per_page`` conversations.
        """
        mailbox = request.GET.get("mailbox", "INBOX")
        search = _validate_search(request.GET.get("search"))
        page_num = _validate_page(request.GET.get("page", "1"))
        messages_per_page = request.user.parameters.get_value("messages_per_page")
        with lib.get_imapconnector(request) as imapc:
            if not imapc.has_thread:
                # The server can't thread: the client stays in flat mode
                return response.Response(self._empty_thread_page(False))
            status = imapc.mailbox_state(mailbox)
            if search:
                # The single search field of the interface looks for the
                # pattern in the headers and in the body
                imapc.parse_search_parameters("all", search)
            if request.GET.get("tag"):
                imapc.filter_by_keyword(request.GET["tag"])
            total = imapc.threads_count(mbox=mailbox)
            paginator = Paginator(total, messages_per_page)
            page = paginator.getpage(page_num)
            if not page:
                return response.Response(self._empty_thread_page(True, status))

            content = imapc.fetch_threads(page.id_start, page.id_stop, mbox=mailbox)
        first_index = (page_num - 1) * messages_per_page + 1
        serializer = self.get_serializer(
            {
                "count": total,
                "first_index": first_index,
                "last_index": first_index + len(content) - 1,
                "prev_page": page.previous_page_number if page.has_previous else None,
                "next_page": page.next_page_number if page.has_next else None,
                "threading_supported": True,
                **status,
                "results": content,
            }
        )
        return response.Response(serializer.data)

    def _empty_thread_page(
        self, threading_supported: bool, status: dict | None = None
    ) -> dict:
        serializer = self.get_serializer(
            {
                "count": 0,
                "first_index": 0,
                "last_index": 0,
                "prev_page": None,
                "next_page": None,
                "threading_supported": threading_supported,
                **(status or {"state": None, "unseen": None}),
                "results": [],
            }
        )
        return serializer.data

    @action(methods=["get"], detail=False)
    def thread(self, request):
        """Return the messages of the conversation holding a message."""
        mailbox = request.GET.get("mailbox", "INBOX")
        mailid = _validate_mailid(request.GET.get("mailid"))
        with lib.get_imapconnector(request) as imapc:
            if not imapc.has_thread:
                serializer = self.get_serializer(
                    {"threading_supported": False, "results": []}
                )
                return response.Response(serializer.data)
            imapc.threads_count(mbox=mailbox)
            uids = next(
                (thread for thread in imapc.threads if mailid in thread), [mailid]
            )
            content = imapc.fetch_uids(uids, mailbox)
        content = [dict(msg) for msg in content]
        serializer = self.get_serializer(
            {"threading_supported": True, "results": content}
        )
        return response.Response(serializer.data)

    def move_selection(self, request, destination: str | None = None) -> int:
        """Move selected messages to the given mailbox."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if destination is None:
            if "destination" not in serializer.validated_data:
                raise exceptions.BadRequest("No destination provided")
            destination = serializer.validated_data["destination"]
        with lib.get_imapconnector(request) as mbc:
            mbc.move(
                ",".join(serializer.validated_data["selection"]),
                serializer.validated_data["source"],
                destination,
            )
        return len(serializer.validated_data["selection"])

    @action(
        methods=["post"],
        detail=False,
        serializer_class=serializers.MoveSelectionSerializer,
    )
    def move(self, request):
        count = self.move_selection(request)
        return response.Response({"count": count})

    @action(
        methods=["post"],
        detail=False,
        serializer_class=serializers.MoveSelectionSerializer,
    )
    def delete(self, request):
        count = self.move_selection(
            request, request.user.parameters.get_value("trash_folder")
        )
        return response.Response({"count": count})

    @action(
        methods=["post"],
        detail=False,
        serializer_class=serializers.MoveSelectionSerializer,
    )
    def mark_as_junk(self, request):
        count = self.move_selection(
            request, request.user.parameters.get_value("junk_folder")
        )
        return response.Response({"count": count})

    @action(
        methods=["post"],
        detail=False,
        serializer_class=serializers.MoveSelectionSerializer,
    )
    def mark_as_not_junk(self, request):
        count = self.move_selection(request, "INBOX")
        return response.Response({"count": count})

    @action(
        methods=["post"],
        detail=False,
        serializer_class=serializers.FlagSelectionSerializer,
    )
    def flag(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with lib.get_imapconnector(request) as imapc:
            getattr(imapc, f"mark_messages_{serializer.validated_data['status']}")(
                serializer.validated_data["mailbox"],
                serializer.validated_data["selection"],
            )
        return response.Response({"count": len(serializer.validated_data["selection"])})

    @action(
        methods=["post"],
        detail=False,
        serializer_class=serializers.TagSelectionSerializer,
    )
    def tag(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with lib.get_imapconnector(request) as imapc:
            getattr(imapc, f"{data['action']}_keyword")(
                data["mailbox"], data["selection"], data["tag"]
            )
        return response.Response({"count": len(data["selection"])})

    @action(methods=["get"], detail=False)
    def content(self, request):
        mailbox = request.GET.get("mailbox", "INBOX")
        mailid = request.GET.get("mailid")
        if not mailbox or not mailid:
            raise Http404
        _validate_mailid(mailid)
        context = self.request.GET.get("context")
        if context in ["reply", "forward"]:
            # Loaded into the editor: in the format it starts with
            dformat = request.user.parameters.get_value("editor")
        else:
            dformat = request.user.parameters.get_value("displaymode")
        if "dformat" in request.GET:
            dformat = request.GET.get("dformat")
        if context == "edit":
            # A draft is loaded in its own format unless one is requested
            dformat = request.GET.get("dformat")
        # Links and images are two distinct choices of the reader
        links = request.GET.get("links", "0") == "1"
        images = request.GET.get("images", "0") == "1"
        if context and context in ["reply", "forward", "edit"]:
            modclass = getattr(lib, f"{context.capitalize()}Modifier")
            email = modclass(
                request,
                f"{mailbox}:{mailid}",
                dformat=dformat,
                links=links,
                images=images,
            )
        else:
            email = lib.ImapEmail(
                request,
                f"{mailbox}:{mailid}",
                dformat=dformat,
                links=links,
                images=images,
            )
            email.fetch_headers()
        serializer = serializers.EmailSerializer(email)
        return response.Response(serializer.data)

    @action(methods=["get"], detail=False)
    def source(self, request):
        mailbox = request.GET.get("mailbox", "INBOX")
        mailid = request.GET.get("mailid")
        if not mailbox or not mailid:
            raise Http404
        _validate_mailid(mailid)
        email = lib.ImapEmail(
            request,
            f"{mailbox}:{mailid}",
        )
        return response.Response({"source": email.source})

    @action(methods=["get"], detail=False)
    def attachment(self, request):
        mailbox = request.GET.get("mailbox", "INBOX")
        mailid = request.GET.get("mailid")
        partnum = request.GET.get("partnum")
        if not mailbox or not mailid or not partnum:
            raise Http404
        _validate_mailid(mailid)
        _validate_partnum(partnum)
        with lib.get_imapconnector(request) as imapc:
            partdef, payload = imapc.fetchpart(mailid, mailbox, partnum)
        if partdef is None:
            # The part exists but is not an attachment
            raise Http404
        content = lib.decode_payload(partdef["encoding"], payload)
        resp = HttpResponse(content)
        resp["Content-Type"] = partdef["Content-Type"]
        resp["Content-Disposition"] = content_disposition_header(True, "attachment")
        # The size given by the server is the one of the encoded part
        resp["Content-Length"] = len(resp.content)
        return resp

    # The calendars app is imported in the methods: it may be disabled

    def _get_invitation(self, request, params):
        """Fetch and parse the calendar part of a message."""
        from modoboa.calendars import invitations

        _validate_mailid(params["mailid"])
        _validate_partnum(params["partnum"])
        with lib.get_imapconnector(request) as imapc:
            partdef, payload = imapc.fetchpart(
                params["mailid"], params["mailbox"], params["partnum"]
            )
        if partdef is None or partdef["Content-Type"] not in constants.CALENDAR_TYPES:
            raise Http404
        content = lib.decode_payload(partdef["encoding"], payload)
        max_size = size2integer(
            request.localconfig.parameters.get_value(
                "max_ics_file_size", app="calendars"
            )
        )
        if len(content) > max_size:
            raise exceptions.BadRequest(_("The calendar data is too big"))
        try:
            return invitations.parse(content)
        except invitations.InvitationError as exc:
            raise exceptions.BadRequest(str(exc)) from exc

    @action(methods=["get", "post"], detail=False)
    def invitation(self, request):
        """The event of a calendar part (iMIP), and actions on it."""
        if "modoboa.calendars" not in settings.MODOBOA_APPS:
            raise Http404
        from caldav.lib import error as caldav_error
        from modoboa.calendars import invitations

        data = request.data if request.method == "POST" else request.query_params
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        params = serializer.validated_data
        cal = self._get_invitation(request, params)
        addresses = allowed_sender_addresses(request.user)
        try:
            if request.method == "POST":
                self._apply_invitation_action(request, cal, addresses, params)
            result = invitations.describe(request, cal, addresses)
        except caldav_error.DAVError as exc:
            raise exceptions.InternalError(
                _("The calendar server could not be reached")
            ) from exc
        return response.Response(result)

    def _apply_invitation_action(self, request, cal, addresses, params):
        from modoboa.calendars import invitations

        action = params.get("action")
        if action is None:
            raise exceptions.BadRequest(_("No action provided"))
        try:
            invitations.apply(request, cal, action, addresses, params.get("calendar"))
        except invitations.InvitationError as exc:
            raise exceptions.BadRequest(str(exc)) from exc
        if action not in invitations.PARTSTATS:
            return
        # Sent once the calendar is up to date: if it fails, the user
        # only has to answer again
        attributes, ical = invitations.build_reply(request.user, cal, addresses, action)
        part = MIMEText(ical, "calendar", "utf-8")
        part.set_param("method", "REPLY")
        sent, error = send_mail(request, attributes, [], extra_parts=[part])
        if not sent:
            raise exceptions.BadRequest(_("Your answer could not be sent: %s") % error)


class ComposeSessionViewSet(ImapConnectionMixin, viewsets.GenericViewSet):
    permission_classes = (IsAuthenticated, HasMailbox)

    def initialize_request(self, request, *args, **kwargs):
        response = super().initialize_request(request, *args, **kwargs)
        if self.action == "attachments":
            request.upload_handlers.insert(0, attachments.AttachmentUploadHandler())
        return response

    def get_serializer_class(self):
        if self.action == "create":
            return serializers.CreateSessionSerializer
        if self.action in ("send", "prepare"):
            return serializers.SendEmailSerializer
        if self.action == "save":
            return serializers.SaveEmailSerializer
        if self.action == "allowed_senders":
            return serializers.AllowedSenderSerializer
        if self.action == "convert":
            return serializers.ConvertBodySerializer
        return serializers.ComposeSessionSerializer

    def retrieve(self, request, pk=None):
        manager = attachments.ComposeSessionManager(request.user.username)
        session = manager.get_content(pk)
        serializer = self.get_serializer(
            {"uid": pk, "attachments": session["attachments"]}
        )
        return response.Response(serializer.data)

    def create(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        manager = attachments.ComposeSessionManager(request.user.username)
        uid = manager.create()
        data = serializer.validated_data
        response_attrs = {"uid": uid}
        # The attachments of a draft being edited, or of a forwarded
        # message, are copied into the session
        source = None
        if data.get("from_draft_message"):
            drafts_folder = request.user.parameters.get_value("drafts_folder")
            source = (drafts_folder, data["from_draft_message"])
        elif data.get("forward_mailid"):
            source = (data["forward_mailbox"], data["forward_mailid"])
        if source:
            mailbox, mailid = source
            email = lib.ImapEmail(request, f"{mailbox}:{mailid}")
            email.fetch_body_structure()
            for attachment in email.fetch_attachments():
                attachments.save_attachment(request, uid, **attachment)
            response_attrs["attachments"] = manager.get_content(uid)["attachments"]

        serializer = serializers.ComposeSessionSerializer(
            response_attrs, context=self.get_serializer_context()
        )
        return response.Response(serializer.data, status=201)

    @action(methods=["post"], detail=True)
    def save(self, request, pk):
        manager = attachments.ComposeSessionManager(request.user.username)
        context = self.get_serializer_context()
        context["attachments"] = manager.get_content(pk)["attachments"]
        serializer = self.get_serializer(data=request.data, context=context)
        serializer.is_valid(raise_exception=True)
        mailid = serializer.save()
        serializer.validated_data["mailid"] = mailid
        return response.Response(serializer.validated_data)

    @action(methods=["post"], detail=False)
    def convert(self, request):
        """Convert a body when the format of the editor changes.

        The text obtained is the one sent as the text part of HTML
        messages: there is one conversion only.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        body = convert_body(data["body"], data["source_format"], data["target_format"])
        return response.Response({"body": body})

    @action(methods=["get"], detail=False)
    def allowed_senders(self, request):
        addresses = [{"address": request.user.email}]
        for address in request.user.mailbox.alias_addresses:
            try:
                validate_email(address)
                addresses.append({"address": address})
            except forms.ValidationError:
                pass
        addresses += [
            {"address": address}
            for address in request.user.mailbox.senderaddress_set.values_list(
                "address", flat=True
            )
        ]
        serializer = self.get_serializer(addresses, many=True)
        return response.Response(serializer.data)

    @action(methods=["post"], detail=True, parser_classes=(parsers.MultiPartParser,))
    def attachments(self, request, pk):
        manager = attachments.ComposeSessionManager(request.user.username)
        session = manager.get_content(pk)
        max_count = param_tools.get_global_parameter("max_attachments_count")
        if len(session["attachments"]) >= max_count:
            return response.Response(
                {
                    "attachment": [
                        _("A message cannot carry more than %s attachments") % max_count
                    ]
                },
                status=400,
            )
        # Accessing request.FILES runs the upload handlers
        serializer = serializers.AttachmentUploadSerializer(data=request.FILES)
        if not serializer.is_valid():
            errors = serializer.errors
            handler = request.upload_handlers[0]
            if handler.toobig:
                errors["attachment"] = [
                    _("Attachment is too big (limit: %s)") % handler.maxsize
                ]
            return response.Response(errors, status=400)
        # Checked once the file is received: the size of the attachments
        # already uploaded is only known once the user is authenticated
        upload = serializer.validated_data["attachment"]
        max_total_size = size2integer(
            param_tools.get_global_parameter("max_attachments_total_size")
        )
        if (
            max_total_size
            and attachments.attachments_size(session) + upload.size > max_total_size
        ):
            return response.Response(
                {
                    "attachment": [
                        _("Attachments are too big (limit: %s for the whole message)")
                        % max_total_size
                    ]
                },
                status=400,
            )
        result = attachments.save_attachment_from_upload(request, pk, upload)
        return response.Response(result)

    @action(methods=["delete"], detail=True, url_path="attachments/(?P<name>[^/.]+)")
    def delete_attachment(self, request, pk, name):
        error = attachments.remove_attachment(request, pk, name)
        if error:
            return response.Response({"error": error}, status=400)
        return response.Response(status=204)

    # Stored as is in the session: JSON only
    @action(methods=["post"], detail=True, parser_classes=(parsers.JSONParser,))
    def prepare(self, request, pk):
        """Keep a message to send later in the compose session.

        A send request without data sends it: it stays small enough to be
        sent while the page of the user is being closed.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        manager = attachments.ComposeSessionManager(request.user.username)
        session = manager.get_content(pk)
        session["prepared"] = request.data
        manager.set_content(pk, session)
        return response.Response(status=204)

    @action(methods=["post"], detail=True)
    def send(self, request, pk):
        """Send an email based on the given compose session."""
        manager = attachments.ComposeSessionManager(request.user.username)
        data = request.data or manager.get_content(pk).get("prepared", {})
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        draft_mailid = serializer.validated_data.get("mailid")
        if serializer.validated_data.get("scheduled_datetime"):
            schedule_email(
                request,
                serializer.validated_data,
                manager.get_content(pk)["attachments"],
            )
            # The files now belong to the scheduled message: only drop the
            # compose session.
            manager.delete(pk)
            self._delete_draft(request, draft_mailid)
            # The sending job can't reach the mailbox of the user: the
            # original message is flagged as soon as the answer is scheduled
            self._flag_original_message(request, serializer.validated_data)
            return response.Response(status=204)

        status, error = send_mail(
            request,
            serializer.validated_data,
            manager.get_content(pk)["attachments"],
        )
        if status:
            attachments.remove_attachments_and_session(manager, pk)
            self._delete_draft(request, draft_mailid)
            self._flag_original_message(request, serializer.validated_data)
            return response.Response(status=204)
        return response.Response({"error": error}, status=400)

    def _flag_original_message(self, request, data: dict) -> None:
        """Flag the message this one replies to or forwards, once sent."""
        if "original_mailid" not in data:
            return
        try:
            with lib.get_imapconnector(request) as imapc:
                if data["original_action"] == "reply":
                    flag_message = imapc.msg_answered
                else:
                    flag_message = imapc.msg_forwarded
                flag_message(data["original_mailbox"], str(data["original_mailid"]))
        except (ImapError, WebmailInternalError):
            # The message is already sent: a missing flag is not an error
            pass

    def _delete_draft(self, request, mailid: int | None) -> None:
        """Remove the draft a message was composed from, once sent."""
        if mailid is None:
            return
        drafts_folder = request.user.parameters.get_value("drafts_folder")
        try:
            with lib.get_imapconnector(request) as imapc:
                imapc.delete_mail(drafts_folder, mailid)
        except ImapError:
            # The message is already sent: a leftover draft is not an error
            pass


class TagViewSet(viewsets.ModelViewSet):
    """The tags of the user.

    Deleting a tag leaves its keyword on the messages: removing it would
    mean going through every folder. It shows again if a tag with the
    same name is created.
    """

    permission_classes = (IsAuthenticated, HasMailbox)
    serializer_class = serializers.TagSerializer
    pagination_class = None

    def get_queryset(self):
        return models.Tag.objects.filter(account=self.request.user)

    def list(self, request, *args, **kwargs):
        models.Tag.objects.for_account(request.user)
        return super().list(request, *args, **kwargs)


class ScheduledMessageViewSet(
    ImapConnectionMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = (IsAuthenticated, HasMailbox)
    serializer_class = serializers.ScheduledMessageSerializer

    def get_queryset(self):
        return models.ScheduledMessage.objects.filter(account=self.request.user)

    def perform_destroy(self, instance):
        if instance.delete_imap_copy("trash_folder"):
            instance.delete()
