"""Domain related test cases."""

import os
import shutil
import stat
import tempfile
from unittest import mock

from rest_framework import serializers as drf_serializers
from rq import SimpleWorker
from testfixtures import compare

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse

import django_rq

from modoboa.admin import signals as admin_signals
from modoboa.admin.api.v2 import serializers as admin_v2_serializers
from modoboa.core.models import User
from modoboa.lib import sysutils
from modoboa.lib.tests import ModoAPITestCase, SETTINGS_SAMPLE

from .. import constants
from .. import factories
from .. import jobs
from ..models import Alarm, Alias, Domain


class DomainTestCase(ModoAPITestCase):
    """Test case for Domain."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def test_create_with_template_and_empty_quota(self):
        """Test the creation of a domain with a template and no quota"""
        values = {
            "name": "pouet.com",
            "quota": 0,
            "default_mailbox_quota": 0,
            "domain_admin": {
                "username": "toto",
                "with_mailbox": True,
                "with_aliases": True,
            },
            "type": "domain",
        }
        response = self.client.post(reverse("v2:domain-list"), values, format="json")
        self.assertEqual(response.status_code, 201)
        dom = Domain.objects.get(name="pouet.com")
        da = User.objects.get(username="toto@pouet.com")
        self.assertIn(da, dom.admins)
        al = Alias.objects.get(address="postmaster@pouet.com")
        self.assertTrue(al.aliasrecipient_set.filter(r_mailbox=da.mailbox).exists())
        self.assertTrue(da.can_access(al))

    def test_quota_constraints(self):
        """Check quota constraints."""
        values = {
            "name": "pouet.com",
            "quota": 10,
            "default_mailbox_quota": 100,
            "domain_admin": {
                "username": "toto",
                "with_mailbox": True,
                "with_aliases": True,
            },
            "type": "domain",
        }
        response = self.client.post(reverse("v2:domain-list"), values, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["default_mailbox_quota"][0],
            "Cannot be greater than domain quota",
        )

        dom = Domain.objects.get(name="test.com")
        values["name"] = dom.name
        values["quota"] = 10
        values["default_mailbox_quota"] = 100
        response = self.client.put(
            reverse("v2:domain-detail", args=[dom.pk]), values, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["default_mailbox_quota"][0],
            "Cannot be greater than domain quota",
        )

    def test_create_with_invalid_domain_name(self):
        """Domain names must be valid hostnames (issue #804).

        A name like "foobar" used to be accepted at domain creation while
        account creation rejected "user@foobar" as an invalid email address.
        """
        values = {
            "name": "foobar",
            "quota": 10,
            "default_mailbox_quota": 10,
            "type": "domain",
        }
        response = self.client.post(reverse("v2:domain-list"), values, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.json())

    def test_domain_name_model_validation(self):
        """The Domain model itself must reject non-hostname names."""
        with self.assertRaises(ValidationError) as ctx:
            Domain(name="foobar").full_clean(exclude=["transport"])
        self.assertIn("name", ctx.exception.message_dict)
        # DNS names are case-insensitive: uppercase must be accepted.
        Domain(name="Example.COM").full_clean(exclude=["transport"])

    def test_domain_counters(self):
        """Check counters at domain level."""
        domain = Domain.objects.get(name="test.com")
        self.assertEqual(domain.domainalias_count, 0)
        self.assertEqual(domain.mailbox_count, 2)
        self.assertEqual(domain.mbalias_count, 3)
        self.assertEqual(domain.identities_count, 5)


class DKIMTestCase(ModoAPITestCase):
    """Test case for DKIM."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def setUp(self):
        super().setUp()
        self.workdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.workdir)

    def test_global_settings(self):
        """Check validation rules."""
        url = reverse("v2:parameter-global-detail", args=["admin"])
        settings = SETTINGS_SAMPLE["admin"].copy()
        settings["dkim_keys_storage_dir"] = "/wrong"
        response = self.client.put(url, settings, format="json")
        self.assertEqual(response.status_code, 400)
        compare(response.json(), {"dkim_keys_storage_dir": ["Directory not found."]})
        settings["dkim_keys_storage_dir"] = self.workdir
        response = self.client.put(url, settings, format="json")
        self.assertEqual(response.status_code, 200)

    def test_dkim_key_creation(self):
        """Test DKIM key creation."""
        values = {
            "name": "pouet.com",
            "quota": 1000,
            "default_mailbox_quota": 100,
            "type": "domain",
            "enable_dkim": True,
        }
        url = reverse("v2:domain-list")
        response = self.client.post(url, values, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["enable_dkim"][0],
            "DKIM keys storage directory not configured",
        )

        self.set_global_parameter("dkim_keys_storage_dir", self.workdir)
        values["dkim_key_selector"] = "default"
        response = self.client.post(url, values, format="json")
        self.assertEqual(response.status_code, 201)

        # Try generating a key to a protected directory
        self.set_global_parameter("dkim_keys_storage_dir", "/I_DONT_EXIST")
        call_command("modo", "manage_dkim_keys")
        domain = Domain.objects.get(name=values["name"])

        # Closing the alarm and retry generating dkim keys
        Alarm.objects.get(
            domain=domain, internal_name=constants.DKIM_WRITE_ERROR
        ).close()
        call_command("modo", "manage_dkim_keys")
        self.assertEqual(
            Alarm.objects.get(
                domain=domain, internal_name=constants.DKIM_WRITE_ERROR
            ).status,
            constants.ALARM_OPENED,
        )

        # Generate normally
        self.set_global_parameter("dkim_keys_storage_dir", self.workdir)
        call_command("modo", "manage_dkim_keys")
        self.assertEqual(
            Alarm.objects.get(
                domain=domain, internal_name=constants.DKIM_WRITE_ERROR
            ).status,
            constants.ALARM_CLOSED,
        )
        key_path = os.path.join(self.workdir, "{}.pem".format(values["name"]))
        self.assertTrue(os.path.exists(key_path))
        self.assertEqual(
            stat.S_IMODE(os.stat(key_path).st_mode), stat.S_IRUSR | stat.S_IWUSR
        )

        domain.refresh_from_db()

        # Generate with default process permissions
        os.remove(key_path)
        domain.dkim_private_key_path = ""
        domain.save()

        self.set_global_parameter("dkim_keys_storage_dir", self.workdir)
        call_command("modo", "manage_dkim_keys", "--no-restrict")
        self.assertEqual(
            Alarm.objects.get(
                domain=domain, internal_name=constants.DKIM_WRITE_ERROR
            ).status,
            constants.ALARM_CLOSED,
        )
        key_path = os.path.join(self.workdir, "{}.pem".format(values["name"]))
        self.assertTrue(os.path.exists(key_path))
        self.assertEqual(
            stat.S_IMODE(os.stat(key_path).st_mode), 0o666 & ~sysutils.UMASK
        )

        domain.refresh_from_db()

        # Try generating DKIM key for a targetted domain
        os.remove(key_path)
        domain.dkim_private_key_path = ""
        domain.save()

        call_command("modo", "manage_dkim_keys", f"--domain={domain.name}")
        domain.refresh_from_db()
        self.assertNotEqual(domain.dkim_private_key_path, "")

        # Try disabling DKIM and checking that dkim_private_key_path is emptied
        values = {
            "name": "pouet.com",
            "enable_dkim": False,
            "quota": 1000,
            "default_mailbox_quota": 100,
            "type": "domain",
        }
        response = self.client.put(
            reverse("v2:domain-detail", args=[domain.id]), values, format="json"
        )
        domain.refresh_from_db()
        self.assertEqual(domain.dkim_private_key_path, "")

    def test_dkim_key_path_traversal_refused(self):
        """A crafted domain name must not let the key escape storage_dir."""
        # Use a nested storage dir so a "../" escape still lands inside the
        # tmp tree cleaned up by tearDown (and stays isolated per test run).
        storage_dir = os.path.join(self.workdir, "storage")
        os.mkdir(storage_dir)
        self.set_global_parameter("dkim_keys_storage_dir", storage_dir)
        # Bypass serializer validation to simulate a tampered/legacy record.
        domain = Domain.objects.create(
            name="../evil", enable_dkim=True, dkim_private_key_path=""
        )
        escaped_path = os.path.realpath(os.path.join(storage_dir, "../evil.pem"))

        call_command("modo", "manage_dkim_keys", f"--domain={domain.name}")

        domain.refresh_from_db()
        self.assertEqual(domain.dkim_private_key_path, "")
        self.assertFalse(os.path.exists(escaped_path))
        self.assertTrue(
            Alarm.objects.filter(
                domain=domain, internal_name=constants.DKIM_ERROR
            ).exists()
        )

    def test_dkim_key_length_modification(self):
        """Check that key length change triggers a new key creation."""
        self.set_global_parameter("dkim_keys_storage_dir", self.workdir)
        values = {
            "name": "pouet.com",
            "quota": 1000,
            "default_mailbox_quota": 100,
            "type": "domain",
            "enable_dkim": True,
            "dkim_key_selector": "default",
        }
        url = reverse("v2:domain-list")
        response = self.client.post(url, values, format="json")
        self.assertEqual(response.status_code, 201)
        queue = django_rq.get_queue("dkim")
        worker = SimpleWorker([queue], connection=queue.connection)
        worker.work(burst=True)
        key_path = os.path.join(self.workdir, "{}.pem".format(values["name"]))
        self.assertTrue(os.path.exists(key_path))

        dom = Domain.objects.get(name="pouet.com")
        values["dkim_key_length"] = 4096
        response = self.client.put(
            reverse("v2:domain-detail", args=[dom.id]), values, format="json"
        )
        self.assertEqual(response.status_code, 200)
        dom.refresh_from_db()
        self.assertEqual(dom.dkim_private_key_path, "")
        os.unlink(key_path)
        worker.work(burst=True)
        self.assertTrue(os.path.exists(key_path))

    def _create_domain_with_key(self):
        self.set_global_parameter("dkim_keys_storage_dir", self.workdir)
        domain = Domain.objects.get(name="test.com")
        domain.enable_dkim = True
        domain.save()
        call_command("modo", "manage_dkim_keys", f"--domain={domain.name}")
        domain.refresh_from_db()
        self.assertTrue(os.path.isfile(domain.dkim_private_key_path))
        return domain

    def test_dkim_key_regeneration(self):
        """Check that an existing key is only replaced when forced."""
        domain = self._create_domain_with_key()
        public_key = domain.dkim_public_key

        call_command("modo", "manage_dkim_keys", f"--domain={domain.name}")
        domain.refresh_from_db()
        self.assertEqual(domain.dkim_public_key, public_key)

        call_command("modo", "manage_dkim_keys", f"--domain={domain.name}", "--force")
        domain.refresh_from_db()
        self.assertNotEqual(domain.dkim_public_key, public_key)

    def test_dkim_key_file_missing(self):
        """Check that a key is generated again when its file is missing."""
        domain = self._create_domain_with_key()
        public_key = domain.dkim_public_key
        os.remove(domain.dkim_private_key_path)

        call_command("modo", "manage_dkim_keys")
        domain.refresh_from_db()
        self.assertTrue(os.path.isfile(domain.dkim_private_key_path))
        self.assertNotEqual(domain.dkim_public_key, public_key)

    def test_dkim_key_generation_failure_not_notified(self):
        """Domains for which generation failed must not be notified."""
        self.set_global_parameter(
            "dkim_keys_storage_dir", os.path.join(self.workdir, "missing")
        )
        Domain.objects.filter(name="test.com").update(enable_dkim=True)
        notified = []

        def receiver(sender, domains, **kwargs):
            notified.extend(domains)

        admin_signals.dkim_keys_created.connect(receiver)
        try:
            call_command("modo", "manage_dkim_keys")
        finally:
            admin_signals.dkim_keys_created.disconnect(receiver)
        self.assertEqual(notified, [])

    def test_generate_dkim_key_api(self):
        """Check the API action used to (re)generate a key."""
        domain = self._create_domain_with_key()
        public_key = domain.dkim_public_key
        url = reverse("v2:domain-generate-dkim-key", args=[domain.pk])

        # Domain administrators can't change domains
        self.authenticate_user(User.objects.get(username="admin@test.com"))
        response = self.client.post(url)
        self.assertEqual(response.status_code, 403)

        self.authenticate_user(self.sadmin)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 202)
        queue = django_rq.get_queue("dkim")
        worker = SimpleWorker([queue], connection=queue.connection)
        worker.work(burst=True)
        domain.refresh_from_db()
        self.assertNotEqual(domain.dkim_public_key, public_key)

        domain.enable_dkim = False
        domain.save()
        response = self.client.post(url)
        self.assertEqual(response.status_code, 400)


class DomainSerializerPluginSignalsTestCase(ModoAPITestCase):
    """Cover the four signals plugins use to extend ``DomainSerializer``."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        super().setUpTestData()
        factories.populate_database()

    def setUp(self):
        super().setUp()
        self.create_calls = []
        self.update_calls = []

        sender = admin_v2_serializers.DomainSerializer

        def add_field(sender, **kwargs):
            return {
                "extra_field": drf_serializers.CharField(
                    required=False, allow_blank=True, allow_null=True, write_only=True
                )
            }

        def add_data(sender, domain, **kwargs):
            return {"extra_field": f"data-for-{domain.name}"}

        def on_create(sender, domain, plugin_data, request, **kwargs):
            self.create_calls.append((domain.name, dict(plugin_data)))

        def on_update(sender, domain, plugin_data, request, **kwargs):
            self.update_calls.append((domain.name, dict(plugin_data)))

        admin_signals.extra_domain_serializer_fields.connect(add_field, sender=sender)
        admin_signals.extra_domain_serializer_data.connect(add_data, sender=sender)
        admin_signals.domain_post_create_via_api.connect(on_create, sender=sender)
        admin_signals.domain_post_update_via_api.connect(on_update, sender=sender)

        self.addCleanup(
            admin_signals.extra_domain_serializer_fields.disconnect,
            add_field,
            sender=sender,
        )
        self.addCleanup(
            admin_signals.extra_domain_serializer_data.disconnect,
            add_data,
            sender=sender,
        )
        self.addCleanup(
            admin_signals.domain_post_create_via_api.disconnect,
            on_create,
            sender=sender,
        )
        self.addCleanup(
            admin_signals.domain_post_update_via_api.disconnect,
            on_update,
            sender=sender,
        )

    def test_extra_data_signal_appears_in_retrieve(self):
        """``extra_domain_serializer_data`` injects values into GET responses."""
        domain = Domain.objects.get(name="test.com")
        response = self.client.get(reverse("v2:domain-detail", args=[domain.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["extra_field"], "data-for-test.com")

    def test_extra_data_signal_appears_in_list(self):
        """The data signal also fires for the list endpoint."""
        response = self.client.get(reverse("v2:domain-list"))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        results = body.get("results", body)
        for entry in results:
            self.assertEqual(entry["extra_field"], f"data-for-{entry['name']}")

    def test_create_signal_receives_plugin_data(self):
        """Plugin field is popped before super().create() and forwarded."""
        values = {
            "name": "ext-create.com",
            "quota": 0,
            "default_mailbox_quota": 0,
            "type": "domain",
            "extra_field": "hello",
        }
        response = self.client.post(reverse("v2:domain-list"), values, format="json")
        self.assertEqual(response.status_code, 201)
        # Domain was created; the plugin field never reaches the model.
        domain = Domain.objects.get(name="ext-create.com")
        self.assertFalse(hasattr(domain, "extra_field"))
        # ...but the receiver got it.
        self.assertEqual(
            self.create_calls, [("ext-create.com", {"extra_field": "hello"})]
        )

    def test_create_signal_fires_with_empty_plugin_data_when_field_omitted(self):
        """The receiver still fires when no plugin field is sent."""
        values = {
            "name": "ext-create-empty.com",
            "quota": 0,
            "default_mailbox_quota": 0,
            "type": "domain",
        }
        response = self.client.post(reverse("v2:domain-list"), values, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.create_calls, [("ext-create-empty.com", {})])

    def test_update_signal_receives_plugin_data(self):
        """Plugin field is popped on update and forwarded to the post-update signal."""
        domain = Domain.objects.get(name="test.com")
        values = {
            "name": domain.name,
            "quota": domain.quota,
            "default_mailbox_quota": domain.default_mailbox_quota,
            "enabled": domain.enabled,
            "type": domain.type,
            "extra_field": "updated",
        }
        response = self.client.put(
            reverse("v2:domain-detail", args=[domain.pk]), values, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.update_calls, [("test.com", {"extra_field": "updated"})])


class DNSChecksJobTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def test_concurrent_rename(self):
        """Check the job does not restore a stale domain name."""
        domain = Domain.objects.get(name="test.com")

        def rename(checker, dom):
            Domain.objects.filter(pk=dom.pk).update(name="renamed.example")

        with mock.patch.object(jobs.DNSChecker, "run", rename):
            jobs.launch_domain_dns_checks(domain.pk)
        domain.refresh_from_db()
        self.assertEqual(domain.name, "renamed.example")
        self.assertIsNotNone(domain.last_dns_check_execution)


class DomainRenameTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def test_rename_renames_accounts(self):
        """Check accounts follow their renamed domain."""
        domain = Domain.objects.get(name="test.com")
        domain.name = "renamed.com"
        domain.save()
        user = User.objects.get(username="user@renamed.com")
        self.assertEqual(user.email, "user@renamed.com")
        self.assertFalse(User.objects.filter(username__endswith="@test.com").exists())
        response = self.client.patch(
            reverse("v2:account-detail", args=[user.pk]),
            {"username": user.username, "first_name": "Renamed"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_repair_renames_stale_accounts(self):
        """Check the repair command fixes accounts of an already renamed domain."""
        Domain.objects.filter(name="test.com").update(name="renamed.com")
        call_command("modo", "repair", "--quiet", "--dry-run")
        self.assertTrue(User.objects.filter(username="user@test.com").exists())
        call_command("modo", "repair", "--quiet")
        user = User.objects.get(username="user@renamed.com")
        self.assertEqual(user.email, "user@renamed.com")
        self.assertTrue(User.objects.filter(username="admin@renamed.com").exists())
