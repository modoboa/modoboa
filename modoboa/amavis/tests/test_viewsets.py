import os
from unittest import mock

from rq import SimpleWorker

from django.core import mail
from django.test import override_settings
from django.urls import reverse

import django_rq

from modoboa.admin import factories as admin_factories, models as admin_models
from modoboa.amavis import factories, jobs, models
from modoboa.amavis.utils import smart_str
from modoboa.core import models as core_models
from modoboa.lib.tests import ModoAPITestCase


AMAVIS_SETTINGS = {
    "localpart_is_case_sensitive": False,
    "recipient_delimiter": "+",
    "max_attachment_size": 14,
    "released_msgs_cleanup": False,
    "am_pdp_mode": "unix",
    "am_pdp_host": "localhost",
    "am_pdp_port": 9998,
    "user_can_release": False,
    "self_service": False,
    "manual_learning": True,
    "sa_is_local": True,
}


class TestDataMixin:
    """A mixin to provide test data."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create some content."""
        super().setUpTestData()
        cls.msgrcpt = factories.create_spam("user@test.com")


@override_settings(SA_LOOKUP_PATH=(os.path.dirname(__file__),))
class QuarantineViewSetTestCase(TestDataMixin, ModoAPITestCase):

    databases = "__all__"

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        admin_factories.populate_database()

    def tearDown(self):
        """Restore msgrcpt state."""
        self.msgrcpt.rs = " "
        self.msgrcpt.save(update_fields=["rs"])
        self.set_global_parameter("domain_level_learning", False)
        self.set_global_parameter("user_level_learning", False)

    def test_list(self):
        url = reverse("v2:amavis-quarantine-list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.json()
        self.assertEqual(content["count"], 1)

        resp = self.client.get(f"{url}?search=pouet&criteria=both")
        content = resp.json()
        self.assertEqual(content["count"], 0)

        resp = self.client.get(f"{url}?msgtype=V")
        content = resp.json()
        self.assertEqual(content["count"], 0)
        factories.create_virus("user@test.com")
        resp = self.client.get(f"{url}?msgtype=V")
        content = resp.json()
        self.assertEqual(content["count"], 1)

    def test_list_all(self):
        """page_size=-1 ("All" in the frontend) returns every message."""
        factories.create_spam("user@test.com")
        factories.create_spam("user@test.com")
        url = reverse("v2:amavis-quarantine-list")
        resp = self.client.get(f"{url}?page=1&page_size=-1")
        self.assertEqual(resp.status_code, 200)
        content = resp.json()
        self.assertEqual(content["count"], 3)
        self.assertEqual(len(content["results"]), 3)
        self.assertIsNone(content["next_page"])

    def test_list_simpleuser_scope(self):
        """A simple user must only see messages sent to its own addresses."""
        self.set_global_parameter("recipient_delimiter", "+")
        own_ext = factories.create_spam("user+tag@test.com")
        factories.create_spam("superuser@test.com")
        factories.create_spam("user@test.com.evil.example")
        factories.create_spam("username@test.com")
        factories.create_spam("user@testxcom")
        user = core_models.User.objects.get(username="user@test.com")
        self.client.force_authenticate(user)
        url = reverse("v2:amavis-quarantine-list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        content = resp.json()
        self.assertEqual(content["count"], 2)
        self.assertEqual(
            sorted(msg["to_address"] for msg in content["results"]),
            ["user+tag@test.com", "user@test.com"],
        )

        # Message sent to an address with extension is also reachable
        mail_id = smart_str(own_ext.mail.mail_id)
        url = reverse("v2:amavis-quarantine-detail", args=[mail_id])
        resp = self.client.get(f"{url}?rcpt=user%2Btag@test.com")
        self.assertEqual(resp.status_code, 200)

    def test_retrieve(self):
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        rcpt = smart_str(self.msgrcpt.rid.email)
        url = reverse("v2:amavis-quarantine-detail", args=[mail_id])
        resp = self.client.get(f"{url}?rcpt={rcpt}")
        self.assertEqual(resp.status_code, 200)

        user = core_models.User.objects.get(username="user@test.com")
        self.client.force_authenticate(user)
        resp = self.client.get(f"{url}?rcpt={rcpt}")
        self.assertEqual(resp.status_code, 200)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "V")

    def test_retrieve_denied(self):
        """User cannot retrieve a message they don't have access to."""
        other_msgrcpt = factories.create_spam("user@test2.com")
        mail_id = smart_str(other_msgrcpt.mail.mail_id)
        rcpt = smart_str(other_msgrcpt.rid.email)
        user = core_models.User.objects.get(username="user@test.com")
        self.client.force_authenticate(user)
        url = reverse("v2:amavis-quarantine-detail", args=[mail_id])
        resp = self.client.get(f"{url}?rcpt={rcpt}")
        self.assertEqual(resp.status_code, 404)

    def test_headers(self):
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-headers", args=[mail_id])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

    def test_headers_denied(self):
        """User cannot access headers of a message they don't have access to."""
        other_msgrcpt = factories.create_spam("user@test2.com")
        mail_id = smart_str(other_msgrcpt.mail.mail_id)
        user = core_models.User.objects.get(username="user@test.com")
        self.client.force_authenticate(user)
        url = reverse("v2:amavis-quarantine-headers", args=[mail_id])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 404)

    def test_retrieve_domain_admin(self):
        """Domain admin can access messages for their domains only."""
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        rcpt = smart_str(self.msgrcpt.rid.email)
        url = reverse("v2:amavis-quarantine-detail", args=[mail_id])

        # admin@test.com manages test.com, message is for user@test.com -> allowed
        admin = core_models.User.objects.get(username="admin@test.com")
        self.client.force_authenticate(admin)
        resp = self.client.get(f"{url}?rcpt={rcpt}")
        self.assertEqual(resp.status_code, 200)

        # admin@test2.com manages test2.com, message is for user@test.com -> denied
        admin2 = core_models.User.objects.get(username="admin@test2.com")
        self.client.force_authenticate(admin2)
        resp = self.client.get(f"{url}?rcpt={rcpt}")
        self.assertEqual(resp.status_code, 404)

    def test_headers_selfservice(self):
        self.client.logout()
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-headers", args=[mail_id])
        url = f"{url}?secret_id={smart_str(self.msgrcpt.mail.secret_id)}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)

        self.set_global_parameter("self_service", True)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)
        url = f"{url}&rcpt={smart_str(self.msgrcpt.rid.email)}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_delete(self):
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "D")
        log = core_models.Log.objects.get(action="amavis.quarantine.deleted")
        self.assertEqual(log.extra["mailids"], [mail_id])
        # Filed under the recipient domain, whoever acted
        self.assertEqual(
            log.domain, smart_str(self.msgrcpt.rid.email).rpartition("@")[2]
        )

    def test_delete_selfservice(self):
        self.client.logout()
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 403)
        self.set_global_parameter("self_service", True)
        data["secret_id"] = smart_str(self.msgrcpt.mail.secret_id)
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "D")

    def test_selfservice_disabled(self):
        """A valid triplet must be rejected when self-service is off."""
        self.client.logout()
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        rcpt = smart_str(self.msgrcpt.rid.email)
        secret_id = smart_str(self.msgrcpt.mail.secret_id)
        url = reverse("v2:amavis-quarantine-detail", args=[mail_id])
        response = self.client.get(f"{url}?rcpt={rcpt}&secret_id={secret_id}")
        self.assertEqual(response.status_code, 403)

        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": rcpt, "secret_id": secret_id}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 403)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, " ")

    def test_delete_selfservice_other_message_denied(self):
        """Self-service can only target the message it authenticated for."""
        self.client.logout()
        self.set_global_parameter("self_service", True)
        other_msgrcpt = factories.create_spam("user@test.com")
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        rcpt = smart_str(self.msgrcpt.rid.email)
        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        # Authenticate with message 1's secret but target message 2
        data = {
            "mailid": smart_str(other_msgrcpt.mail.mail_id),
            "rcpt": rcpt,
            "secret_id": smart_str(self.msgrcpt.mail.secret_id),
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 404)
        other_msgrcpt.refresh_from_db()
        self.assertEqual(other_msgrcpt.rs, " ")

    def test_delete_selection(self):
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete-selection")
        data = {
            "selection": [
                {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
            ]
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "D")

    def test_delete_denied_cross_domain(self):
        """A domain admin cannot delete a message for a domain they don't manage."""
        admin2 = core_models.User.objects.get(username="admin@test2.com")
        self.client.force_authenticate(admin2)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 404)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, " ")

    def test_delete_denied_simple_user(self):
        """A simple user cannot delete another user's message."""
        user = core_models.User.objects.get(username="user@test2.com")
        self.client.force_authenticate(user)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 404)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, " ")

    def test_delete_selection_denied_cross_domain(self):
        """A domain admin cannot bulk delete messages for other domains."""
        admin2 = core_models.User.objects.get(username="admin@test2.com")
        self.client.force_authenticate(admin2)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete-selection")
        data = {
            "selection": [
                {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
            ]
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 404)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, " ")

    def test_delete_domain_admin(self):
        """A domain admin can delete a message for a domain they manage."""
        admin = core_models.User.objects.get(username="admin@test.com")
        self.client.force_authenticate(admin)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-delete", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "D")

    @mock.patch("socket.socket")
    def test_release_denied_cross_domain(self, mock_socket):
        """A domain admin cannot release a message for a domain they don't manage."""
        mock_socket.return_value.recv.return_value = b"250 1234 Ok\r\n"
        admin2 = core_models.User.objects.get(username="admin@test2.com")
        self.client.force_authenticate(admin2)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-release", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 404)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, " ")

    def test_mark_selection_denied_cross_domain(self):
        """A domain admin cannot mark messages for a domain they don't manage."""
        admin2 = core_models.User.objects.get(username="admin@test2.com")
        self.client.force_authenticate(admin2)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-mark-selection")
        data = {
            "selection": [
                {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
            ],
            "type": "ham",
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 404)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, " ")

    @mock.patch("socket.socket")
    def test_release(self, mock_socket):
        mock_socket.return_value.recv.return_value = b"250 1234 Ok\r\n"
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-release", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 200)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "R")

    @mock.patch("socket.socket")
    def test_release_selfservice(self, mock_socket):
        """Test release view."""
        mock_socket.return_value.recv.return_value = b"250 1234 Ok\r\n"
        self.client.logout()
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-release", args=[mail_id])
        self.set_global_parameter("self_service", True)
        # Missing rcpt -> fails
        data = {"mailid": mail_id, "secret_id": "1234"}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 403)
        # Wrong secret_id -> fails
        data["rcpt"] = smart_str(self.msgrcpt.rid.email)
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 403)
        # Request mode
        data["secret_id"] = smart_str(self.msgrcpt.mail.secret_id)
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "p")
        # Direct release mode
        self.set_global_parameter("user_can_release", True)
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "R")

    def test_release_request(self):
        """Test release request mode."""
        user = core_models.User.objects.get(username="user@test.com")
        self.client.force_authenticate(user)

        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-release", args=[mail_id])
        data = {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 200)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, "p")

        # Send notification to admins
        jobs.amnotify()
        self.assertEqual(len(mail.outbox), 1)

    def _test_mark_selection(self, action, status):
        """Mark message common code."""
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        url = reverse("v2:amavis-quarantine-mark-selection")
        data = {
            "selection": [
                {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
            ],
            "type": action,
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)
        queue = django_rq.get_queue("modoboa")
        worker = SimpleWorker([queue], connection=queue.connection)
        worker.work(burst=True)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, status)

        self.msgrcpt.rs = " "
        self.msgrcpt.save(update_fields=["rs"])
        self.set_global_parameter("sa_is_local", False)
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)
        worker.work(burst=True)
        self.msgrcpt.refresh_from_db()
        self.assertEqual(self.msgrcpt.rs, status)

    def test_mark_as_ham(self):
        """Test mark_as_ham view."""
        self._test_mark_selection("ham", "H")

        # Check domain level learning
        self.set_global_parameter("domain_level_learning", True)
        data = {
            "selection": [
                {
                    "rcpt": smart_str(self.msgrcpt.rid.email),
                    "mailid": smart_str(self.msgrcpt.mail.mail_id),
                },
            ],
            "type": "ham",
            "database": "domain",
        }
        url = reverse("v2:amavis-quarantine-mark-selection")
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)

        # Check user level learning
        self.set_global_parameter("user_level_learning", True)
        data["database"] = "user"
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 204)

    def test_mark_as_spam(self):
        """Test mark_as_spam view."""
        self._test_mark_selection("spam", "S")

    def test_manual_learning_as_user(self):
        """Test learning when connected as a simple user."""
        user = core_models.User.objects.get(username="user@test.com")
        self.client.force_authenticate(user)
        mail_id = smart_str(self.msgrcpt.mail.mail_id)
        data = {
            "selection": [
                {"mailid": mail_id, "rcpt": smart_str(self.msgrcpt.rid.email)}
            ],
            "type": "ham",
        }
        url = reverse("v2:amavis-quarantine-mark-selection")
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.set_global_parameter("user_level_learning", True)
        self._test_mark_selection("ham", "H")

    @mock.patch("modoboa.amavis.viewsets.django_rq.get_queue")
    def test_manual_learning_database_as_domain_admin(self, get_queue):
        """A domain admin must not be able to train the global database."""
        admin = core_models.User.objects.get(username="admin@test.com")
        self.client.force_authenticate(admin)
        url = reverse("v2:amavis-quarantine-mark-selection")
        data = {
            "selection": [
                {
                    "mailid": smart_str(self.msgrcpt.mail.mail_id),
                    "rcpt": smart_str(self.msgrcpt.rid.email),
                }
            ],
            "type": "ham",
        }

        def check(database, status, queued=None):
            get_queue.reset_mock()
            payload = dict(data, database=database) if database else data
            response = self.client.post(url, payload, format="json")
            self.assertEqual(response.status_code, status)
            enqueue = get_queue.return_value.enqueue
            if queued is None:
                enqueue.assert_not_called()
            else:
                self.assertEqual(enqueue.call_args.args[-1], queued)

        self.set_global_parameter("domain_level_learning", True)
        check(None, 204, "domain")
        check("domain", 204, "domain")
        check("global", 400)
        check("user", 400)
        check("whatever", 400)

        self.set_global_parameter("domain_level_learning", False)
        self.set_global_parameter("user_level_learning", True)
        check(None, 204, "user")
        check("user", 204, "user")
        check("global", 400)
        check("domain", 400)


class PolicyViewSetTestCase(ModoAPITestCase):

    databases = "__all__"

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        admin_factories.populate_database()

    def test_get_policy(self):
        domain = admin_models.Domain.objects.get(name="test.com")
        url = reverse("v2:amavis-policy-detail", args=[domain.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

    def test_update_policy(self):
        domain = admin_models.Domain.objects.get(name="test.com")
        data = {"bypass_virus_checks": "Y", "spam_tag2_level": 6}
        url = reverse("v2:amavis-policy-detail", args=[domain.pk])
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        p = models.Policy.objects.get(users__email="@test.com")
        self.assertEqual(p.bypass_virus_checks, data["bypass_virus_checks"])
        self.assertEqual(p.spam_tag2_level, data["spam_tag2_level"])


class ParametersAPITestCase(ModoAPITestCase):

    def test_update(self):
        settings = AMAVIS_SETTINGS.copy()
        url = reverse("v2:parameter-global-detail", args=["amavis"])
        resp = self.client.put(url, settings, format="json")
        self.assertEqual(resp.status_code, 200)
