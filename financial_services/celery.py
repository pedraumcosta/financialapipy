import os

from celery import Celery
from celery.signals import worker_process_init

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'financial_services.settings')

app = Celery('financial_services')
# Every setting named CELERY_* in the Django settings.
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


@worker_process_init.connect
def configure_telemetry(**kwargs):
    # Once per worker process, after it forks: exporters start threads, and threads do not survive a fork.
    from financial_services import telemetry

    telemetry.configure_from_environment()
