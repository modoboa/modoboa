"""Check the guide to migrate from the API v1 to the API v2 (rest_api.md).

To remove with the API v1.
"""

from django.core.cache import cache
from django.urls import get_resolver, resolve, reverse

from modoboa.admin import factories, models
from modoboa.core.models import User
from modoboa.lib.tests import ModoAPITestCase


def get_routes(version: str) -> dict:
    """Return the {url name: {(method, action)}} exposed by an API version."""
    result = {}
    resolver = get_resolver().namespace_dict[version][1]
    stack = [resolver]
    while stack:
        for pattern in stack.pop().url_patterns:
            if hasattr(pattern, "url_patterns"):
                stack.append(pattern)
            elif hasattr(pattern.callback, "actions"):
                result.setdefault(pattern.name, set()).update(
                    pattern.callback.actions.items()
                )
    return result


class APIv1MigrationTestCase(ModoAPITestCase):
    """Send to the API v2 what integrations send to the API v1."""

    @classmethod
    def setUpTestData(cls):  # NOQA:N802
        super().setUpTestData()
        factories.populate_database()
        cls.domain = models.Domain.objects.get(name="test.com")

    def setUp(self):
        super().setUp()
        self.set_global_parameters(
            {"enable_admin_limits": False, "enable_domain_limits": False}, app="limits"
        )
        # Do not get throttled
        self.addCleanup(cache.clear)

    def post_account(self, version="v2", **kwargs):
        data = {
            "username": "new@test.com",
            "role": "SimpleUsers",
            "password": "Toto1234",
            **kwargs,
        }
        return self.client.post(reverse(f"{version}:account-list"), data, format="json")

    def test_routes(self):
        """DELETE on domains is the only route missing from the API v2."""
        v2_routes = get_routes("v2")
        missing = {
            (name, method)
            for name, methods in get_routes("v1").items()
            for method, _action in methods - v2_routes.get(name, set())
            # Added by DRF once a view has been called
            if method != "head"
        }
        self.assertEqual(missing, {("domain-detail", "delete")})

    def test_identical_endpoints(self):
        for name in ("domain_alias", "sender_address", "relaydomain", "resources"):
            v1, v2 = (
                resolve(reverse(f"{version}:{name}-detail", args=[1])).func.cls
                for version in ("v1", "v2")
            )
            self.assertIs(v1, v2)

    def test_lists(self):
        """Lists are paginated, items keep their fields."""
        for name, removed in (
            ("domain", set()),
            ("account", set()),
            ("alias", {"internal"}),
        ):
            with self.subTest(name=name):
                v1 = self.client.get(reverse(f"v1:{name}-list")).json()
                v2 = self.client.get(
                    reverse(f"v2:{name}-list"), {"page": 1, "page_size": 100}
                ).json()
                self.assertEqual(v2["count"], len(v1))
                self.assertEqual(
                    {item["pk"] for item in v1}, {item["pk"] for item in v2["results"]}
                )
                self.assertEqual(set(v1[0]) - set(v2["results"][0]), removed)

    def test_delete_domain(self):
        url = reverse("v2:domain-detail", args=[self.domain.pk])
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.assertTrue(models.Domain.objects.filter(pk=self.domain.pk).exists())
        url = reverse("v2:domain-delete", args=[self.domain.pk])
        self.assertEqual(self.client.post(url).status_code, 204)

    def test_filter_by_domain(self):
        v1 = self.client.get(reverse("v1:account-list"), {"domain": "test.com"})
        url = reverse("v2:account-list")
        v2 = self.client.get(url, {"domain": self.domain.pk})
        self.assertEqual(v2.json()["count"], len(v1.json()))
        self.assertEqual(self.client.get(url, {"domain": "test.com"}).status_code, 400)
        # Not changed for aliases
        v1 = self.client.get(reverse("v1:alias-list"), {"domain": "test.com"})
        v2 = self.client.get(reverse("v2:alias-list"), {"domain": "test.com"})
        self.assertEqual(v2.json()["count"], len(v1.json()))

    def test_random_password(self):
        response = self.post_account(password="", random_password=True)
        self.assertEqual(response.status_code, 400)
        password = self.client.get(reverse("v2:account-random-password")).json()
        self.assertEqual(self.post_account(**password).status_code, 201)

    def test_mailbox_address(self):
        """The address of a mailbox is the username."""
        mailbox = {"full_address": "other@test.com", "quota": 10}
        response = self.post_account(
            username="new@test.com", role="DomainAdmins", mailbox=mailbox
        )
        self.assertEqual(response.status_code, 201)
        self.assertNotIn("full_address", response.json()["mailbox"])
        account = User.objects.get(pk=response.json()["pk"])
        self.assertEqual(account.mailbox.full_address, "new@test.com")
        response = self.client.get(reverse("v2:account-detail", args=[account.pk]))
        self.assertEqual(response.json()["mailbox"]["full_address"], "new@test.com")
        response = self.post_account(
            username="new", role="DomainAdmins", mailbox=mailbox
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("username", response.json())

    def test_domains_of_account(self):
        data = {"username": "da", "role": "DomainAdmins", "domains": ["test.com"]}
        response = self.post_account(**data)
        self.assertEqual(response.status_code, 201)
        admin = User.objects.get(username="da")
        self.assertIn(admin, self.domain.admins)
        # Ignored on update
        response = self.client.patch(
            reverse("v2:account-detail", args=[admin.pk]),
            {"username": "da", "role": "DomainAdmins", "domains": ["test2.com"]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn(admin, self.domain.admins)
        domain2 = models.Domain.objects.get(name="test2.com")
        self.assertNotIn(admin, domain2.admins)
        # Ignored if limits are enabled
        self.set_global_parameter("enable_admin_limits", True, app="limits")
        response = self.post_account(**{**data, "username": "da2"})
        self.assertEqual(response.status_code, 201)
        admin = User.objects.get(username="da2")
        self.assertNotIn(admin, self.domain.admins)
        response = self.client.post(
            reverse("v2:domain-add-administrator", args=[self.domain.pk]),
            {"account": admin.pk},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(admin, self.domain.admins)

    def test_relay_domain_requires_transport(self):
        for version, status in (("v1", 201), ("v2", 400)):
            response = self.client.post(
                reverse(f"{version}:domain-list"),
                {
                    "name": "relay.com",
                    "type": "relaydomain",
                    "quota": 0,
                    "default_mailbox_quota": 0,
                },
                format="json",
            )
            self.assertEqual(response.status_code, status)
