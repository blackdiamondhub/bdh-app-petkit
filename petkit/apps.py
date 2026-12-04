from django.apps import AppConfig


class HubAppConfig(AppConfig):
    name = "petkit"
    verbose_name = "PETKIT"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import worker
        if worker.should_start():
            worker.start()
