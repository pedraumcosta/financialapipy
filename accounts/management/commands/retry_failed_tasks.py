from celery import current_app
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.models import FailedTask


class Command(BaseCommand):
    help = 'Send again every background task that failed for good and has not been retried.'

    def handle(self, *args, **options):
        sent = 0
        for failed in FailedTask.objects.filter(retried_at__isnull=True).order_by('pk'):
            # Through the task object, not send_task(): this way a setup with
            # no broker runs it in process, as it runs every other task.
            current_app.tasks[failed.name].apply_async(args=failed.args)
            failed.retried_at = timezone.now()
            failed.save(update_fields=['retried_at'])
            sent += 1
        self.stdout.write(f'Sent {sent} failed tasks again.')
