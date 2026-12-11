"""Inactive accounts cleanup tool."""

from datetime import UTC, datetime

from dateutil.relativedelta import relativedelta

from django.core.management.base import BaseCommand
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from modoboa.parameters import tools as param_tools
from ... import models


class Command(BaseCommand):
    """Management command to clean inactive accounts."""

    help = "Inactive accounts cleanup"  # NOQA:A003

    def add_arguments(self, parser):
        """Add extra arguments to command line."""
        parser.add_argument(
            "--delete",
            action="store_true",
            default=False,
            help="Delete inactive accounts (default is to disable)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Only look for inactive accounts, no action",
        )
        parser.add_argument(
            "--silent",
            action="store_true",
            default=False,
            help="Enable silent mode (no question)",
        )
        parser.add_argument(
            "--verbose", action="store_true", default=False, help="Enable verbose mode"
        )

    def _log_inactive_accounts(self, qset):
        """Log inactive accounts found."""
        print("The following inactive accounts have been found:", file=self.stdout)
        last_mail_access = (
            models.MailLogin.objects.filter(username=OuterRef("username"))
            .order_by("-last_access")
            .values("last_access")[:1]
        )
        qset = qset.annotate(last_mail_access=Subquery(last_mail_access))
        for account in qset.values("username", "last_login", "last_mail_access"):
            last_mail_login = account["last_mail_access"]
            if last_mail_login is not None:
                last_mail_login = datetime.fromtimestamp(last_mail_login, tz=UTC)
            print(
                "> {}\n    (last login: {}, last mail login: {})".format(
                    account["username"], account["last_login"], last_mail_login
                ),
                file=self.stdout,
            )

    def handle(self, *args, **options):
        """Command entry point."""
        if not param_tools.get_global_parameter("enable_inactive_accounts"):
            if options["verbose"]:
                print("Inactive accounts detection is disabled.", file=self.stdout)
            return
        inactive_account_threshold = param_tools.get_global_parameter(
            "inactive_account_threshold"
        )
        limit = timezone.now() - relativedelta(days=inactive_account_threshold)
        mail_logins = models.MailLogin.objects.values("username")
        recent_mail_logins = mail_logins.filter(last_access__gte=int(limit.timestamp()))
        # Accounts that never logged in, on the web or by IMAP/POP3, are kept
        qset = models.User.objects.filter(
            Q(last_login__lt=limit)
            | Q(last_login__isnull=True, username__in=mail_logins),
            is_active=True,
            is_superuser=False,
        ).exclude(username__in=recent_mail_logins)
        if not qset.exists():
            return
        if options["verbose"]:
            self._log_inactive_accounts(qset)
        if options["dry_run"]:
            return
        action = "delete" if options["delete"] else "disable"
        if not options["silent"]:
            answer = input(f"Do you want to {action} those accounts? (y/N) ")
            if not answer.lower().startswith("y"):
                return
        if action == "disable":
            for account in qset:
                account.revoke_oauth2_tokens()
            qset.update(is_active=False)
        else:
            qset.delete()
