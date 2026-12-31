"""Middleware tests."""

from django.core.cache import cache
from django.urls import reverse

from modoboa.core.models import Log
from modoboa.lib.tests import ModoAPITestCase


class APIv1DeprecationTestCase(ModoAPITestCase):
    """Check how the deprecation of the API v1 is signaled."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.logs = Log.objects.filter(action="core.api_v1.used")

    def test_v1(self):
        for _ in range(2):
            response = self.client.get(
                reverse("v1:domain-list"), headers={"user-agent": "my-script"}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Deprecation"], "@1798761600")
        # Logged once a day per user
        log = self.logs.get()
        self.assertEqual(log.actor, self.sadmin)
        self.assertEqual(log.extra["user_agent"], "my-script")

    def test_v1_anonymous(self):
        self.client.credentials()
        response = self.client.get(reverse("v1:domain-list"))
        self.assertEqual(response.status_code, 401)
        self.assertIn("Deprecation", response)
        self.assertFalse(self.logs.exists())

    def test_v2(self):
        response = self.client.get(reverse("v2:domain-list"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Deprecation", response)
        self.assertFalse(self.logs.exists())
