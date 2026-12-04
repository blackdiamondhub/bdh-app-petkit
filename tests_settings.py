from pathlib import Path

import bdh_sdk

SECRET_KEY = "local-tests-only"
DEBUG = False
ALLOWED_HOSTS = ["testserver", "localhost"]
ROOT_URLCONF = "petkit.urls"
INSTALLED_APPS = ["django.contrib.staticfiles", "petkit"]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
MIDDLEWARE = ["django.contrib.sessions.middleware.SessionMiddleware", "django.middleware.csrf.CsrfViewMiddleware"]
SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
TIME_ZONE = "America/Los_Angeles"
STATIC_URL = "/static/"
# bdh/hold.js and hold.css, as the runtime serves them.
STATICFILES_DIRS = [Path(bdh_sdk.__file__).parent / "runtime" / "static"]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "APP_DIRS": True,
    "DIRS": [Path(bdh_sdk.__file__).parent / "runtime" / "templates"],
    "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
}]
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
