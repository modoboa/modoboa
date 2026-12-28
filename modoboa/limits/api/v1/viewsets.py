"""Limits API."""

from django.contrib.contenttypes.models import ContentType

from rest_framework import mixins, viewsets
from rest_framework.permissions import DjangoModelPermissions, IsAuthenticated

from modoboa.core import models as core_models
from modoboa.lib.throttle import GetThrottleViewsetMixin
from . import serializers


class ResourcesViewSet(
    GetThrottleViewsetMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """Resources viewset."""

    permission_classes = [IsAuthenticated, DjangoModelPermissions]
    serializer_class = serializers.ResourcesSerializer

    def get_queryset(self):
        """Filter queryset based on current user."""
        user = self.request.user
        accesses = user.objectaccess_set.filter(
            content_type=ContentType.objects.get_for_model(user)
        )
        if not user.is_superuser:
            # Resources come from the owner's pool: only the owner may
            # see or change them
            accesses = accesses.filter(is_owner=True).exclude(object_id=user.pk)
        return core_models.User.objects.filter(
            pk__in=accesses.values_list("object_id", flat=True)
        )
