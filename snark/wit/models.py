import hashlib
import secrets
import uuid

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

API_KEY_PREFIX = "snk_"
# Characters of the secret kept in clear so an operator can recognise a key.
API_KEY_VISIBLE_LENGTH = 8


class Persona(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(unique=True, db_index=True)
    name = models.CharField(max_length=100)
    system_prompt = models.TextField()
    rules = models.JSONField(default=list)
    tone = models.CharField(max_length=50)
    temperature = models.FloatField(default=0.9)
    max_tokens = models.IntegerField(default=200)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "personas"

    def __str__(self):
        return f"{self.name} ({self.slug})"


class ResponseLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    persona = models.ForeignKey(
        Persona, on_delete=models.CASCADE, related_name="response_logs"
    )
    input_text = models.TextField(blank=True, default="")
    response_text = models.TextField()
    tokens_used = models.IntegerField(default=0)
    input_tokens = models.IntegerField(default=0)
    output_tokens = models.IntegerField(default=0)
    latency_ms = models.IntegerField(default=0)
    provider_name = models.CharField(max_length=50)
    model_name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "response_logs"
        indexes = [
            models.Index(fields=["persona", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.persona.slug} @ {self.created_at}"


class GenerationEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    persona = models.ForeignKey(
        Persona,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="events",
    )
    provider_name = models.CharField(max_length=50)
    model_name = models.CharField(max_length=100, blank=True, default="")
    success = models.BooleanField(default=True)
    fell_back = models.BooleanField(default=False)  # a non-primary provider served
    content_filtered = models.BooleanField(default=False)  # a content filter was hit
    streamed = models.BooleanField(default=False)
    error_code = models.CharField(max_length=40, blank=True, default="")
    error_detail = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "generation_events"
        indexes = [models.Index(fields=["-created_at"])]

    def __str__(self):
        return f"{self.provider_name} {'ok' if self.success else 'fail'} @ {self.created_at}"


def default_monthly_budget_usd():
    return settings.API_KEY_DEFAULT_MONTHLY_BUDGET_USD


class ApiKey(models.Model):
    """A credential for the API, issued by an operator.

    Only the SHA-256 digest of the secret is stored; the secret itself is shown
    once at creation. The secret is 256 bits of randomness, so a plain digest is
    enough — there is nothing to brute-force.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100, help_text="Who or what this key is for.")
    prefix = models.CharField(max_length=API_KEY_VISIBLE_LENGTH, editable=False)
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    is_active = models.BooleanField(default=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True, editable=False)
    rate_per_minute = models.PositiveIntegerField(
        default=60, validators=[MinValueValidator(1)]
    )
    monthly_budget_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=default_monthly_budget_usd,
        validators=[MinValueValidator(0)],
        help_text="Estimated USD this key may spend per calendar month (UTC).",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # DRF treats the object returned by an authenticator as the request user.
    # Marking it authenticated keeps anonymous per-IP throttling off key holders.
    is_authenticated = True

    class Meta:
        db_table = "api_keys"

    def __str__(self):
        return f"{self.name} ({self.prefix}…)"

    @staticmethod
    def hash_secret(raw):
        return hashlib.sha256(raw.encode()).hexdigest()

    def assign_new_secret(self):
        """Set a fresh secret on this key and return it. It cannot be read again."""
        raw = API_KEY_PREFIX + secrets.token_urlsafe(32)
        self.prefix = raw[:API_KEY_VISIBLE_LENGTH]
        self.key_hash = self.hash_secret(raw)
        return raw

    @classmethod
    def issue(cls, **fields):
        """Create and save a key. Returns ``(key, secret)``."""
        key = cls(**fields)
        raw = key.assign_new_secret()
        key.save()
        return key, raw

    def is_usable(self, now=None):
        now = now or timezone.now()
        return self.is_active and (self.expires_at is None or self.expires_at > now)

    @property
    def status(self):
        if not self.is_active:
            return "revoked"
        if not self.is_usable():
            return "expired"
        return "active"
