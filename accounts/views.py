from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from .serializers import ChangePasswordSerializer, LoginSerializer, UserSerializer
from .throttles import LoginIdentifierThrottle, SafeScopedRateThrottle


def _auth_payload(user) -> dict:
    """Build JWT access/refresh tokens alongside serialized staff profile data."""
    refresh = RefreshToken.for_user(user)
    return {
        "user": UserSerializer(user).data,
        "access": str(refresh.access_token),
        "refresh": str(refresh),
    }


class LoginView(APIView):
    """Authenticate a staff user (username or email) and return JWT tokens."""

    permission_classes = [AllowAny]
    throttle_classes = [SafeScopedRateThrottle, LoginIdentifierThrottle]
    throttle_scope = "login"

    def post(self, request):
        serializer = LoginSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        return Response(_auth_payload(serializer.validated_data["user"]), status=status.HTTP_200_OK)


class ThrottledTokenRefreshView(TokenRefreshView):
    """Refresh JWT access tokens with scoped rate limiting."""

    throttle_classes = [SafeScopedRateThrottle]
    throttle_scope = "token_refresh"


class MeView(generics.RetrieveUpdateAPIView):
    """Retrieve or update the authenticated staff user's profile."""

    permission_classes = [IsAuthenticated]
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user


class ChangePasswordView(APIView):
    """Allow an authenticated staff user to change their password."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [SafeScopedRateThrottle]
    throttle_scope = "change_password"

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        request.user.set_password(serializer.validated_data["new_password"])
        request.user.save(update_fields=["password"])
        return Response({"detail": "Password updated successfully."}, status=status.HTTP_200_OK)
