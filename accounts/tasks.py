import logging

from celery import Task, shared_task
from django.db import OperationalError

from accounts import bank
from accounts.models import FailedTask

logger = logging.getLogger(__name__)


class RecordedTask(Task):
    """
    A task that retries on a database error that may pass (a lock timeout, a
    dropped connection), waiting longer each time, and that is written to
    the failed_task table when it gives up or fails for any other reason.
    A failure is never only a line in a worker's log.
    """

    autoretry_for = (OperationalError,)
    max_retries = 5
    retry_backoff = True  # 1 s, 2 s, 4 s, ... between attempts
    retry_backoff_max = 60
    retry_jitter = True

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        logger.error('task %s%r failed for good: %r', self.name, tuple(args), exc)
        FailedTask.objects.create(name=self.name, args=list(args), error=repr(exc))


@shared_task(base=RecordedTask)
def match_bank_transactions(bank_account_id):
    # Safe to run twice or late: it only looks at lines that are still
    # unmatched, so a redelivered task finds nothing left to do.
    return bank.suggest_matches(bank_account_id)
