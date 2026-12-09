from django.core.management.base import BaseCommand

from accounts.idempotency import purge_expired_keys


class Command(BaseCommand):
    help = 'Delete idempotency keys that are past the 48-hour replay window.'

    def handle(self, *args, **options):
        self.stdout.write(f'Deleted {purge_expired_keys()} expired keys.')
