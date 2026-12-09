import os

from celery import Celery

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'financial_services.settings')

app = Celery('financial_services')
# Every setting named CELERY_* in the Django settings.
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()
