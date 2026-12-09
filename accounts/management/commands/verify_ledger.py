from django.core.management.base import BaseCommand, CommandError

from accounts import ledger, receivables


class Command(BaseCommand):
    help = 'Check that every cached balance is the sum of its journal lines and that the journal balances.'

    def handle(self, *args, **options):
        problems = [
            f'account {account.pk}: balance_minor is {account.balance_minor}, '
            f'the lines give {ledger.balance_from_lines(account)}'
            for account in ledger.accounts_out_of_balance()
        ]
        for total in ledger.trial_balance()['totals']:
            if total['debit_minor'] != total['credit_minor']:
                problems.append(
                    f'{total["currency"]}: debits are {total["debit_minor"]}, credits are {total["credit_minor"]}'
                )
        for difference in receivables.tie_out():
            problems.append(
                f'{difference["account"]}: the ledger says {difference["ledger"]}, '
                f'open documents add up to {difference["subledger"]}'
            )
        if problems:
            raise CommandError('\n'.join(problems))
        self.stdout.write('The ledger is sound.')
