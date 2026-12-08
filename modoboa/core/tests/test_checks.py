import os
import shutil
import tempfile
import uuid
from unittest import mock

from django.core.management import call_command
from django.test.utils import override_settings

from oauth2_provider.models import get_application_model

from modoboa.core import checks
from modoboa.lib.tests import SimpleModoTestCase


class CheckSessionCookieSecureTest(SimpleModoTestCase):
    def setUp(self):
        self.workdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.workdir)

    @override_settings(USE_TZ=False)
    def test_use_tz_false(self):
        """If USE_TZ is off provide one warning."""
        self.assertEqual(checks.check_use_tz_enabled(None), [checks.W001])

    @override_settings(USE_TZ=True)
    def test_use_tz_true(self):
        """If USE_TZ is on, there's no warning about it."""
        self.assertEqual(checks.check_use_tz_enabled(None), [])

    def test_rsa_private_key_exists(self):
        with override_settings(BASE_DIR=self.workdir):
            os.environ["OIDC_RSA_PRIVATE_KEY"] = "NONE"
            msgs = checks.check_rsa_private_key_exists(None)
            self.assertEqual(len(msgs), 1)
            self.assertTrue(os.path.exists(f"{self.workdir}/.env"))
            os.environ["OIDC_RSA_PRIVATE_KEY"] = "KEY"
            msgs = checks.check_rsa_private_key_exists(None)
            self.assertEqual(len(msgs), 0)

    def test_rsa_private_key_replaced_in_existing_env(self):
        """An empty or removed key is generated, other variables are kept."""
        for line in ["", "OIDC_RSA_PRIVATE_KEY=\n"]:
            with open(f"{self.workdir}/.env", "w") as fp:
                fp.write(f"FOO=bar\n{line}OTHER=baz")
            with (
                override_settings(BASE_DIR=self.workdir),
                mock.patch.dict(os.environ, clear=False),
            ):
                os.environ.pop("OIDC_RSA_PRIVATE_KEY", None)
                msgs = checks.check_rsa_private_key_exists(None)
            self.assertEqual(len(msgs), 1)
            with open(f"{self.workdir}/.env") as fp:
                lines = fp.read().splitlines()
            self.assertEqual(lines[:2], ["FOO=bar", "OTHER=baz"])
            self.assertEqual(len(lines), 3)
            self.assertTrue(
                lines[2].startswith(
                    'OIDC_RSA_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----'
                )
            )

    def test_dovecot_oauth_app_exists(self):
        get_application_model().objects.filter(name="Dovecot").delete()
        msgs = checks.check_dovecot_oauth_app()
        self.assertEqual(len(msgs), 1)
        client_secret = str(uuid.uuid4())
        call_command(
            "createapplication",
            "--name=Dovecot",
            "--skip-authorization",
            "--client-id=dovecot",
            f"--client-secret={client_secret}",
            "confidential",
            "client-credentials",
        )
        msgs = checks.check_dovecot_oauth_app()
        self.assertEqual(len(msgs), 0)

    def test_radicale_oauth_app_exists(self):
        get_application_model().objects.filter(name="Radicale").delete()
        msgs = checks.check_radicale_oauth_app()
        self.assertEqual(len(msgs), 1)
        client_secret = str(uuid.uuid4())
        call_command(
            "createapplication",
            "--name=Radicale",
            "--skip-authorization",
            "--client-id=radicale",
            f"--client-secret={client_secret}",
            "confidential",
            "client-credentials",
        )
        msgs = checks.check_radicale_oauth_app()
        self.assertEqual(len(msgs), 0)

    @override_settings(
        MODOBOA_APPS=[
            "modoboa",
            "modoboa.core",
            "modoboa.lib",
            "modoboa.admin",
            "modoboa.autoconfig",
            "modoboa.transport",
            "modoboa.relaydomains",
            "modoboa.limits",
            "modoboa.parameters",
            "modoboa.dnstools",
            "modoboa.policyd",
            "modoboa.maillog",
            "modoboa.pdfcredentials",
            "modoboa.dmarc",
            "modoboa.imap_migration",
            "modoboa.autoreply",
            "modoboa.sievefilters",
            "modoboa.webmail",
        ]
    )
    def test_radicale_oauth_app_skipped(self):
        get_application_model().objects.filter(name="Radicale").delete()
        msgs = checks.check_radicale_oauth_app()
        self.assertEqual(len(msgs), 0)
