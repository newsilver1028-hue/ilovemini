import logging
import os
from django.conf import settings
from django.core.wsgi import get_wsgi_application
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
application = get_wsgi_application()

# Confirm the effective switch after Django has loaded the deployment settings.
logging.getLogger("gunicorn.error").info(
    "Mini Doctor approved case retrieval %s",
    "enabled" if settings.MINI_DOCTOR_CASES_ENABLED else "disabled",
)
