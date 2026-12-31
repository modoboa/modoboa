"""Custom middlewares."""

import logging

from django.core.cache import cache
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from django.utils.encoding import smart_str

from rest_framework.settings import api_settings
from rest_framework.throttling import BaseThrottle

from modoboa.core.loggers import audit
from modoboa.lib import signals as lib_signals
from modoboa.lib.exceptions import ModoboaException
from modoboa.lib.web_utils import _render_error

logger = logging.getLogger("modoboa.admin")

# RFC 9745 date: 2027-01-01
API_V1_DEPRECATION = "@1798761600"


def is_ajax(request):
    return request.META.get("HTTP_X_REQUESTED_WITH") == "XMLHttpRequest"


class TrustedProxyMiddleware(MiddlewareMixin):
    """Set REMOTE_ADDR to the client address reported by trusted proxies.

    X-Forwarded-For is client-controlled except for the NUM_PROXIES last
    entries, the address is picked as rate limits do.
    """

    def process_request(self, request):
        if api_settings.NUM_PROXIES:
            request.META["REMOTE_ADDR"] = BaseThrottle().get_ident(request)


class CommonExceptionCatcher(MiddlewareMixin):
    """Modoboa exceptions catcher.

    It also signals the deprecation of the API v1: settings.py of existing
    instances would lack a dedicated middleware.
    """

    def process_response(self, request, response):
        match = request.resolver_match
        if match and match.namespaces[:1] == ["v1"]:
            response["Deprecation"] = API_V1_DEPRECATION
            self.log_api_v1_usage(request)
        return response

    def log_api_v1_usage(self, request):
        """Tell administrators who still uses the API v1, once a day per user."""
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return
        if cache.add(f"api_v1_usage_{user.pk}", True, 86400):
            logger.warning(
                f"User '{user.username}' uses the deprecated API v1 "
                f"({request.method} {request.path})",
                extra=audit(
                    "core.api_v1.used",
                    request,
                    user_agent=request.headers.get("User-Agent", "")[:255],
                ),
            )

    def process_exception(self, request, exception):
        if not isinstance(exception, ModoboaException):
            return None

        if "/api/" in request.path:
            http_code = exception.http_code if exception.http_code else 500
            return JsonResponse({"error": str(exception)}, status=http_code)

        return _render_error(request, user_context={"error": smart_str(exception)})


class RequestCatcherMiddleware(MiddlewareMixin):
    """Simple middleware to store the current request."""

    def process_request(self, request):
        lib_signals.set_current_request(request)

    def process_response(self, request, response):
        """Empty store."""
        lib_signals.set_current_request(None)
        return response
