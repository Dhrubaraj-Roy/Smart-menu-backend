from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """Custom user model for restaurant owners (and future staff roles)."""

    phone_number = models.CharField(max_length=20, blank=True)

    def __str__(self) -> str:
        return self.email or self.username
