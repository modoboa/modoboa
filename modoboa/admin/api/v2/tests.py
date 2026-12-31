"""API v2 tests."""

import datetime
from unittest import mock

from django.contrib.auth.models import Group, Permission
from django.core.files.base import ContentFile
from django.db import connection
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.test.utils import CaptureQueriesContext
from django.utils.encoding import force_str

from oauth2_provider.models import get_access_token_model, get_refresh_token_model

from rest_framework import serializers as drf_serializers
from rest_framework.authtoken.models import Token

from modoboa.admin import factories, models, constants
from modoboa.admin import signals as admin_signals
from modoboa.admin.api.v2 import serializers
from modoboa.core import factories as core_factories, models as core_models
from modoboa.lib.permissions import grant_access_to_object
from modoboa.lib.tests import ModoAPITestCase

AccessToken = get_access_token_model()
RefreshToken = get_refresh_token_model()


class DomainViewSetTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()
        cls.da_token = Token.objects.create(
            user=core_models.User.objects.get(username="admin@test.com")
        )

    def _list_domains(self):
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(reverse("v2:domain-list"))
        self.assertEqual(resp.status_code, 200)
        return resp.json()["results"], len(ctx.captured_queries)

    def test_list_queries_do_not_grow_with_domains(self):
        """Values come from the main query or a prefetch, not per domain."""
        self.set_global_parameter("enable_domain_limits", True, app="limits")
        self.set_global_parameter("valid_mxs", "127.0.0.1", app="admin")
        domain = models.Domain.objects.get(name="test.com")
        mx = factories.MXRecordFactory(
            domain=domain, name="mx.test.com", managed=True, updated=timezone.now()
        )
        models.DNSBLResult.objects.create(
            domain=domain, provider="dnsbl.test", mx=mx, status="127.0.0.2"
        )
        factories.AlarmFactory(domain=domain, mailbox=None, title="Test")
        factories.DomainAliasFactory(name="alias-test.com", target=domain)
        self._list_domains()  # warm parameter caches
        _, queries = self._list_domains()

        factories.MXRecordFactory(
            domain=factories.DomainFactory(name="extra.com"),
            name="mx.extra.com",
            updated=timezone.now(),
        )
        # Older than 24h so dns_global_status runs every check
        models.Domain.objects.update(
            enable_dns_checks=True,
            creation=timezone.now() - datetime.timedelta(days=3),
        )
        results, more_queries = self._list_domains()
        self.assertEqual(more_queries, queries)

        for entry in results:
            domain = models.Domain.objects.get(pk=entry["pk"])
            for field in [
                "mailbox_count",
                "mbalias_count",
                "domainalias_count",
                "opened_alarms_count",
                "dns_global_status",
                "allocated_quota",
                "allocated_quota_in_percent",
            ]:
                self.assertEqual(entry[field], getattr(domain, field), field)
            self.assertEqual(
                {r["name"]: r["current_value"] for r in entry["resources"]},
                {
                    limit.name: limit.current_value
                    for limit in domain.domainobjectlimit_set.all()
                },
            )
        test_com = next(e for e in results if e["name"] == "test.com")
        self.assertEqual(test_com["dns_global_status"], "critical")
        self.assertEqual(test_com["opened_alarms_count"], 1)
        self.assertEqual(test_com["domainalias_count"], 1)
        self.assertGreater(test_com["allocated_quota"], 0)

    def test_retrieve_allocated_quota(self):
        domain = models.Domain.objects.get(name="test.com")
        resp = self.client.get(reverse("v2:domain-detail", args=[domain.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["allocated_quota"], domain.allocated_quota)

    def test_list_allocated_quota_unlimited_domain(self):
        domain = models.Domain.objects.get(name="test.com")
        domain.quota = 0
        domain.save(update_fields=["quota"])
        resp = self.client.get(reverse("v2:domain-detail", args=[domain.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["allocated_quota"], 0)
        self.assertEqual(resp.json()["allocated_quota_in_percent"], 0)

    def test_create(self):
        url = reverse("v2:domain-list")
        data = {
            "name": "domain.tld",
            "domain_admin": {
                "username": "admin",
                "with_mailbox": True,
                "with_aliases": True,
            },
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 201)

        dom = models.Domain.objects.get(pk=resp.json()["pk"])
        self.assertEqual(len(dom.admins), 1)
        admin = dom.admins.first()
        self.assertTrue(hasattr(admin, "mailbox"))
        self.assertTrue(
            models.Alias.objects.filter(address="postmaster@domain.tld").exists()
        )

    def test_create_domain_admin_username_lower_case(self):
        url = reverse("v2:domain-list")
        data = {"name": "domain.tld", "domain_admin": {"username": "Boss"}}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(
            core_models.User.objects.filter(username="boss@domain.tld").exists()
        )

        core_factories.UserFactory(username="Boss@domain2.tld", is_superuser=True)
        data = {"name": "domain2.tld", "domain_admin": {"username": "boss"}}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 409)

    def test_create_rejects_invalid_name(self):
        """Reject domain names with path traversal or other invalid chars."""
        url = reverse("v2:domain-list")
        for name in [
            "../attacker_controlled",
            "./test.com",
            "foo/bar",
            "test..com",
            "/etc/passwd",
        ]:
            data = {
                "name": name,
                "quota": 0,
                "default_mailbox_quota": 0,
                "type": "domain",
            }
            resp = self.client.post(url, data, format="json")
            self.assertEqual(resp.status_code, 400, f"{name} should be rejected")
            self.assertIn("name", resp.json())
            self.assertFalse(models.Domain.objects.filter(name=name).exists())

    def test_update(self):
        domain = models.Domain.objects.get(name="test2.com")
        data = {
            "name": "test2.com",
            "type": "relaydomain",
            "transport": {
                "service": "relay",
                "settings": {"relay_target_port": 25, "relay_target_host": "localhost"},
            },
        }
        url = reverse("v2:domain-detail", args=[domain.pk])
        resp = self.client.put(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        domain.refresh_from_db()
        self.assertEqual(domain.transport.service, data["transport"]["service"])
        self.assertEqual(
            domain.transport._settings["relay_target_host"],
            data["transport"]["settings"]["relay_target_host"],
        )

        data["transport"]["relay_verify_recipients"] = True
        resp = self.client.put(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_missing_quotas_as_reseller(self):
        """Quotas are required to create a domain, not to update one."""
        self.set_global_parameter("enable_admin_limits", True, app="limits")
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        reseller.userobjectlimit_set.update(max_value=1000)
        domain = models.Domain.objects.get(name="test.com")
        grant_access_to_object(reseller, domain, is_owner=True)
        self.authenticate_user(reseller)
        url = reverse("v2:domain-list")
        data = {"name": "new.com"}
        for field in ("quota", "default_mailbox_quota"):
            resp = self.client.post(url, data, format="json")
            self.assertEqual(resp.status_code, 400)
            self.assertIn(field, resp.json())
            data[field] = 10
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 201)

        url = reverse("v2:domain-detail", args=[domain.pk])
        resp = self.client.patch(url, {"enabled": False}, format="json")
        self.assertEqual(resp.status_code, 200)
        resp = self.client.patch(url, {"quota": 0}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("quota", resp.json())

    def test_update_enable_dns_checks(self):
        """The enable_dns_checks flag must be writable through the API."""
        domain = models.Domain.objects.get(name="test.com")
        domain.enable_dns_checks = True
        domain.save()
        url = reverse("v2:domain-detail", args=[domain.pk])
        resp = self.client.patch(url, {"enable_dns_checks": False}, format="json")
        self.assertEqual(resp.status_code, 200)
        domain.refresh_from_db()
        self.assertFalse(domain.enable_dns_checks)

    def test_update_resources(self):
        self.set_global_parameter("enable_domain_limits", True, app="limits")
        domain = models.Domain.objects.get(name="test2.com")
        data = {
            "name": "test2.com",
            "resources": [{"name": "domain_aliases", "max_value": 20}],
        }
        url = reverse("v2:domain-detail", args=[domain.pk])
        resp = self.client.put(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            domain.domainobjectlimit_set.get(name="domain_aliases").max_value, 20
        )

    def test_dkim_private_key_path_is_read_only(self):
        """The DKIM private key path must not be settable through the API.

        A writable value would allow mass-assignment of an arbitrary on-disk
        path (private key location disclosure) and newline injection into the
        rspamd DKIM key map. It is computed server-side by the key generation
        command and must stay read-only.
        """
        domain = models.Domain.objects.get(name="test.com")
        domain.dkim_private_key_path = "/legit/test.com.pem"
        domain.save()
        malicious = "/tmp/evil.pem\nvictim.com /tmp/attacker.pem"
        url = reverse("v2:domain-detail", args=[domain.pk])
        resp = self.client.patch(
            url, {"dkim_private_key_path": malicious}, format="json"
        )
        self.assertEqual(resp.status_code, 200)
        domain.refresh_from_db()
        self.assertEqual(domain.dkim_private_key_path, "/legit/test.com.pem")
        self.assertNotEqual(resp.json().get("dkim_private_key_path"), malicious)

    def test_dkim_selector_rejects_invalid_value(self):
        """The DKIM selector must reject values that could inject map lines.

        It is written verbatim into the rspamd DKIM selector map; a newline
        would let a domain admin inject an entry for another domain.
        """
        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-detail", args=[domain.pk])
        resp = self.client.patch(
            url,
            {"dkim_key_selector": "a\nvictim.com evilsel"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("dkim_key_selector", resp.json())
        domain.refresh_from_db()
        self.assertNotIn("\n", domain.dkim_key_selector)

        # A valid selector is still accepted.
        resp = self.client.patch(url, {"dkim_key_selector": "modoboa2"}, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_delete(self):
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.da_token.key)

        domain = models.Domain.objects.get(name="test2.com")
        url = reverse("v2:domain-delete", args=[domain.pk])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 403)

        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-delete", args=[domain.pk])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 403)

        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.token.key)
        url = reverse("v2:domain-delete", args=[domain.pk])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 204)

    def test_delete_auto_account_removal(self):
        self.set_global_parameter("auto_account_removal", True)
        dom = models.Domain.objects.get(name="test2.com")
        url = reverse("v2:domain-delete", args=[dom.pk])
        response = self.client.post(url, {}, format="json")
        self.assertEqual(response.status_code, 204)
        with self.assertRaises(models.Domain.DoesNotExist):
            dom.refresh_from_db()
        self.assertFalse(
            core_models.User.objects.filter(username="admin@test2.com").exists()
        )

    def test_bulk_delete(self):
        url = reverse("v2:domain-bulk-delete")

        # Invalid input
        resp = self.client.post(url, {}, format="json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(url, {"ids": []}, format="json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(url, {"ids": ["toto"]}, format="json")
        self.assertEqual(resp.status_code, 400)

        # Unknown domain
        resp = self.client.post(url, {"ids": [9999]}, format="json")
        self.assertEqual(resp.status_code, 404)

        # Valid request
        domains = models.Domain.objects.filter(name__in=["test.com", "test2.com"])
        ids = list(domains.values_list("pk", flat=True))
        resp = self.client.post(url, {"ids": ids}, format="json")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(models.Domain.objects.filter(pk__in=ids).exists())
        # Related mailboxes must have been removed too
        self.assertFalse(models.Mailbox.objects.filter(domain__pk__in=ids).exists())

    def test_bulk_delete_auto_account_removal(self):
        self.set_global_parameter("auto_account_removal", True)
        domain = models.Domain.objects.get(name="test2.com")
        url = reverse("v2:domain-bulk-delete")
        resp = self.client.post(url, {"ids": [domain.pk]}, format="json")
        self.assertEqual(resp.status_code, 204)
        with self.assertRaises(models.Domain.DoesNotExist):
            domain.refresh_from_db()
        self.assertFalse(
            core_models.User.objects.filter(username="admin@test2.com").exists()
        )

    def test_bulk_delete_denied_for_domain_admin(self):
        """A domain administrator has no delete_domain permission."""
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.da_token.key)
        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-bulk-delete")
        resp = self.client.post(url, {"ids": [domain.pk]}, format="json")
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(models.Domain.objects.filter(pk=domain.pk).exists())

    def test_bulk_delete_permissions(self):
        """A reseller can only delete the domains it owns."""
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        owned = models.Domain.objects.get(name="test.com")
        forbidden = models.Domain.objects.get(name="test2.com")
        grant_access_to_object(reseller, owned, is_owner=True)
        self.authenticate_user(reseller)
        url = reverse("v2:domain-bulk-delete")

        resp = self.client.post(url, {"ids": [owned.pk, forbidden.pk]}, format="json")
        self.assertEqual(resp.status_code, 404)
        # No domain must have been deleted
        self.assertEqual(
            models.Domain.objects.filter(pk__in=[owned.pk, forbidden.pk]).count(), 2
        )

        resp = self.client.post(url, {"ids": [owned.pk]}, format="json")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(models.Domain.objects.filter(pk=owned.pk).exists())

    def test_bulk_delete_own_domain(self):
        """A user must not delete the domain its own mailbox belongs to."""
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        admin = core_models.User.objects.get(username="admin@test.com")
        admin.role = "Resellers"
        own_domain = admin.mailbox.domain
        other = models.Domain.objects.get(name="test2.com")
        grant_access_to_object(admin, other, is_owner=True)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.da_token.key)
        url = reverse("v2:domain-bulk-delete")

        resp = self.client.post(url, {"ids": [own_domain.pk, other.pk]}, format="json")
        self.assertEqual(resp.status_code, 400)
        # No domain must have been deleted
        self.assertEqual(
            models.Domain.objects.filter(pk__in=[own_domain.pk, other.pk]).count(), 2
        )

    @mock.patch("modoboa.admin.models.Mailbox.mail_home")
    def test_delete_keep_folder(self, mail_home_mock):
        """keep_folder must preserve mailbox directories, removed otherwise."""
        # mail_home shells out to doveadm, not available everywhere
        mail_home_mock.__get__ = mock.Mock(return_value="/tmp/mailbox")
        self.set_global_parameter("handle_mailboxes", True)
        for name, keep_folder in (("test.com", True), ("test2.com", False)):
            domain = models.Domain.objects.get(name=name)
            models.MailboxOperation.objects.all().delete()
            url = reverse("v2:domain-delete", args=[domain.pk])
            resp = self.client.post(url, {"keep_folder": keep_folder}, format="json")
            self.assertEqual(resp.status_code, 204)
            self.assertEqual(
                models.MailboxOperation.objects.filter(type="delete").exists(),
                not keep_folder,
            )

    @mock.patch("modoboa.admin.models.Mailbox.mail_home")
    def test_bulk_delete_keep_folder(self, mail_home_mock):
        """keep_folder must preserve mailbox directories on bulk delete."""
        mail_home_mock.__get__ = mock.Mock(return_value="/tmp/mailbox")
        self.set_global_parameter("handle_mailboxes", True)
        self.set_global_parameter("auto_account_removal", True)
        domain = models.Domain.objects.get(name="test2.com")
        models.MailboxOperation.objects.all().delete()
        url = reverse("v2:domain-bulk-delete")
        resp = self.client.post(
            url, {"ids": [domain.pk], "keep_folder": True}, format="json"
        )
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(models.Domain.objects.filter(pk=domain.pk).exists())
        self.assertFalse(models.MailboxOperation.objects.filter(type="delete").exists())

    def test_administrators(self):
        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-administrators", args=[domain.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 1)

    def test_actions_require_matching_permission(self):
        """Custom POST actions must not fall back to the add_domain permission."""
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        Group.objects.get(name="Resellers").permissions.remove(
            *Permission.objects.filter(
                content_type__app_label="admin",
                codename__in=["change_domain", "delete_domain"],
            )
        )
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        domain = models.Domain.objects.get(name="test.com")
        grant_access_to_object(reseller, domain, is_owner=True)
        self.authenticate_user(reseller)
        account = core_models.User.objects.get(username="user@test.com")
        for name in ["delete", "add-administrator", "remove-administrator"]:
            url = reverse(f"v2:domain-{name}", args=[domain.pk])
            resp = self.client.post(url, {"account": account.pk}, format="json")
            self.assertEqual(resp.status_code, 403, name)
        self.assertTrue(models.Domain.objects.filter(pk=domain.pk).exists())

    def test_administrator(self):
        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-add-administrator", args=[domain.pk])
        account = core_models.User.objects.get(username="user@test.com")
        data = {"account": account.pk}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_remove_adminstrator(self):
        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-remove-administrator", args=[domain.pk])
        account = core_models.User.objects.get(username="user@test.com")
        data = {"account": account.pk}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_add_administrator_rejects_unowned_account(self):
        """A reseller must not grant admin rights to an account it can't access.

        The account field used to accept any user pk, letting a reseller add
        an arbitrary account as administrator of its own domain.
        """
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        grant_access_to_object(
            reseller, models.Domain.objects.get(name="test.com"), is_owner=True
        )
        token = Token.objects.create(user=reseller)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)

        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain-add-administrator", args=[domain.pk])

        # An account the reseller does not own must be refused.
        victim = core_models.User.objects.get(username="user@test2.com")
        resp = self.client.post(url, {"account": victim.pk}, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(domain.admins.filter(pk=victim.pk).exists())

        # An account the reseller owns is accepted.
        owned = core_factories.UserFactory(
            username="owned@test.com", groups=("DomainAdmins",)
        )
        grant_access_to_object(reseller, owned, is_owner=True)
        resp = self.client.post(url, {"account": owned.pk}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(domain.admins.filter(pk=owned.pk).exists())

    def test_domains_import(self):
        f = ContentFile(
            b"""domain; domain1.com; 1000; 100; True
domain; domain2.com; 1000; 200; False
domainalias; domalias1.com; domain1.com; True
""",
            name="domains.csv",
        )
        self.client.post(reverse("v2:domain-import-from-csv"), {"sourcefile": f})
        admin = core_models.User.objects.get(username="admin")
        dom = models.Domain.objects.get(name="domain1.com")
        self.assertEqual(dom.quota, 1000)
        self.assertEqual(dom.default_mailbox_quota, 100)
        self.assertTrue(dom.enabled)
        self.assertTrue(admin.is_owner(dom))
        domalias = models.DomainAlias.objects.get(name="domalias1.com")
        self.assertEqual(domalias.target, dom)
        self.assertTrue(dom.enabled)
        self.assertTrue(admin.is_owner(domalias))
        dom = models.Domain.objects.get(name="domain2.com")
        self.assertEqual(dom.default_mailbox_quota, 200)
        self.assertFalse(dom.enabled)
        self.assertTrue(admin.is_owner(dom))

    def test_domain_alias_rejects_domain_name(self):
        """A domain alias can't take the name of an existing domain."""
        target = models.Domain.objects.get(name="test.com")
        url = reverse("v2:domain_alias-list")
        resp = self.client.post(
            url, {"name": "test2.com", "target": target.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(
            url, {"name": "parked.example", "target": target.pk}, format="json"
        )
        self.assertEqual(resp.status_code, 201)
        url = reverse("v2:domain_alias-detail", args=[resp.json()["pk"]])
        resp = self.client.patch(url, {"name": "test2.com"}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_domains_import_rejects_invalid_name(self):
        """CSV import must enforce hostname validation like the API path."""
        f = ContentFile(
            b"domain; ../etc/passwd; 1000; 100; True\n",
            name="domains.csv",
        )
        resp = self.client.post(reverse("v2:domain-import-from-csv"), {"sourcefile": f})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["status"])
        self.assertFalse(models.Domain.objects.filter(name="../etc/passwd").exists())

    def test_export_domains(self):
        """Check domain export."""
        dom = models.Domain.objects.get(name="test.com")
        factories.DomainAliasFactory(name="alias.test", target=dom)
        response = self.client.get(reverse("v2:domain-export"))
        expected_response = [
            "domain,test.com,50,10,True",
            "domainalias,alias.test,test.com,True",
            "domain,test2.com,0,0,True",
        ]
        self.assertCountEqual(
            expected_response, force_str(response.content.strip()).split("\r\n")
        )


class AccountViewSetTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def _set_quota_usage(self, username, megabytes):
        """Set the used bytes of an account's mailbox quota."""
        mb = models.Mailbox.objects.get(user__username=username)
        models.Quota.objects.filter(username=mb.full_address).update(
            bytes=megabytes * 1048576
        )

    def test_list_quota_usage_value(self):
        """quota_usage is computed from the Quota table (mailbox quota is MB)."""
        self._set_quota_usage("user@test.com", 5)  # mailbox quota is 10MB -> 50%
        url = reverse("v2:account-list")
        # Quota values come from the queryset annotation, not one query per row
        with mock.patch.object(
            models.Quota.objects, "get", side_effect=AssertionError("N+1 query")
        ):
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        entry = next(
            a for a in resp.json()["results"] if a["username"] == "user@test.com"
        )
        self.assertEqual(entry["mailbox"]["quota_usage"], 50)
        self.assertEqual(entry["mailbox"]["quota_used"], 5 * 1048576)

    def test_retrieve_quota_used(self):
        self._set_quota_usage("user@test.com", 5)
        account = core_models.User.objects.get(username="user@test.com")
        resp = self.client.get(reverse("v2:account-detail", args=[account.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["mailbox"]["quota_used"], 5 * 1048576)

    def test_mail_logins(self):
        for username, service, remote_ip, last_access in (
            ("user@test.com", "imap", "10.0.0.1", 1700000000),
            ("user@test.com", "pop3", "", 1700000100),
            ("admin@test.com", "imap", "10.0.0.2", 1600000000),
        ):
            core_models.MailLogin.objects.create(
                username=username,
                service=service,
                remote_ip=remote_ip,
                last_access=last_access,
            )
        resp = self.client.get(
            reverse("v2:account-list"), {"ordering": "-last_mail_login"}
        )
        self.assertEqual(resp.status_code, 200)
        results = resp.json()["results"]
        self.assertEqual(
            [(a["username"], a["last_mail_login"]) for a in results[:2]],
            [
                ("user@test.com", "2023-11-14T22:15:00Z"),
                ("admin@test.com", "2020-09-13T12:26:40Z"),
            ],
        )
        self.assertNotIn("mail_logins", results[0])
        # Never logged in: last in both directions, whatever the database
        resp = self.client.get(
            reverse("v2:account-list"), {"ordering": "last_mail_login"}
        )
        self.assertEqual(
            [a["username"] for a in resp.json()["results"][:2]],
            ["admin@test.com", "user@test.com"],
        )

        account = core_models.User.objects.get(username="user@test.com")
        resp = self.client.get(reverse("v2:account-detail", args=[account.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json()["mail_logins"],
            [
                {
                    "service": "pop3",
                    "remote_ip": "",
                    "last_access": "2023-11-14T22:15:00Z",
                },
                {
                    "service": "imap",
                    "remote_ip": "10.0.0.1",
                    "last_access": "2023-11-14T22:13:20Z",
                },
            ],
        )

    def test_retrieve_own_resources_as_domain_admin(self):
        """The dashboard relies on admins reading their own limits."""
        admin = core_models.User.objects.get(username="admin@test.com")
        self.authenticate_user(admin)
        resp = self.client.get(reverse("v2:account-detail", args=[admin.pk]))
        self.assertEqual(resp.status_code, 200)
        names = {r["name"] for r in resp.json()["resources"]}
        self.assertIn("mailboxes", names)

    def test_list_filter_by_domain(self):
        domain = models.Domain.objects.get(name="test.com")
        url = reverse("v2:account-list")
        resp = self.client.get(url, {"domain": domain.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            {a["username"] for a in resp.json()["results"]},
            {"admin@test.com", "user@test.com"},
        )

    def test_list_filter_by_non_owned_domain(self):
        domain = models.Domain.objects.get(name="test2.com")
        self.authenticate_user(core_models.User.objects.get(username="admin@test.com"))
        resp = self.client.get(reverse("v2:account-list"), {"domain": domain.pk})
        self.assertEqual(resp.status_code, 400)

    def test_list_quota_usage_large_quota(self):
        """Quotas above 2047MB must not overflow (quota * 1048576 > 2^31)."""
        mb = models.Mailbox.objects.get(user__username="user@test.com")
        mb.quota = 5000
        mb.save(update_fields=["quota"])
        self._set_quota_usage("user@test.com", 2500)  # 50%
        url = reverse("v2:account-list")
        resp = self.client.get(url, {"ordering": "quota_usage"})
        self.assertEqual(resp.status_code, 200)
        entry = next(
            a for a in resp.json()["results"] if a["username"] == "user@test.com"
        )
        self.assertEqual(entry["mailbox"]["quota_usage"], 50)

    def test_list_ordering_by_quota_usage(self):
        """Results can be ordered by the computed quota_usage field."""
        self._set_quota_usage("user@test.com", 5)  # 50%
        self._set_quota_usage("admin@test.com", 1)  # 10%
        self._set_quota_usage("user@test2.com", 8)  # 80%
        url = reverse("v2:account-list")

        resp = self.client.get(url, {"ordering": "quota_usage"})
        self.assertEqual(resp.status_code, 200)
        usages = [
            a["mailbox"]["quota_usage"]
            for a in resp.json()["results"]
            if a["mailbox"] is not None
        ]
        self.assertEqual(usages, sorted(usages))

        resp = self.client.get(url, {"ordering": "-quota_usage"})
        self.assertEqual(resp.status_code, 200)
        usages = [
            a["mailbox"]["quota_usage"]
            for a in resp.json()["results"]
            if a["mailbox"] is not None
        ]
        self.assertEqual(usages, sorted(usages, reverse=True))
        self.assertEqual(usages[0], 80)

    def test_create(self):
        url = reverse("v2:account-list")
        username = "toto@test.com"
        data = {
            "username": username,
            "role": "SimpleUsers",
            "mailbox": {"use_domain_quota": True},
            "password": "Toto12345",
            "language": "fr",
            "aliases": ["alias3@test.com"],
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(models.Alias.objects.filter(address="alias3@test.com").exists())
        # Check if self alias has been created
        self.assertTrue(
            models.AliasRecipient.objects.select_related("alias")
            .filter(
                alias__address=username,
                address=username,
                alias__internal=True,
            )
            .exists()
        )

    def test_create_with_existing_alias(self):
        alias = models.Alias.objects.get(address="alias@test.com")
        alias.set_recipients(["user@external.com"])
        values = {
            "username": "tester@test.com",
            "role": "SimpleUsers",
            "mailbox": {"use_domain_quota": True},
            "is_active": True,
            "password": "Toto1234",
            "aliases": ["alias@test.com"],
        }
        response = self.client.post(reverse("v2:account-list"), values, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(alias.aliasrecipient_set.count() == 2)

    def test_create_admin(self):
        url = reverse("v2:account-list")
        data = {
            "username": "superadmin",
            "role": "SuperAdmins",
            "password": "Toto12345",
            "language": "fr",
            "aliases": ["alias3@test.com"],
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_create_domainadmin_account_non_owned_domain(self):
        """A reseller must not assign domains it cannot access.

        Regression test for cross-tenant privilege escalation: the ``domains``
        field used to be validated for existence only. The field is only
        exposed when admin limits are disabled.
        """
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        # The reseller owns test.com but not test2.com.
        grant_access_to_object(
            reseller, models.Domain.objects.get(name="test.com"), is_owner=True
        )
        token = Token.objects.create(user=reseller)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)
        url = reverse("v2:account-list")
        data = {
            "username": "pwn",
            "role": "DomainAdmins",
            "password": "Toto12345",
            "domains": ["test2.com"],
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("domains", resp.json())
        self.assertFalse(core_models.User.objects.filter(username="pwn").exists())

        # An owned domain is still accepted.
        data["domains"] = ["test.com"]
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 201)

    def test_create_with_bad_password(self):
        url = reverse("v2:account-list")
        data = {
            "username": "superadmin",
            "role": "SuperAdmins",
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("password", resp.json())

        data["password"] = "Toto"
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("password", resp.json())

    def test_create_too_long_username(self):
        """Test that it is not possible to create too long usernames (RFC5321)."""
        url = reverse("v2:account-list")
        toolong_username = "a" * 66
        data = {
            "username": f"{toolong_username}@test.com",
            "role": "SimpleUsers",
            "mailbox": {"use_domain_quota": True},
            "password": "Toto12345",
            "language": "fr",
            "aliases": ["totoalias@test.com"],
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn(
            "The left part of an email address can't be more than 64 characters",
            str(resp.json()),
        )

    def test_validate(self):
        """Test validate and throttling."""
        data = {"username": "toto@test.com"}
        url = reverse("v2:account-validate")
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 204)

    def test_random_password(self):
        url = reverse("v2:account-random-password")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("password", resp.json())

    def test_delete(self):
        username = "user@test.com"
        account = core_models.User.objects.get(username=username)
        url = reverse("v2:account-delete", args=[account.pk])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 204)
        with self.assertRaises(core_models.User.DoesNotExist):
            account.refresh_from_db()
        # Check if self alias has been deleted
        self.assertFalse(
            models.AliasRecipient.objects.select_related("alias")
            .filter(
                alias__address=username,
                address=username,
                alias__internal=True,
            )
            .exists()
        )

    @mock.patch("modoboa.admin.models.Mailbox.mail_home")
    def test_delete_keepdir(self, mail_home_mock):
        """keepdir=true must preserve the mailbox directory.

        Regression test: keepdir was validated but never forwarded to the
        mailbox pre_delete handler (which read it from the empty request.POST
        of a JSON body), so directories were always removed.
        """
        # mail_home shells out to doveadm, not available everywhere
        mail_home_mock.__get__ = mock.Mock(return_value="/tmp/user@test.com")
        self.set_global_parameter("handle_mailboxes", True)
        account = core_models.User.objects.get(username="user@test.com")
        self.assertTrue(hasattr(account, "mailbox"))
        models.MailboxOperation.objects.all().delete()
        url = reverse("v2:account-delete", args=[account.pk])
        resp = self.client.post(url, {"keepdir": True}, format="json")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(models.MailboxOperation.objects.filter(type="delete").exists())

    @mock.patch("modoboa.admin.models.Mailbox.mail_home")
    def test_delete_removes_dir_by_default(self, mail_home_mock):
        """Without keepdir the mailbox directory is scheduled for deletion."""
        # mail_home shells out to doveadm, not available everywhere
        mail_home_mock.__get__ = mock.Mock(return_value="/tmp/user@test.com")
        self.set_global_parameter("handle_mailboxes", True)
        account = core_models.User.objects.get(username="user@test.com")
        models.MailboxOperation.objects.all().delete()
        url = reverse("v2:account-delete", args=[account.pk])
        resp = self.client.post(url, {}, format="json")
        self.assertEqual(resp.status_code, 204)
        self.assertTrue(models.MailboxOperation.objects.filter(type="delete").exists())

    @mock.patch("modoboa.admin.models.Mailbox.mail_home")
    def test_bulk_delete_keepdir(self, mail_home_mock):
        """keepdir=true must preserve mailbox directories on bulk delete."""
        mail_home_mock.__get__ = mock.Mock(return_value="/tmp/mailbox")
        self.set_global_parameter("handle_mailboxes", True)
        account = core_models.User.objects.get(username="user@test.com")
        models.MailboxOperation.objects.all().delete()
        url = reverse("v2:account-bulk-delete")
        resp = self.client.post(
            url, {"ids": [account.pk], "keepdir": True}, format="json"
        )
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(core_models.User.objects.filter(pk=account.pk).exists())
        self.assertFalse(models.MailboxOperation.objects.filter(type="delete").exists())

    def test_delete_default_superadmin(self):
        """Delete default superadmin."""
        sadmin2 = core_factories.UserFactory(username="admin2")
        sadmin2.role = "SuperAdmins"
        sadmin = core_models.User.objects.get(username="admin")
        self.authenticate_user(sadmin2)
        response = self.client.post(reverse("v2:account-delete", args=[sadmin.pk]), {})
        self.assertEqual(response.status_code, 204)
        values = {
            "username": "user@test.com",
            "role": "DomainAdmins",
            "is_active": True,
            "language": "en",
            "mailbox": {"use_domain_quota": True},
        }
        account = core_models.User.objects.get(username="user@test.com")
        response = self.client.put(
            reverse("v2:account-detail", args=[account.pk]), values, format="json"
        )
        self.assertEqual(response.status_code, 200)

    def test_bulk_delete(self):
        url = reverse("v2:account-bulk-delete")

        # Invalid input
        resp = self.client.post(url, {}, format="json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(url, {"ids": []}, format="json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(url, {"ids": ["toto"]}, format="json")
        self.assertEqual(resp.status_code, 400)

        # Valid request
        accounts = core_models.User.objects.filter(
            username__in=["user@test.com", "admin@test.com"]
        )
        ids = list(accounts.values_list("pk", flat=True))
        resp = self.client.post(url, {"ids": ids}, format="json")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(core_models.User.objects.filter(pk__in=ids).exists())
        # Check if self aliases have been deleted
        self.assertFalse(
            models.AliasRecipient.objects.select_related("alias")
            .filter(
                alias__address="user@test.com",
                address="user@test.com",
                alias__internal=True,
            )
            .exists()
        )

    def test_bulk_delete_own_account(self):
        sadmin = core_models.User.objects.get(username="admin")
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-bulk-delete")
        resp = self.client.post(url, {"ids": [sadmin.pk, account.pk]}, format="json")
        self.assertEqual(resp.status_code, 400)
        # No account must have been deleted
        self.assertTrue(core_models.User.objects.filter(pk=account.pk).exists())

    def test_delete_requires_delete_user_permission(self):
        """Delete actions must not fall back to the add_user permission."""
        Group.objects.get(name="DomainAdmins").permissions.remove(
            Permission.objects.get(
                content_type__app_label="core", codename="delete_user"
            )
        )
        self.authenticate_user(core_models.User.objects.get(username="admin@test.com"))
        account = core_models.User.objects.get(username="user@test.com")
        resp = self.client.post(reverse("v2:account-delete", args=[account.pk]))
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(
            reverse("v2:account-bulk-delete"), {"ids": [account.pk]}, format="json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(core_models.User.objects.filter(pk=account.pk).exists())

    def test_bulk_delete_permissions(self):
        admin = core_models.User.objects.get(username="admin@test.com")
        self.authenticate_user(admin)
        url = reverse("v2:account-bulk-delete")

        # Try to delete an account not owned by the connected domain admin
        forbidden_account = core_models.User.objects.get(username="user@test2.com")
        owned_account = core_models.User.objects.get(username="user@test.com")
        resp = self.client.post(
            url,
            {"ids": [owned_account.pk, forbidden_account.pk]},
            format="json",
        )
        self.assertEqual(resp.status_code, 404)
        # No account must have been deleted
        self.assertTrue(
            core_models.User.objects.filter(
                pk__in=[owned_account.pk, forbidden_account.pk]
            ).count()
            == 2
        )

        # Now delete an owned account
        resp = self.client.post(url, {"ids": [owned_account.pk]}, format="json")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(core_models.User.objects.filter(pk=owned_account.pk).exists())

    def test_update(self):
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 10},
            "aliases": ["aliasupdate1@test.com"],
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_update_quota(self):
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "mailbox": {"quota": 1},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(account.mailbox.quota, data["mailbox"]["quota"])

    def test_update_unchanged_quota_when_domain_full(self):
        """A domain admin must be able to edit an account (e.g. change the
        password) even when the domain quota is fully allocated, as long as the
        mailbox quota itself is not increased.
        """
        account = core_models.User.objects.get(username="user@test.com")
        # Over-allocate the domain (cap is 50): user=50 + admin=10 -> 60.
        account.mailbox.quota = 50
        account.mailbox.save()
        self.authenticate_user(core_models.User.objects.get(username="admin@test.com"))
        url = reverse("v2:account-detail", args=[account.pk])
        # The frontend resends every field, including the unchanged quota.
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 50},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        account.mailbox.refresh_from_db()
        self.assertEqual(account.mailbox.quota, 50)

    def test_update_quota_increase_rejected_when_domain_full(self):
        """Increasing a mailbox quota beyond the domain cap must still fail."""
        account = core_models.User.objects.get(username="user@test.com")
        account.mailbox.quota = 50
        account.mailbox.save()
        self.authenticate_user(core_models.User.objects.get(username="admin@test.com"))
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 100},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        account.mailbox.refresh_from_db()
        self.assertEqual(account.mailbox.quota, 50)

    def test_user_updates_password(self):
        account = core_models.User.objects.get(username="user@test.com")
        self.authenticate_user(account)
        response = self.client.post(
            reverse("v2:account-set-me-password"),
            {"password": "toto", "new_password": "Toto1234"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def _create_oauth_session(self, user, application, name):
        """Simulate a browser session: an access token and its refresh token."""
        access_token = AccessToken.objects.create(
            user=user,
            application=application,
            scope="read write",
            expires=timezone.now() + datetime.timedelta(hours=1),
            token=f"access-{name}",
        )
        RefreshToken.objects.create(
            user=user,
            application=application,
            access_token=access_token,
            token=f"refresh-{name}",
        )
        return access_token

    def test_user_updates_password_revokes_other_sessions(self):
        account = core_models.User.objects.get(username="user@test.com")
        current = self.authenticate_user_with_oauth(account)
        RefreshToken.objects.create(
            user=account,
            application=current.application,
            access_token=current,
            token="refresh-current",
        )
        other = self._create_oauth_session(account, current.application, "other")
        response = self.client.post(
            reverse("v2:account-set-me-password"),
            {"password": "toto", "new_password": "Toto1234"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        # The session which changed the password is kept...
        self.assertTrue(AccessToken.objects.filter(pk=current.pk).exists())
        self.assertIsNone(RefreshToken.objects.get(token="refresh-current").revoked)
        # ...the other one is revoked
        self.assertFalse(AccessToken.objects.filter(pk=other.pk).exists())
        self.assertIsNotNone(RefreshToken.objects.get(token="refresh-other").revoked)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {other.token}")
        response = self.client.get(reverse("v2:account-me"))
        self.assertEqual(response.status_code, 401)

    def test_admin_updates_password_revokes_sessions(self):
        account = core_models.User.objects.get(username="user@test.com")
        application = self.authenticate_user_with_oauth(account).application
        self._create_oauth_session(account, application, "browser")
        self.authenticate_user(self.sadmin)
        response = self.client.patch(
            reverse("v2:account-detail", args=[account.pk]),
            {"password": "Toto12345"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AccessToken.objects.filter(user=account).exists())
        self.assertFalse(
            RefreshToken.objects.filter(user=account, revoked__isnull=True).exists()
        )

    def test_disable_account_revokes_sessions(self):
        account = core_models.User.objects.get(username="user@test.com")
        session = self.authenticate_user_with_oauth(account)
        self._create_oauth_session(account, session.application, "browser")
        self.authenticate_user(self.sadmin)
        response = self.client.patch(
            reverse("v2:account-detail", args=[account.pk]),
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AccessToken.objects.filter(user=account).exists())
        self.assertFalse(
            RefreshToken.objects.filter(user=account, revoked__isnull=True).exists()
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {session.token}")
        response = self.client.get(reverse("v2:account-me"))
        self.assertEqual(response.status_code, 401)

    def test_rename(self):
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        new_username = "user_updated@test.com"
        data = {
            "username": new_username,
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 10},
            "aliases": ["aliasupdate1@test.com"],
        }
        response = self.client.put(url, data, format="json")
        self.assertEqual(response.status_code, 200)
        # Check if self alias has been updated
        self.assertTrue(
            models.AliasRecipient.objects.select_related("alias")
            .filter(
                alias__address=new_username,
                address=new_username,
                alias__internal=True,
            )
            .exists()
        )

    def _create_domain_admin_without_mailbox(self):
        domain = models.Domain.objects.get(name="test.com")
        account = core_factories.UserFactory(
            username="nombox", groups=("DomainAdmins",), password="{PLAIN}toto"
        )
        domain.add_admin(account)
        return account, domain

    def test_rename_to_email_creates_mailbox_with_domain_quota(self):
        account, domain = self._create_domain_admin_without_mailbox()
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "nombox@test.com",
            "role": "DomainAdmins",
            "mailbox": {"message_limit": None},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        account.refresh_from_db()
        self.assertTrue(account.mailbox.use_domain_quota)
        self.assertEqual(account.mailbox.quota, domain.default_mailbox_quota)

    def test_rename_to_email_respects_mailbox_limit(self):
        account, domain = self._create_domain_admin_without_mailbox()
        self.set_global_parameter("enable_domain_limits", True, app="limits")
        limit = domain.domainobjectlimit_set.get(name="mailboxes")
        limit.max_value = domain.mailbox_set.count()
        limit.save()
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "nombox@test.com",
            "role": "DomainAdmins",
            "mailbox": {"message_limit": None},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(models.Mailbox.objects.filter(user=account).exists())

    def test_update_aliases_without_mailbox(self):
        account, domain = self._create_domain_admin_without_mailbox()
        url = reverse("v2:account-detail", args=[account.pk])
        data = {"username": "nombox2", "role": "DomainAdmins", "aliases": []}
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

    def test_rename_mailbox_owner_to_non_email(self):
        account = core_models.User.objects.get(username="admin@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {"username": "plainadmin", "role": "DomainAdmins"}
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("username", resp.json())

    def test_rename_with_path_separator(self):
        account, domain = self._create_domain_admin_without_mailbox()
        url = reverse("v2:account-detail", args=[account.pk])
        for username in ("x/../user@test.com", "x\\..\\user@test.com"):
            data = {"username": username, "role": "DomainAdmins"}
            resp = self.client.patch(url, data, format="json")
            self.assertEqual(resp.status_code, 400)
            self.assertIn("username", resp.json())

    def test_rename_to_existing_username_other_case(self):
        account, domain = self._create_domain_admin_without_mailbox()
        url = reverse("v2:account-detail", args=[account.pk])
        data = {"username": "USER@test.com", "role": "DomainAdmins"}
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("username", resp.json())

    def test_rename_without_mailbox_data_renames_mailbox(self):
        account = core_models.User.objects.get(username="admin@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {"username": "boss@test.com", "role": "DomainAdmins"}
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.email, "boss@test.com")
        self.assertEqual(account.mailbox.full_address, "boss@test.com")

    def test_mailbox_options_update(self):
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {
                "message_limit": 10,
                "is_send_only": True,
            },
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.mailbox.message_limit, 10)
        self.assertEqual(account.mailbox.is_send_only, True)

        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 10},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.mailbox.message_limit, 10)

        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {
                "message_limit": None,
                "is_send_only": False,
            },
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.mailbox.message_limit, None)
        self.assertEqual(account.mailbox.is_send_only, False)

    def test_update_aliases(self):
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 10},
            "aliases": ["aliasupdate1@test.com"],
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            models.Alias.objects.filter(address="aliasupdate1@test.com").exists()
        )

        # Create an alias for another user
        url = reverse("v2:account-list")
        data = {
            "username": "toto@test.com",
            "role": "SimpleUsers",
            "mailbox": {"use_domain_quota": True},
            "password": "Toto12345",
            "language": "fr",
            "aliases": ["totoalias@test.com"],
        }
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 201)

        # Try updating existing account with this newly created alias
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "password": "Toto12345",
            "mailbox": {"quota": 10},
            "aliases": [
                "totoalias@test.com",
                "aliasupdate1@test.com",
            ],
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        alias = models.Alias.objects.filter(address="totoalias@test.com")
        self.assertTrue(alias.exists())
        alias_recipients = list(alias.first().recipients)
        self.assertIn("toto@test.com", alias_recipients)
        self.assertIn("user@test.com", alias_recipients)

        # Try deleting the aliases
        data = {
            "username": "user@test.com",
            "role": "SimpleUsers",
            "mailbox": {"quota": 10},
            "aliases": [],
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(
            models.Alias.objects.filter(address="aliasupdate1@test.com").exists()
        )
        alias_recipients = list(
            models.Alias.objects.filter(address="totoalias@test.com").first().recipients
        )
        self.assertEqual(alias_recipients, ["toto@test.com"])

    def test_update_aliases_ignores_inaccessible_aliases(self):
        """A domain admin can't alter another domain's aliases via an account."""
        admin = core_models.User.objects.get(username="admin@test.com")
        admin2 = core_models.User.objects.get(username="admin@test2.com")
        domain2 = models.Domain.objects.get(name="test2.com")
        models.Alias.objects.create(
            creator=admin2,
            domain=domain2,
            address="forward@test2.com",
            recipients=["user@test.com"],
        )
        models.Alias.objects.create(
            creator=admin2,
            domain=domain2,
            address="multi@test2.com",
            recipients=["user@test.com", "user@test2.com"],
        )
        models.Alias.objects.create(
            creator=admin,
            domain=models.Domain.objects.get(name="test.com"),
            address="owned@test.com",
            recipients=["user@test.com"],
        )
        self.authenticate_user(admin)
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])

        # Sending back the aliases as returned by the API must work
        aliases = self.client.get(url).json()["aliases"]
        self.assertIn("forward@test2.com", aliases)
        resp = self.client.patch(url, {"aliases": aliases}, format="json")
        self.assertEqual(resp.status_code, 200)

        resp = self.client.patch(url, {"aliases": []}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            list(models.Alias.objects.get(address="forward@test2.com").recipients),
            ["user@test.com"],
        )
        self.assertCountEqual(
            models.Alias.objects.get(address="multi@test2.com").recipients,
            ["user@test.com", "user@test2.com"],
        )
        self.assertFalse(models.Alias.objects.filter(address="owned@test.com").exists())

    def test_aliases_cant_add_mailbox_to_inaccessible_alias(self):
        """A domain admin can't add a mailbox to an alias it can't access."""
        # Limits would otherwise reject the request for an unrelated reason
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        self.set_global_parameter("enable_domain_limits", False, app="limits")
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        domain = models.Domain.objects.get(name="test.com")
        domain.add_admin(reseller)
        # Created by the reseller: not granted to the domain admins
        models.Alias.objects.create(
            creator=reseller,
            domain=domain,
            address="team@test.com",
            recipients=["user@test2.com"],
        )
        admin = core_models.User.objects.get(username="admin@test.com")
        self.authenticate_user(admin)

        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        # A case variation must not escape the check
        addresses = ["team@test.com", "Team@test.com", "TEAM@TEST.COM"]
        for address in addresses:
            resp = self.client.patch(url, {"aliases": [address]}, format="json")
            self.assertEqual(resp.status_code, 400, address)

            data = {
                "username": "newuser@test.com",
                "password": "Toto12345",
                "role": "SimpleUsers",
                "mailbox": {"use_domain_quota": True},
                "aliases": [address],
            }
            resp = self.client.post(reverse("v2:account-list"), data, format="json")
            self.assertEqual(resp.status_code, 400, address)
            self.assertFalse(
                core_models.User.objects.filter(username="newuser@test.com").exists()
            )

        f = ContentFile(b"alias;team@test.com;true;user@test.com", name="ids.csv")
        resp = self.client.post(
            reverse("v2:identities-import-from-csv"),
            {"sourcefile": f, "continue_if_exists": True},
        )
        self.assertFalse(resp.json()["status"])
        self.assertEqual(
            list(models.Alias.objects.get(address="team@test.com").recipients),
            ["user@test2.com"],
        )

    def test_update_admin(self):
        account = core_models.User.objects.get(username="admin")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "username": "superadmin@test.com",
            "role": "SuperAdmins",
            "password": "Toto12345",
            "mailbox": {"quota": 10},
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

        account.refresh_from_db()
        self.assertEqual(account.email, data["username"])
        self.assertEqual(account.mailbox.full_address, data["username"])

    def test_update_resources(self):
        account = core_models.User.objects.get(username="admin@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        data = {
            "resources": [
                {"name": "mailboxes", "max_value": 10},
                {"name": "mailbox_aliases", "max_value": 10},
            ]
        }
        resp = self.client.patch(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        limit = account.userobjectlimit_set.get(name="mailboxes")
        self.assertEqual(limit.max_value, 10)

    def test_get_with_resources(self):
        account = core_models.User.objects.get(username="admin@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        resp = self.client.get(url, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["resources"]), 2)

    def _set_quota(self, email, value, expected_status=200):
        account = core_models.User.objects.get(username=email)
        values = {
            "username": email,
            "role": "SimpleUsers",
            "mailbox": {"use_domain_quota": False, "quota": value},
            "is_active": True,
            "language": "en",
        }
        response = self.client.put(
            reverse("v2:account-detail", args=[account.id]), values, format="json"
        )
        self.assertEqual(response.status_code, expected_status)

    def test_set_nul_quota_as_superadmin(self):
        self._set_quota("user@test.com", 0)

    def test_set_nul_quota_as_domainadmin(self):
        """Check cases where a domain admin set unlimited quota."""
        dadmin = core_models.User.objects.get(username="admin@test.com")
        self.authenticate_user(dadmin)
        # Fails because domain has a quota
        self._set_quota("user@test.com", 0, 400)

        dadmin = core_models.User.objects.get(username="admin@test2.com")
        self.authenticate_user(dadmin)
        # Ok because domain has no quota
        self._set_quota("user@test2.com", 0)

    def test_domain_quota(self):
        """Check domain quota."""
        dom = models.Domain.objects.get(name="test.com")
        dom.quota = 100
        dom.save(update_fields=["quota"])
        # 2 x 10MB
        self.assertEqual(dom.allocated_quota, 20)
        self._set_quota("user@test.com", 80)
        del dom.allocated_quota
        # 10 + 80 < 100 => ok
        self.assertEqual(dom.allocated_quota, 90)
        # 30 + 80 > 100 => failure
        self._set_quota("admin@test.com", 30, 400)


class IdentityViewSetTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def test_list(self):
        url = reverse("v2:identities-list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 8)

    def test_import(self):
        f = ContentFile(
            """
account; user1@test.com; toto; User; One; True; SimpleUsers; user1@test.com; 0
account; Truc@test.com; toto; René; Truc; True; DomainAdmins; truc@test.com; 5; test.com
alias; alias1@test.com; True; user1@test.com
forward; alias2@test.com; True; user1+ext@test.com
forward; fwd1@test.com; True; user@extdomain.com
dlist; dlist@test.com; True; user1@test.com; user@extdomain.com
""",
            name="identities.csv",
        )  # NOQA:E501
        self.client.post(
            reverse("v2:identities-import-from-csv"),
            {"sourcefile": f, "crypt_passwords": True},
        )
        admin = core_models.User.objects.get(username="admin")
        u1 = core_models.User.objects.get(username="user1@test.com")
        mb1 = u1.mailbox
        self.assertTrue(admin.is_owner(u1))
        self.assertEqual(u1.email, "user1@test.com")
        self.assertEqual(u1.first_name, "User")
        self.assertEqual(u1.last_name, "One")
        self.assertTrue(u1.is_active)
        self.assertEqual(u1.role, "SimpleUsers")
        self.assertTrue(mb1.use_domain_quota)
        self.assertEqual(mb1.quota, 0)
        self.assertTrue(admin.is_owner(mb1))
        self.assertEqual(mb1.full_address, "user1@test.com")
        self.assertTrue(self.client.login(username="user1@test.com", password="toto"))

        da = core_models.User.objects.get(username="truc@test.com")
        damb = da.mailbox
        self.assertEqual(da.first_name, "René")
        self.assertEqual(da.role, "DomainAdmins")
        self.assertEqual(damb.quota, 5)
        self.assertFalse(damb.use_domain_quota)
        self.assertEqual(damb.full_address, "truc@test.com")
        dom = models.Domain.objects.get(name="test.com")
        self.assertIn(da, dom.admins)
        u = core_models.User.objects.get(username="user@test.com")
        self.assertTrue(da.can_access(u))

        al = models.Alias.objects.get(address="alias1@test.com")
        self.assertTrue(al.aliasrecipient_set.filter(r_mailbox=u1.mailbox).exists())
        self.assertTrue(admin.is_owner(al))

        fwd = models.Alias.objects.get(address="fwd1@test.com")
        self.assertTrue(
            fwd.aliasrecipient_set.filter(
                address="user@extdomain.com",
                r_mailbox__isnull=True,
                r_alias__isnull=True,
            ).exists()
        )
        self.assertTrue(admin.is_owner(fwd))

        dlist = models.Alias.objects.get(address="dlist@test.com")
        self.assertTrue(dlist.aliasrecipient_set.filter(r_mailbox=u1.mailbox).exists())
        self.assertTrue(
            dlist.aliasrecipient_set.filter(address="user@extdomain.com").exists()
        )
        self.assertTrue(admin.is_owner(dlist))

    def test_import_domainadmin_non_owned_domain(self):
        """A reseller must not grant admin rights on a domain it cannot access.

        Regression test for cross-tenant privilege escalation: the extra
        administered domains columns of an account row were only checked
        for existence.
        """
        self.set_global_parameter("enable_admin_limits", False, app="limits")
        reseller = core_factories.UserFactory(
            username="reseller", groups=("Resellers",)
        )
        # The reseller owns test.com but not test2.com.
        grant_access_to_object(
            reseller, models.Domain.objects.get(name="test.com"), is_owner=True
        )
        token = Token.objects.create(user=reseller)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)
        url = reverse("v2:identities-import-from-csv")
        test2 = models.Domain.objects.get(name="test2.com")
        rows = [
            # With a mailbox in an owned domain
            "account;pwn@test.com;Toto12345;P;W;True;DomainAdmins;pwn@test.com;0;test2.com",
            # Without any mailbox
            "account;pwn2;Toto12345;P;W;True;DomainAdmins;;0;test2.com",
        ]
        for row in rows:
            f = ContentFile(row, name="identities.csv")
            resp = self.client.post(
                url, {"sourcefile": f, "sepchar": ";", "crypt_passwords": True}
            )
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["status"])
        self.assertFalse(
            core_models.User.objects.filter(
                username__in=["pwn@test.com", "pwn2"]
            ).exists()
        )
        self.assertEqual(
            [admin.username for admin in test2.admins], ["admin@test2.com"]
        )

        # An owned domain is still accepted.
        f = ContentFile(
            "account;pwn@test.com;Toto12345;P;W;True;DomainAdmins;pwn@test.com;0;test.com",
            name="identities.csv",
        )
        resp = self.client.post(
            url, {"sourcefile": f, "sepchar": ";", "crypt_passwords": True}
        )
        self.assertTrue(resp.json()["status"])
        da = core_models.User.objects.get(username="pwn@test.com")
        self.assertIn(da, models.Domain.objects.get(name="test.com").admins)

    def test_export(self):
        response = self.client.get(reverse("v2:identities-export"))
        expected_response = "account,admin,,,,True,SuperAdmins,,\r\naccount,admin@test.com,{PLAIN}toto,,,True,DomainAdmins,admin@test.com,10,test.com\r\naccount,admin@test2.com,{PLAIN}toto,,,True,DomainAdmins,admin@test2.com,10,test2.com\r\naccount,user@test.com,{PLAIN}toto,,,True,SimpleUsers,user@test.com,10\r\naccount,user@test2.com,{PLAIN}toto,,,True,SimpleUsers,user@test2.com,10\r\nalias,alias@test.com,True,user@test.com\r\nalias,forward@test.com,True,user@external.com\r\nalias,postmaster@test.com,True,test@truc.fr,toto@titi.com\r\n"  # NOQA:E501
        received_content = force_str(response.content.strip()).split("\r\n")
        # Empty admin password because it is hashed using SHA512-CRYPT
        admin_row = received_content[0].split(",")
        admin_row[2] = ""
        received_content[0] = ",".join(admin_row)
        self.assertCountEqual(expected_response.strip().split("\r\n"), received_content)

    def test_export_accounts(self):
        response = self.client.get(f"{reverse('v2:identities-export')}?type=account")
        expected_response = "account,admin,,,,True,SuperAdmins,,\r\naccount,admin@test.com,{PLAIN}toto,,,True,DomainAdmins,admin@test.com,10,test.com\r\naccount,admin@test2.com,{PLAIN}toto,,,True,DomainAdmins,admin@test2.com,10,test2.com\r\naccount,user@test.com,{PLAIN}toto,,,True,SimpleUsers,user@test.com,10\r\naccount,user@test2.com,{PLAIN}toto,,,True,SimpleUsers,user@test2.com,10\r\n"  # NOQA:E501
        received_content = force_str(response.content.strip()).split("\r\n")
        # Empty admin password because it is hashed using SHA512-CRYPT
        admin_row = received_content[0].split(",")
        admin_row[2] = ""
        received_content[0] = ",".join(admin_row)
        self.assertCountEqual(expected_response.strip().split("\r\n"), received_content)

    def test_export_aliases(self):
        response = self.client.get(f"{reverse('v2:identities-export')}?type=alias")
        expected_response = "alias,alias@test.com,True,user@test.com\r\nalias,forward@test.com,True,user@external.com\r\nalias,postmaster@test.com,True,test@truc.fr,toto@titi.com\r\n"  # NOQA:E501
        received_content = force_str(response.content.strip()).split("\r\n")
        self.assertCountEqual(expected_response.strip().split("\r\n"), received_content)


class AliasViewSetTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()

    def test_validate(self):
        url = reverse("v2:alias-validate")
        data = {"address": "alias@unknown.com"}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)

        data = {"address": "alias@test.com"}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["address"][0], "This alias already exists")

        data = {"address": "alias2@test.com"}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 204)

    def test_create_existing_address_other_case(self):
        values = {"address": "Alias@test.com", "recipients": ["user@test.com"]}
        resp = self.client.post(reverse("v2:alias-list"), values, format="json")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["address"][0], "This alias already exists")

    def test_list_filter_by_domain(self):
        url = reverse("v2:alias-list")
        resp = self.client.get(url, {"domain": "test.com"})
        self.assertEqual(resp.status_code, 200)
        addresses = [a["address"] for a in resp.json()["results"]]
        self.assertIn("alias@test.com", addresses)
        self.assertTrue(all(a.endswith("@test.com") for a in addresses))

        resp = self.client.get(url, {"domain": "test2.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(
            "alias@test.com", [a["address"] for a in resp.json()["results"]]
        )

    def test_list_filter_by_non_owned_domain(self):
        self.authenticate_user(core_models.User.objects.get(username="admin@test.com"))
        resp = self.client.get(reverse("v2:alias-list"), {"domain": "test2.com"})
        self.assertEqual(resp.status_code, 400)

    def test_random_address(self):
        url = reverse("v2:alias-random-address")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("address", resp.json())

    def test_create_on_existing_account(self):
        values = {
            "address": "user@test.com",
            "recipients": ["ext@doman.test"],
            "enabled": True,
        }
        response = self.client.post(reverse("v2:alias-list"), values, format="json")
        self.assertEqual(response.status_code, 201)
        # Check that internal alias has not been updated
        alias = models.Alias.objects.get(address="user@test.com", internal=True)
        self.assertTrue(alias.aliasrecipient_set.count() == 1)
        alias = models.Alias.objects.get(address="user@test.com", internal=False)
        self.assertTrue(alias.aliasrecipient_set.count() == 1)


class UserAccountViewSetTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()
        cls.da = core_models.User.objects.get(username="admin@test.com")
        cls.da_token = Token.objects.create(user=cls.da)

    def test_forward(self):
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.da_token.key)
        url = reverse("v2:user_account-forward")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.json()["recipients"], None)
        self.assertEqual(
            models.Alias.objects.filter(
                internal=False, address=self.da.username
            ).count(),
            0,
        )

        data = {"recipients": "user@domain.ext"}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.da.mailbox.aliasrecipient_set.count(), 1)
        self.assertEqual(
            models.Alias.objects.filter(
                internal=False, address=self.da.username
            ).count(),
            1,
        )

        data = {"recipients": "user@domain.ext", "keepcopies": True}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(
            models.Alias.objects.filter(address=self.da.username).count(), 2
        )

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["keepcopies"])

        data = {"keepcopies": False}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            models.Alias.objects.filter(address=self.da.username).count(), 1
        )

        data = {"recipients": "", "keepcopies": False}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            models.Alias.objects.filter(
                internal=False, address=self.da.username
            ).count(),
            0,
        )

    def test_forward_requires_authentication(self):
        """Anonymous requests must be rejected, not served as AllowAny."""
        self.client.credentials()  # drop the auth header
        url = reverse("v2:user_account-forward")
        resp = self.client.get(url)
        self.assertIn(resp.status_code, (401, 403))

    def test_forward_requires_a_mailbox(self):
        """Authenticated users without a mailbox must be denied (HasMailbox)."""
        user = core_factories.UserFactory(
            username="nomailbox@test.com", groups=("SimpleUsers",)
        )
        self.assertFalse(hasattr(user, "mailbox"))
        self.authenticate_user(user)
        url = reverse("v2:user_account-forward")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)


class AlarmViewSetTestCase(ModoAPITestCase):
    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        """Create test data."""
        super().setUpTestData()
        factories.populate_database()
        factories.AlarmFactory(
            domain__name="test.com", mailbox=None, title="Test alarm"
        )
        cls.da_token = Token.objects.create(
            user=core_models.User.objects.get(username="admin@test.com")
        )

    def test_list(self):
        url = reverse("v2:alarm-list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["results"]), 1)

    def test_list_filtered_by_status(self):
        factories.AlarmFactory(
            domain__name="test.com",
            mailbox=None,
            title="Closed alarm",
            status=constants.ALARM_CLOSED,
        )
        url = reverse("v2:alarm-list")
        for status, title in [
            (constants.ALARM_OPENED, "Test alarm"),
            (constants.ALARM_CLOSED, "Closed alarm"),
        ]:
            resp = self.client.get(url, {"status": status})
            self.assertEqual(resp.status_code, 200)
            results = resp.json()["results"]
            self.assertEqual([alarm["title"] for alarm in results], [title])

    def test_alarm_does_not_expose_domain_secrets(self):
        """The nested domain must expose only pk/name, not sensitive fields.

        A previous __all__/depth=1 serializer leaked the whole related
        Domain, including dkim_private_key_path.
        """
        domain = models.Domain.objects.get(name="test.com")
        domain.dkim_private_key_path = "/secret/test.com.pem"
        domain.save()
        url = reverse("v2:alarm-list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        alarm = resp.json()["results"][0]
        self.assertEqual(set(alarm["domain"].keys()), {"pk", "name"})
        self.assertEqual(alarm["domain"]["name"], "test.com")
        self.assertNotIn("dkim_private_key_path", alarm["domain"])
        # Sanity: expected scalar fields are still present.
        self.assertIn("status", alarm)
        self.assertIn("title", alarm)

    def test_update_alarm(self):
        """Try updating alarm status and delete it afterward."""

        domain = models.Domain.objects.get(name="test.com")

        # Try performing action on restricted domains
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.da_token.key)
        domain = models.Domain.objects.get(name="test2.com")
        alarm_restricted = models.Alarm.objects.create(
            domain=domain, mailbox=None, title="Test alarm 2"
        )
        alarm_restricted.save()
        url = reverse("v2:alarm-switch", args=[alarm_restricted.pk])
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 405)
        url = reverse("v2:alarm-detail", args=[alarm_restricted.pk])
        resp = self.client.delete(url)
        self.assertEqual(resp.status_code, 404)

        # Perform actions as SuperAdmin
        self.client.credentials(HTTP_AUTHORIZATION="Token " + self.token.key)

        alarm = models.Alarm.objects.create(
            domain=domain, mailbox=None, title="Test alarm 3"
        )
        alarm.save()

        # Switch status of the alarm to close
        url = reverse("v2:alarm-switch", args=[alarm.pk])
        resp = self.client.patch(url, {"status": constants.ALARM_CLOSED})
        self.assertEqual(resp.status_code, 204)

        # Check actual status
        url = reverse("v2:alarm-detail", args=[alarm.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.json()["status"], constants.ALARM_CLOSED)

        # Switch status back to open
        url = reverse("v2:alarm-switch", args=[alarm.pk])
        resp = self.client.patch(url, {"status": constants.ALARM_OPENED})
        self.assertEqual(resp.status_code, 204)

        # Check actual status
        url = reverse("v2:alarm-detail", args=[alarm.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.json()["status"], constants.ALARM_OPENED)

        # Try to set an non-existant status
        url = reverse("v2:alarm-switch", args=[alarm.pk])
        resp = self.client.patch(url, {"status": 10})
        self.assertEqual(resp.status_code, 400)

        # Delete the alarm
        url = reverse("v2:alarm-detail", args=[alarm.pk])
        resp = self.client.delete(url)
        self.assertEqual(resp.status_code, 204)

    def test_bulk_delete(self):
        url = reverse("v2:alarm-bulk-delete")
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 400)
        data = {"ids": ["toto"]}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 400)
        alarm1 = factories.AlarmFactory(
            domain__name="test.com", mailbox=None, title="Test alarm"
        )
        alarm2 = factories.AlarmFactory(
            domain__name="test.com", mailbox=None, title="Test alarm"
        )
        data = {"ids": [alarm1.pk, alarm2.pk]}
        resp = self.client.post(url, data, format="json")
        self.assertEqual(resp.status_code, 204)
        with self.assertRaises(models.Alarm.DoesNotExist):
            alarm1.refresh_from_db()
        with self.assertRaises(models.Alarm.DoesNotExist):
            alarm2.refresh_from_db()


class AccountSerializerSignalsTestCase(ModoAPITestCase):
    """Plugins can extend the account serializers, like the domain one."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        super().setUpTestData()
        factories.populate_database()

    def setUp(self):
        super().setUp()
        self.create_calls = []
        self.update_calls = []

        def add_field(sender, **kwargs):
            return {
                "extra_field": drf_serializers.CharField(
                    required=False, allow_blank=True, write_only=True
                )
            }

        def add_data(sender, account, **kwargs):
            return {"extra_field": f"data-for-{account.username}"}

        def on_create(sender, account, plugin_data, request, **kwargs):
            self.create_calls.append((account.username, dict(plugin_data)))

        def on_update(sender, account, plugin_data, request, **kwargs):
            self.update_calls.append((account.username, dict(plugin_data)))

        for signal, receiver, sender in [
            (
                admin_signals.extra_account_serializer_fields,
                add_field,
                serializers.WritableAccountSerializer,
            ),
            (
                admin_signals.extra_account_serializer_data,
                add_data,
                serializers.AccountSerializer,
            ),
            (
                admin_signals.account_post_create_via_api,
                on_create,
                serializers.WritableAccountSerializer,
            ),
            (
                admin_signals.account_post_update_via_api,
                on_update,
                serializers.WritableAccountSerializer,
            ),
        ]:
            signal.connect(receiver, sender=sender)
            self.addCleanup(signal.disconnect, receiver, sender=sender)

    def test_badges(self):
        def add_badges(sender, **kwargs):
            return [
                {
                    "name": "myplugin.user",
                    "label": "User",
                    "icon": "mdi-account",
                    "filter": Q(username="user@test.com"),
                }
            ]

        def add_other_badge(sender, **kwargs):
            return [
                {
                    "name": "otherplugin.test2",
                    "label": "Test2",
                    "color": "warning",
                    "title": "Why",
                    "filter": Q(mailbox__domain__name="test2.com"),
                },
                # Duplicate name: ignored, the first badge wins
                {
                    "name": "myplugin.user",
                    "label": "Duplicate",
                    "filter": Q(mailbox__domain__name="test2.com"),
                },
            ]

        for receiver in (add_badges, add_other_badge):
            admin_signals.extra_account_badges.connect(receiver)
            self.addCleanup(admin_signals.extra_account_badges.disconnect, receiver)
        url = reverse("v2:account-list")
        response = self.client.get(url)
        badges = {
            entry["username"]: entry["badges"] for entry in response.json()["results"]
        }
        self.assertEqual(
            badges["user@test.com"],
            [
                {
                    "name": "myplugin.user",
                    "label": "User",
                    "color": "default",
                    "icon": "mdi-account",
                }
            ],
        )
        self.assertEqual(
            [badge["label"] for badge in badges["user@test2.com"]], ["Test2"]
        )
        self.assertEqual(badges["admin@test.com"], [])
        # Filtered by badge
        response = self.client.get(url, {"badge": "otherplugin.test2"})
        self.assertCountEqual(
            [entry["username"] for entry in response.json()["results"]],
            ["admin@test2.com", "user@test2.com"],
        )
        response = self.client.get(url, {"badge": "myplugin.user"})
        self.assertEqual(
            [entry["username"] for entry in response.json()["results"]],
            ["user@test.com"],
        )
        response = self.client.get(url, {"badge": "unknown"})
        self.assertEqual(response.json()["results"], [])
        # Detail
        account = core_models.User.objects.get(username="user@test.com")
        response = self.client.get(reverse("v2:account-detail", args=[account.pk]))
        self.assertEqual(response.json()["badges"][0]["name"], "myplugin.user")

    def test_locked_fields(self):
        def lock_fields(sender, account, **kwargs):
            return ["password", "role"] if account.username == "user@test.com" else []

        admin_signals.extra_account_locked_fields.connect(lock_fields)
        self.addCleanup(
            admin_signals.extra_account_locked_fields.disconnect, lock_fields
        )
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        response = self.client.get(url)
        self.assertEqual(response.json()["locked_fields"], ["password", "role"])
        # Forms send the whole account: unchanged values are accepted
        response = self.client.patch(
            url, {"role": "SimpleUsers", "first_name": "Bob"}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        for data in [{"role": "DomainAdmins"}, {"password": "Toto12345"}]:
            response = self.client.patch(url, data, format="json")
            self.assertEqual(response.status_code, 400)
            self.assertIn(next(iter(data)), response.json())
        other = core_models.User.objects.get(username="user@test2.com")
        response = self.client.patch(
            reverse("v2:account-detail", args=[other.pk]),
            {"password": "Toto12345"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_extra_data_in_list_and_retrieve(self):
        response = self.client.get(reverse("v2:account-list"))
        for entry in response.json()["results"]:
            self.assertEqual(entry["extra_field"], f"data-for-{entry['username']}")
        account = core_models.User.objects.get(username="user@test.com")
        response = self.client.get(reverse("v2:account-detail", args=[account.pk]))
        self.assertEqual(response.json()["extra_field"], "data-for-user@test.com")

    def test_create_signal_receives_plugin_data(self):
        data = {
            "username": "plugin@test.com",
            "role": "SimpleUsers",
            "mailbox": {"use_domain_quota": True},
            "password": "Toto12345",
            "extra_field": "hello",
        }
        response = self.client.post(reverse("v2:account-list"), data, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            self.create_calls, [("plugin@test.com", {"extra_field": "hello"})]
        )

    def test_update_signal_receives_plugin_data(self):
        account = core_models.User.objects.get(username="user@test.com")
        url = reverse("v2:account-detail", args=[account.pk])
        for limits in [True, False]:
            self.set_global_parameter("enable_admin_limits", limits, app="limits")
            self.update_calls = []
            response = self.client.patch(url, {"extra_field": "bye"}, format="json")
            self.assertEqual(response.status_code, 200)
            # Never set on the account itself
            self.assertFalse(
                hasattr(core_models.User.objects.get(pk=account.pk), "extra_field")
            )
            self.assertEqual(
                self.update_calls, [("user@test.com", {"extra_field": "bye"})]
            )
            response = self.client.patch(url, {"first_name": "Jo"}, format="json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.update_calls[-1], ("user@test.com", {}))
