import uuid

from django.db import models


class ActionDraft(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=16)
    device_id = models.CharField(max_length=64)
    model = models.CharField(max_length=32)
    binding = models.CharField(max_length=64)
    mode = models.CharField(max_length=16)
    actor = models.CharField(max_length=64, blank=True)
    payload = models.JSONField()
    summary = models.CharField(max_length=240)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    state = models.CharField(max_length=16, default="draft", db_index=True)
    message = models.CharField(max_length=300, blank=True)
    attempted_at = models.DateTimeField(null=True)


class DeviceGate(models.Model):
    device_id = models.CharField(primary_key=True, max_length=64)
    last_attempt = models.DateTimeField(null=True)
    # The amount last fed from the hub (screen or voice): the page's default.
    last_portions = models.PositiveSmallIntegerField(null=True)
