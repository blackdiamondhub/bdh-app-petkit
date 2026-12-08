from django.apps import AppConfig


class HubAppConfig(AppConfig):
    name = "petkit"
    verbose_name = "PetKit"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Polls PetKit only inside this app's container (BDH_APP_ID), never in tests.
        from .connector.worker import start

        start()
