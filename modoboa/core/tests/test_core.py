"""Tests for core application."""

import importlib
from io import StringIO
import json
import pathlib
import shutil
import tempfile

import httmock
from dateutil.relativedelta import relativedelta
from oauth2_provider.models import get_access_token_model, get_application_model
from reversion import revisions as reversion
from reversion.models import Version

from django.apps import apps
from django.conf import settings
from django.core import mail
from django.core import management
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from modoboa.lib.tests import ModoTestCase, SimpleModoTestCase
from .. import factories, mocks, models


class AuthenticationTestCase(ModoTestCase):
    """Validate authentication scenarios."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        cls.account = factories.UserFactory(
            username="user@test.com", groups=("SimpleUsers",)
        )

    def test_authentication(self):
        """Validate simple case."""
        self.client.logout()
        data = {"username": "user@test.com", "password": "toto"}
        response = self.client.post(reverse("core:login"), data)
        self.assertEqual(response.status_code, 302)

        self.client.logout()
        data = {"username": "admin", "password": "password"}
        response = self.client.post(reverse("core:login"), data)
        self.assertEqual(response.status_code, 302)


class ManagementCommandsTestCase(SimpleModoTestCase):
    """Test management commands."""

    def setUp(self):
        super().setUp()
        # load_initial_data replaces BASE_DIR/frontend: never the real one
        base_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base_dir)
        override = override_settings(BASE_DIR=base_dir)
        override.enable()
        self.addCleanup(override.disable)

    def test_change_default_admin(self):
        """Use dedicated option."""
        management.call_command(
            "load_initial_data", "--admin-username", "modoadmin", "--dev"
        )
        self.assertTrue(self.client.login(username="modoadmin", password="password"))

    def test_random_admin_password(self):
        """Only the dev environment gets a well-known password."""
        out = StringIO()
        management.call_command("load_initial_data", stdout=out)
        password = out.getvalue().split("Initial password for admin: ")[1].split()[0]
        self.assertNotEqual(password, "password")
        self.assertTrue(self.client.login(username="admin", password=password))

    def test_init_data_non_duplicate_client_creation(self):
        """Test that the load_initial_data command does not create duplicates
        client for the frontend deployment."""
        app_model = get_application_model()
        management.call_command("load_initial_data")
        self.assertEqual(1, app_model.objects.filter(name="modoboa_frontend").count())
        management.call_command("load_initial_data")
        self.assertEqual(1, app_model.objects.filter(name="modoboa_frontend").count())

    def test_init_data_frontend_dir_creation(self):
        """Test that the load_initial_data command creates a frontend directory
        with symlinks to the shipped frontend files."""
        # Create our own dummy frontend directory if `vite` hasn’t been invoked yet
        frontend_src = pathlib.Path(__file__).parent.parent.parent / "frontend_dist"
        if not frontend_src.is_dir():
            (frontend_src / "dummy").mkdir(parents=True)
            self.addCleanup(shutil.rmtree, frontend_src)

        frontend_dir = pathlib.Path(settings.BASE_DIR) / "frontend"
        self.assertFalse(
            frontend_dir.exists(),
            f"frontend directory {frontend_dir} doesn’t exist before load_initial_data",
        )
        management.call_command("load_initial_data")
        self.assertTrue(
            frontend_dir.is_dir(),
            f"frontend directory {frontend_dir} is directory after load_initial_data",
        )
        for entry in frontend_dir.iterdir():
            if entry.name == "config.json":
                self.assertTrue(
                    entry.is_file() and not entry.is_symlink(),
                    f"frontend directory entry {entry} is regular file",
                )
                try:
                    content = json.loads(entry.read_text("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self.fail(
                        f"frontend directory entry {entry} is not UTF-8 encoded JSON"
                    )
                for key_name in (
                    "API_BASE_URL",
                    "OAUTH_AUTHORITY_URL",
                    "OAUTH_CLIENT_ID",
                    "OAUTH_REDIRECT_URI",
                    "OAUTH_POST_REDIRECT_URI",
                ):
                    self.assertIn(key_name, content)
            else:
                self.assertTrue(
                    entry.is_symlink(), f"frontend directory entry {entry} is symlink"
                )

    def test_init_data_relative_urls(self):
        """Test behavior of --relative-urls-in-config option."""
        # Create our own dummy frontend directory if `vite` hasn’t been invoked yet
        frontend_src = pathlib.Path(__file__).parent.parent.parent / "frontend_dist"
        if not frontend_src.is_dir():
            (frontend_src / "dummy").mkdir(parents=True)
            self.addCleanup(shutil.rmtree, frontend_src)

        management.call_command("load_initial_data", "--relative-urls-in-config")
        frontend_dir = pathlib.Path(settings.BASE_DIR) / "frontend"
        filepath = f"{frontend_dir}/config.json"
        self.assertTrue(frontend_dir.exists())
        with open(filepath) as fp:
            config = json.loads(fp.read())
        for param in [
            "API_BASE_URL",
            "API_DOC_URL",
            "OAUTH_REDIRECT_URI",
            "OAUTH_POST_REDIRECT_URI",
        ]:
            self.assertFalse(config[param].startswith("http"))

    def test_generate_postfix_maps(self):
        """Run generate_postfix_maps command"""

        workdir = tempfile.mkdtemp()
        # test SQLite URL
        management.call_command(
            "generate_postfix_maps",
            "--dburl",
            "sqlite://testdb.sqlite",
            "--destdir",
            workdir,
        )

        workdir = tempfile.mkdtemp()
        # test PostgreSQL URL
        management.call_command(
            "generate_postfix_maps",
            "--dburl",
            "postgres://user:password@localhost/testdb",
            "--destdir",
            workdir,
        )

        workdir = tempfile.mkdtemp()
        # test MySQL URL
        management.call_command(
            "generate_postfix_maps",
            "--dburl",
            "mysql://user:password@localhost/testdb",
            "--destdir",
            workdir,
        )

    def test_clean_inactive_accounts(self):
        """Run clean_inactive_accounts command."""
        management.call_command("load_initial_data")

        # no inactive account, should exit normaly
        management.call_command("clean_inactive_accounts")

        last_login = timezone.now() - relativedelta(days=45)
        account = factories.UserFactory(
            username="user1@domain.test", groups=("SimpleUsers",), last_login=last_login
        )
        management.call_command("clean_inactive_accounts", "--dry-run")
        account.refresh_from_db()
        self.assertTrue(account.is_active)

        out = StringIO()
        management.call_command(
            "clean_inactive_accounts", "--verbose", "--dry-run", stdout=out
        )
        self.assertIn("user1@domain.test", out.getvalue())

        # Disable account account threshold
        self.set_global_parameter("enable_inactive_accounts", False)
        out = StringIO()
        management.call_command("clean_inactive_accounts", "--verbose", stdout=out)
        self.assertIn("Inactive accounts detection is disabled.", out.getvalue())

        self.set_global_parameter("enable_inactive_accounts", True)
        get_access_token_model().objects.create(
            user=account,
            token="access-token",
            expires=timezone.now() + relativedelta(hours=1),
        )
        management.call_command("clean_inactive_accounts", "--silent")
        account.refresh_from_db()
        self.assertFalse(account.is_active)
        self.assertFalse(get_access_token_model().objects.filter(user=account).exists())

        account.is_active = True
        account.save(update_fields=["is_active"])

        management.call_command("clean_inactive_accounts", "--silent", "--delete")
        with self.assertRaises(models.User.DoesNotExist):
            account.refresh_from_db()

    def test_clean_inactive_accounts_mail_logins(self):
        """IMAP/POP3 logins count as activity."""
        management.call_command("load_initial_data")
        old = timezone.now() - relativedelta(days=45)

        def account(name, last_login=None, mail_login=None):
            user = factories.UserFactory(
                username=name, groups=("SimpleUsers",), last_login=last_login
            )
            if mail_login:
                models.MailLogin.objects.create(
                    username=name,
                    service="imap",
                    remote_ip="10.0.0.1",
                    last_access=int(mail_login.timestamp()),
                )
            return user

        imap_user = account("imap@domain.test", old, timezone.now())
        stale = account("stale@domain.test", None, old)
        never = account("never@domain.test")
        imap_only = account("imaponly@domain.test", None, timezone.now())

        out = StringIO()
        management.call_command(
            "clean_inactive_accounts", "--verbose", "--dry-run", stdout=out
        )
        self.assertIn("last mail login: 20", out.getvalue())
        management.call_command("clean_inactive_accounts", "--silent")
        for user, active in (
            (imap_user, True),
            (stale, False),
            (never, True),
            (imap_only, True),
        ):
            user.refresh_from_db()
            self.assertEqual(user.is_active, active, user.username)

    def test_mail_logins_follow_account(self):
        """Mail logins follow renames and go with the account."""
        management.call_command("load_initial_data")
        user = factories.UserFactory(username="old@domain.test")
        models.MailLogin.objects.create(
            username="old@domain.test", service="imap", last_access=1
        )
        # Left by a former account with the same name
        models.MailLogin.objects.create(
            username="new@domain.test", service="imap", last_access=2
        )
        user.username = "new@domain.test"
        user.save()
        self.assertEqual(
            list(models.MailLogin.objects.values_list("username", "last_access")),
            [("new@domain.test", 1)],
        )
        user.delete()
        self.assertFalse(models.MailLogin.objects.exists())

    def test_add_allowed_hosts(self):
        with self.assertRaises(management.CommandError):
            management.call_command(
                "add_allowed_hosts", "app1.domain.tld", "app2.domain.tld"
            )
        management.call_command("load_initial_data")
        management.call_command(
            "add_allowed_hosts", "app1.domain.tld", "app2.domain.tld"
        )
        app_model = get_application_model()
        app = app_model.objects.filter(name="modoboa_frontend").first()
        self.assertIn("app1.domain.tld", app.redirect_uris)
        self.assertIn("app2.domain.tld", app.redirect_uris)
        self.assertIn("app1.domain.tld", app.post_logout_redirect_uris)
        self.assertIn("app2.domain.tld", app.post_logout_redirect_uris)

        # Check if same hostname is not added more than once
        uri_count = len(app.redirect_uris.split(" "))
        management.call_command(
            "add_allowed_hosts", "app1.domain.tld", "app2.domain.tld"
        )
        app.refresh_from_db()
        self.assertEqual(len(app.redirect_uris.split(" ")), uri_count)


class APICommunicationTestCase(ModoTestCase):
    """Check communication with the API."""

    def test_management_command(self):
        """Check command."""
        with httmock.HTTMock(
            mocks.modo_api_instance_search,
            mocks.modo_api_instance_create,
            mocks.modo_api_instance_update,
            mocks.modo_api_versions,
        ):
            management.call_command("communicate_with_public_api")
        self.assertEqual(models.LocalConfig.objects.first().api_pk, 100)
        self.assertEqual(len(mail.outbox), 0)

        # Enable notifications
        self.set_global_parameter("send_new_versions_email", True)
        self.set_global_parameter("new_versions_email_rcpt", "postmaster@domain.test")
        with httmock.HTTMock(
            mocks.modo_api_instance_search,
            mocks.modo_api_instance_create,
            mocks.modo_api_instance_update,
            mocks.modo_api_versions,
        ):
            management.call_command("communicate_with_public_api")
        self.assertEqual(len(mail.outbox), 1)

        # Call once again and check no new notification has been sent
        self.set_global_parameter("send_new_versions_email", True)
        with httmock.HTTMock(
            mocks.modo_api_instance_search,
            mocks.modo_api_instance_create,
            mocks.modo_api_instance_update,
            mocks.modo_api_versions,
        ):
            management.call_command("communicate_with_public_api")
        self.assertEqual(len(mail.outbox), 1)

        # Make sure no new notification is sent when no updates
        with httmock.HTTMock(
            mocks.modo_api_instance_search,
            mocks.modo_api_instance_create,
            mocks.modo_api_instance_update,
            mocks.modo_api_versions_no_update,
        ):
            management.call_command("communicate_with_public_api")
        self.assertEqual(len(mail.outbox), 1)


class RevisionPasswordTestCase(ModoTestCase):
    """Password hashes must never be stored in revision history."""

    def test_password_not_stored(self):
        user = factories.UserFactory(username="history@test.com")
        with reversion.create_revision():
            user.save()
        version = Version.objects.get_for_object(user).get()
        self.assertNotIn("password", version.field_dict)

    def test_migration_removes_existing_hashes(self):
        migration = importlib.import_module(
            "modoboa.core.migrations.0033_remove_password_from_revisions"
        )
        user = factories.UserFactory(username="legacy@test.com")
        with reversion.create_revision():
            user.save()
        version = Version.objects.get_for_object(user).get()
        # Simulate a version recorded before the password was excluded
        data = json.loads(version.serialized_data)
        data[0]["fields"]["password"] = "{MD5}legacy"
        version.serialized_data = json.dumps(data)
        version.save()

        migration.remove_password_from_revisions(apps, None)
        version.refresh_from_db()
        self.assertNotIn("password", json.loads(version.serialized_data)[0]["fields"])
