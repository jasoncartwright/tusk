from django.db import models

from tusk.core.fields import EncryptedTextField


class Secretive(models.Model):
    """Test-only model exercising EncryptedTextField."""

    name = models.CharField(max_length=50)
    secret = EncryptedTextField(blank=True, null=True)
    other_secret = EncryptedTextField(blank=True, default="")

    def __str__(self):
        return self.name
