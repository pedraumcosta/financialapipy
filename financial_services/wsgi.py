"""
WSGI config for financial_services project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'financial_services.settings')

application = get_wsgi_application()

# After Django is set up: tracing instruments it, and error reporting hooks into it.
from financial_services import telemetry  # noqa: E402

telemetry.configure_from_environment()
