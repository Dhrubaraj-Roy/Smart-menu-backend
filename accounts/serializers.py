from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed

User = get_user_model()


class UserSerializer(serializers.ModelSerializer):
    """Serializer for reading and updating an authenticated staff profile."""

    class Meta:
        model = User
        fields = (
            "id",
            "username",
            "email",
            "first_name",
            "last_name",
            "phone_number",
            "date_joined",
        )
        read_only_fields = ("id", "username", "date_joined")

    def validate_email(self, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            return ""
        queryset = User.objects.filter(email__iexact=normalized)
        if self.instance is not None:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return normalized


class LoginSerializer(serializers.Serializer):
    """Authenticate a restaurant staff user by username or email and password."""

    username = serializers.CharField()
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        identifier = attrs["username"].strip()
        password = attrs["password"]

        lookup_username = identifier
        if identifier and not User.objects.filter(username=lookup_username).exists():
            matched = User.objects.filter(email__iexact=identifier).first()
            if matched is not None:
                lookup_username = matched.username

        user = authenticate(
            request=self.context.get("request"),
            username=lookup_username,
            password=password,
        )
        if user is None:
            raise AuthenticationFailed("Invalid username/email or password.")
        if not user.is_active:
            raise AuthenticationFailed("This account is inactive.")

        attrs["user"] = user
        return attrs


class ChangePasswordSerializer(serializers.Serializer):
    """Validate current password and enforce Django password rules for the new one."""

    old_password = serializers.CharField(write_only=True, trim_whitespace=False)
    new_password = serializers.CharField(write_only=True, min_length=8, trim_whitespace=False)

    def validate_old_password(self, value: str) -> str:
        user = self.context["request"].user
        if not user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value: str) -> str:
        validate_password(value, user=self.context["request"].user)
        return value
