import base64

from allauth.usersessions.models import UserSession
from cryptography.hazmat.primitives.asymmetric import ec
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema
from knox.models import get_token_model
from rest_framework import serializers, status
from rest_framework.exceptions import NotAuthenticated
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api.tokens import login_of, session_key_of
from core.utils.tenant_urls import storefront_language_choices
from notification.devices import browser_family, service_host, subscribe
from notification.models.push import PushSubscription, endpoint_digest
from notification.throttles import PushThrottle
from tenant.features import feature_gates


class PushEndpointSerializer(serializers.Serializer):
    endpoint = serializers.CharField(
        max_length=8192, trim_whitespace=False, write_only=True
    )


class PushKeyField(serializers.RegexField):
    """A browser's key: base64url without padding (Push API, ``toJSON``)."""

    def __init__(self, **kwargs):
        super().__init__(
            r"\A[A-Za-z0-9_-]+\Z",
            trim_whitespace=False,
            write_only=True,
            **kwargs,
        )


class PushKeysSerializer(serializers.Serializer):
    p_256dh = PushKeyField(source="p256dh", max_length=87)
    auth = PushKeyField(max_length=22)

    def validate_p_256dh(self, value):
        point = _decode(value)
        if len(point) == 65:
            try:
                ec.EllipticCurvePublicKey.from_encoded_point(
                    ec.SECP256R1(), point
                )
            except ValueError:
                pass
            else:
                return value
        raise serializers.ValidationError(
            _("Invalid public key."), code="invalid"
        )

    def validate_auth(self, value):
        if len(_decode(value)) != 16:
            raise serializers.ValidationError(
                _("Invalid authentication secret."), code="invalid"
            )
        return value


def _decode(value: str) -> bytes:
    try:
        return base64.b64decode(
            value, altchars=b"-_", validate=True, padded=False, canonical=True
        )
    except ValueError:
        return b""


class PushSubscribeSerializer(PushEndpointSerializer):
    language = serializers.ChoiceField(choices=storefront_language_choices())
    keys = PushKeysSerializer(write_only=True)

    def validate_endpoint(self, value):
        if not service_host(value):
            raise serializers.ValidationError(
                _("Invalid push service address."), code="invalid"
            )
        return value


def _session_key(request) -> str | None:
    """The key of the session that is this request's login: the one its API
    token was given to, or its own."""
    if isinstance(request.auth, get_token_model()):
        return session_key_of(request.auth)
    return request.session.session_key


def _login(request) -> int | None:
    """This request's login, by the id of allauth's row of its session."""
    if isinstance(request.auth, get_token_model()):
        return login_of(request.auth.digest)
    return (
        UserSession.objects.filter(session_key=request.session.session_key)
        .values_list("pk", flat=True)
        .first()
    )


class PushDeviceSerializer(serializers.ModelSerializer):
    #: This browser's address, switched on by the login that asks.
    current = serializers.SerializerMethodField()

    class Meta:
        model = PushSubscription
        fields = (
            "id",
            "family",
            "language",
            "created",
            "last_delivered",
            "current",
        )
        read_only_fields = fields

    def get_current(self, obj) -> bool:
        return (
            obj.digest == self.context["digest"]
            and obj.session_key == self.context["session_key"]
        )


class PushListSerializer(serializers.Serializer):
    endpoint = serializers.CharField(
        max_length=8192, trim_whitespace=False, write_only=True, required=False
    )


class PushView(APIView):
    permission_classes = [*feature_gates("web_push"), IsAuthenticated]
    throttle_classes = [*APIView.throttle_classes, PushThrottle]


class SubscribeView(PushView):
    @extend_schema(request=PushSubscribeSerializer, responses={204: None})
    def post(self, request):
        data = PushSubscribeSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        if not subscribe(
            request.user,
            _login(request),
            family=browser_family(request.headers.get("User-Agent", "")),
            **data.validated_data,
        ):
            # The login ended while the request ran.
            raise NotAuthenticated
        return Response(status=status.HTTP_204_NO_CONTENT)


class UnsubscribeView(PushView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=PushEndpointSerializer, responses={204: None})
    def post(self, request):
        data = PushEndpointSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        PushSubscription.objects.filter(
            account=request.user,
            digest=endpoint_digest(data.validated_data["endpoint"]),
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class DevicesView(PushView):
    # The current endpoint must never enter a URL or access log.
    @extend_schema(
        request=PushListSerializer, responses=PushDeviceSerializer(many=True)
    )
    def post(self, request):
        data = PushListSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        devices = (
            PushSubscription.objects.filter(account=request.user)
            .defer("endpoint", "auth", "p256dh")
            .order_by("pk")
        )
        return Response(
            PushDeviceSerializer(
                devices,
                many=True,
                context={
                    "digest": endpoint_digest(
                        data.validated_data.get("endpoint", "")
                    ),
                    "session_key": _session_key(request),
                },
            ).data
        )


class DeleteDeviceView(PushView):
    @extend_schema(responses={204: None})
    def delete(self, request, pk: int):
        device = get_object_or_404(
            PushSubscription, account=request.user, pk=pk
        )
        device.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
