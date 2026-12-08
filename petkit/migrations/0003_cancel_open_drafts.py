from django.db import migrations

CANCELLED = "PetKit was updated: feeding moved to the hub. Nothing was sent."
UNCERTAIN = "The app was updated before this request finished. Check PetKit before feeding again."


def close_drafts(apps, schema_editor):
    """Close every open 0.2.x confirmation: 0.3.0 can't send them, and nothing replays them.

    Additive only; the tables stay for the 0.2.1 rollback. Safe to run twice.
    """
    draft = apps.get_model("petkit", "ActionDraft")
    draft.objects.filter(state="draft").update(state="cancelled", message=CANCELLED)
    draft.objects.filter(state__in=("checking", "sending")).update(state="uncertain", message=UNCERTAIN)


class Migration(migrations.Migration):
    dependencies = [("petkit", "0002_devicegate_last_portions")]
    operations = [migrations.RunPython(close_drafts, migrations.RunPython.noop)]
