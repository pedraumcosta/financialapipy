"""
Receivables and payables: invoices to customers and bills from vendors,
and the payments applied to them.

The journal knows one number per currency: the balance of the control
account (accounts receivable, accounts payable). This module is the
subledger that says who that money is owed by or to, document by document.
The two must agree: the control balance equals the outstanding amount of
every open document. Only this module posts to the control accounts, which
are restricted to keep it so, and `tie_out` checks it.
"""

import datetime

from django.db import transaction
from django.db.models import Case, F, IntegerField, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts import ledger
from accounts.errors import (
    AccountNotFound,
    InvalidInvoice,
    InvalidPayment,
    InvoiceHasPayments,
    InvoiceNotDraft,
    InvoiceNotFound,
    InvoiceNotOpen,
    NotABankAccount,
    PartyNotFound,
    PaymentAlreadyVoided,
    PaymentExceedsInvoice,
    PaymentNotFound,
)
from accounts.models import (
    Account,
    AccountType,
    DocumentSequence,
    Invoice,
    InvoiceLine,
    Party,
    Payment,
    PaymentApplication,
)

RECEIVABLE, PAYABLE = Invoice.Kind.RECEIVABLE, Invoice.Kind.PAYABLE
PARTY_KIND = {RECEIVABLE: Party.Kind.CUSTOMER, PAYABLE: Party.Kind.VENDOR}
# What a line of each kind of document may be posted to.
LINE_ACCOUNT_TYPES = {
    RECEIVABLE: {AccountType.REVENUE},
    PAYABLE: {AccountType.EXPENSE, AccountType.ASSET},
}
DEFAULT_TERMS = datetime.timedelta(days=30)
AGING_BUCKETS = ('current', 'days_1_30', 'days_31_60', 'days_61_90', 'days_over_90')


def control_account(kind, entity_id, currency):
    """Accounts receivable or accounts payable of an entity for a currency, created on first use."""
    code, name, account_type = {
        RECEIVABLE: (f'AR-{currency}', f'Accounts receivable ({currency})', AccountType.ASSET),
        PAYABLE: (f'AP-{currency}', f'Accounts payable ({currency})', AccountType.LIABILITY),
    }[kind]
    account, _ = Account.objects.get_or_create(
        entity_id=entity_id,
        code=code,
        # Restricted, with nobody listed: no user posts to it by hand.
        defaults={'name': name, 'type': account_type, 'currency': currency, 'restricted': True},
    )
    return account


def next_number(name):
    """Take the next number of a sequence. The row stays locked until the transaction ends."""
    DocumentSequence.objects.get_or_create(name=name)
    sequence = DocumentSequence.objects.select_for_update().get(name=name)
    number = sequence.next_number
    sequence.next_number = number + 1
    sequence.save(update_fields=['next_number'])
    return number


# Documents


def create_invoice(kind, party_id, lines, currency='USD', reference='', issued_on=None, due_on=None):
    """A draft invoice or bill. It posts nothing."""
    try:
        party = Party.objects.get(pk=party_id)
    except Party.DoesNotExist:
        raise PartyNotFound(party_id)
    if party.kind != PARTY_KIND[kind]:
        raise InvalidInvoice(f'A {kind} is for a {PARTY_KIND[kind]}; party {party.pk} is a {party.kind}.')
    if not lines:
        raise InvalidInvoice('A document needs at least one line.')
    accounts = Account.objects.in_bulk({line['account'] for line in lines})
    entities = {account.entity_id for account in accounts.values()}
    if len(entities) > 1:
        raise InvalidInvoice('The lines of a document belong to one entity.')
    for line in lines:
        account = accounts.get(line['account'])
        if account is None:
            raise AccountNotFound(line['account'])
        if account.type not in LINE_ACCOUNT_TYPES[kind]:
            allowed = ' or '.join(sorted(LINE_ACCOUNT_TYPES[kind]))
            raise InvalidInvoice(f'A line of a {kind} goes to an {allowed} account; {account.pk} is {account.type}.')
        if account.currency != currency:
            raise InvalidInvoice(f'Account {account.pk} is in {account.currency}; the document is in {currency}.')
        if not ledger.is_amount(line['amount_minor']) or line['amount_minor'] == 0:
            raise InvalidInvoice('amount_minor must be a positive integer.')
    if issued_on and due_on and due_on < issued_on:
        raise InvalidInvoice('due_on is before issued_on.')

    with transaction.atomic():
        invoice = Invoice.objects.create(
            entity_id=entities.pop(),
            kind=kind,
            party=party,
            currency=currency,
            reference=reference,
            issued_on=issued_on,
            due_on=due_on,
            total_minor=sum(line['amount_minor'] for line in lines),
        )
        InvoiceLine.objects.bulk_create(
            InvoiceLine(
                invoice=invoice,
                description=line['description'],
                account_id=line['account'],
                amount_minor=line['amount_minor'],
            )
            for line in lines
        )
    return invoice


def locked_invoice(invoice_id):
    try:
        return Invoice.objects.select_for_update().get(pk=invoice_id)
    except Invoice.DoesNotExist:
        raise InvoiceNotFound(invoice_id)


def issue_invoice(invoice_id, user=None):
    """
    Make the document real: date it, number it if it is ours to number, and
    post its entry. A receivable debits accounts receivable and credits each
    line's revenue account; a payable debits each line's account and credits
    accounts payable.
    """
    with transaction.atomic():
        invoice = locked_invoice(invoice_id)
        if invoice.status != Invoice.Status.DRAFT:
            raise InvoiceNotDraft(f'Invoice {invoice_id} is already {invoice.status}.')
        invoice.issued_on = invoice.issued_on or timezone.localdate()
        invoice.due_on = invoice.due_on or invoice.issued_on + DEFAULT_TERMS
        control = control_account(invoice.kind, invoice.entity_id, invoice.currency)
        lines = list(invoice.lines.order_by('pk'))
        if invoice.kind == RECEIVABLE:
            # Each entity numbers its own invoices.
            invoice.number = next_number(f'invoice:{invoice.entity_id}')
            entry_lines = [ledger.debit(control.pk, invoice.total_minor)]
            entry_lines += [ledger.credit(line.account_id, line.amount_minor) for line in lines]
            memo = f'Invoice {invoice.number} to {invoice.party.name}'
        else:
            entry_lines = [ledger.debit(line.account_id, line.amount_minor) for line in lines]
            entry_lines.append(ledger.credit(control.pk, invoice.total_minor))
            memo = f'Bill {invoice.reference or invoice.pk} from {invoice.party.name}'
        invoice.entry = ledger.post_entry(
            entry_lines,
            memo=memo,
            entry_date=invoice.issued_on,
            posted_by=user,
            # The control account is closed to users; this module is how it is posted to.
            enforce_access=False,
        )
        invoice.status = Invoice.Status.OPEN
        invoice.save(update_fields=['status', 'number', 'issued_on', 'due_on', 'entry'])
        return invoice


def void_invoice(invoice_id, user=None, entry_date=None):
    """
    Cancel an issued document that has no payment applied, by reversing its
    entry. The reversal is dated today unless told otherwise; the document
    keeps its number.
    """
    with transaction.atomic():
        invoice = locked_invoice(invoice_id)
        if invoice.status not in (Invoice.Status.OPEN, Invoice.Status.PAID):
            raise InvoiceNotOpen(f'Invoice {invoice_id} is {invoice.status}.')
        if invoice.paid_minor:
            raise InvoiceHasPayments(f'Invoice {invoice_id} has payments applied; void those first.')
        ledger.reverse_entry(
            invoice.entry_id,
            memo=f'Void of {invoice.entry.memo}',
            posted_by=user,
            entry_date=entry_date,
            enforce_access=False,
        )
        invoice.status = Invoice.Status.VOID
        invoice.save(update_fields=['status'])
        return invoice


# Payments


def record_payment(kind, party_id, bank_account_id, amount_minor, applications, paid_on=None, user=None):
    """
    Record money received from a customer (kind receivable) or paid to a
    vendor (payable), and apply all of it to open documents of that party.

    `applications` is a list of {'invoice': id, 'amount_minor': n} that adds
    up to the payment. The documents are locked, in id order, before their
    outstanding amounts are read, so two payments for one invoice cannot
    both be applied in full.
    """
    if not ledger.is_amount(amount_minor) or amount_minor == 0:
        raise InvalidPayment('amount_minor must be a positive integer.')
    if not applications:
        raise InvalidPayment('A payment is applied to at least one document.')
    wanted = {}
    for application in applications:
        if not ledger.is_amount(application['amount_minor']) or application['amount_minor'] == 0:
            raise InvalidPayment('Each applied amount must be a positive integer.')
        if application['invoice'] in wanted:
            raise InvalidPayment(f'Invoice {application["invoice"]} is listed twice.')
        wanted[application['invoice']] = application['amount_minor']
    if sum(wanted.values()) != amount_minor:
        raise InvalidPayment(f'The applied amounts total {sum(wanted.values())}; the payment is {amount_minor}.')

    with transaction.atomic():
        try:
            bank = Account.objects.get(pk=bank_account_id)
        except Account.DoesNotExist:
            raise AccountNotFound(bank_account_id)
        if bank.type != AccountType.ASSET:
            raise NotABankAccount(f'Account {bank.pk} is a {bank.type} account.')
        invoices = {
            invoice.pk: invoice for invoice in Invoice.objects.select_for_update().filter(pk__in=wanted).order_by('pk')
        }
        for invoice_id, applied in wanted.items():
            invoice = invoices.get(invoice_id)
            if invoice is None:
                raise InvoiceNotFound(invoice_id)
            if invoice.kind != kind or invoice.party_id != party_id:
                raise InvalidPayment(f'Invoice {invoice_id} is not a {kind} of party {party_id}.')
            if invoice.status != Invoice.Status.OPEN:
                raise InvoiceNotOpen(f'Invoice {invoice_id} is {invoice.status}.')
            if invoice.entity_id != bank.entity_id:
                raise InvalidPayment(f'Invoice {invoice_id} and the bank account belong to different entities.')
            if invoice.currency != bank.currency:
                raise InvalidPayment(
                    f'Invoice {invoice_id} is in {invoice.currency}; the bank account is in {bank.currency}.'
                )
            if applied > invoice.outstanding_minor:
                raise PaymentExceedsInvoice(
                    f'Invoice {invoice_id} has {invoice.outstanding_minor} outstanding; {applied} was applied.'
                )

        control = control_account(kind, bank.entity_id, bank.currency)
        party = Party.objects.get(pk=party_id)
        if kind == RECEIVABLE:
            lines = [ledger.debit(bank.pk, amount_minor), ledger.credit(control.pk, amount_minor)]
            memo = f'Payment from {party.name}'
        else:
            lines = [ledger.debit(control.pk, amount_minor), ledger.credit(bank.pk, amount_minor)]
            memo = f'Payment to {party.name}'
        paid_on = paid_on or timezone.localdate()
        entry = ledger.post_entry(lines, memo=memo, entry_date=paid_on, posted_by=user, enforce_access=False)
        payment = Payment.objects.create(
            kind=kind,
            party=party,
            bank_account=bank,
            paid_on=paid_on,
            amount_minor=amount_minor,
            currency=bank.currency,
            entry=entry,
        )
        PaymentApplication.objects.bulk_create(
            PaymentApplication(payment=payment, invoice_id=invoice_id, amount_minor=applied)
            for invoice_id, applied in wanted.items()
        )
        for invoice_id, applied in wanted.items():
            invoice = invoices[invoice_id]
            invoice.paid_minor += applied
            if invoice.paid_minor == invoice.total_minor:
                invoice.status = Invoice.Status.PAID
            invoice.save(update_fields=['paid_minor', 'status'])
        return payment


def void_payment(payment_id, user=None, entry_date=None):
    """Undo a payment: reverse its entry and reopen what it paid."""
    with transaction.atomic():
        try:
            payment = Payment.objects.select_for_update().get(pk=payment_id)
        except Payment.DoesNotExist:
            raise PaymentNotFound(payment_id)
        if payment.voided_at:
            raise PaymentAlreadyVoided(f'Payment {payment_id} is already voided.')
        applications = {a.invoice_id: a.amount_minor for a in payment.applications.all()}
        for invoice in Invoice.objects.select_for_update().filter(pk__in=applications).order_by('pk'):
            invoice.paid_minor -= applications[invoice.pk]
            invoice.status = Invoice.Status.OPEN
            invoice.save(update_fields=['paid_minor', 'status'])
        ledger.reverse_entry(
            payment.entry_id,
            memo=f'Void of {payment.entry.memo}',
            posted_by=user,
            entry_date=entry_date,
            enforce_access=False,
        )
        payment.voided_at = timezone.now()
        payment.save(update_fields=['voided_at'])
        return payment


# Reports


def outstanding_as_of(as_of):
    """total less what was applied by payments made on or before `as_of` and not since voided."""
    applied = Sum(
        'applications__amount_minor',
        filter=Q(applications__payment__paid_on__lte=as_of, applications__payment__voided_at__isnull=True),
    )
    return F('total_minor') - Coalesce(applied, 0)


def aging(kind, as_of=None):
    """
    What each party owes (or is owed), split by how long past due it is on
    `as_of`: not yet due, 1 to 30 days, 31 to 60, 61 to 90, over 90. One
    query: the buckets are conditional sums over the open documents.
    """
    as_of = as_of or timezone.localdate()
    documents = (
        Invoice.objects.filter(kind=kind, issued_on__lte=as_of)
        .exclude(status__in=[Invoice.Status.DRAFT, Invoice.Status.VOID])
        .annotate(outstanding=outstanding_as_of(as_of))
        .filter(outstanding__gt=0)
    )
    days = [as_of - datetime.timedelta(days=n) for n in (0, 30, 60, 90)]
    bucket = Case(
        When(due_on__gte=days[0], then=Value(0)),
        When(due_on__gte=days[1], then=Value(1)),
        When(due_on__gte=days[2], then=Value(2)),
        When(due_on__gte=days[3], then=Value(3)),
        default=Value(4),
        output_field=IntegerField(),
    )
    rows = (
        documents.annotate(bucket=bucket)
        .values('party_id', 'party__name', 'currency', 'bucket', 'outstanding')
        .order_by('party__name', 'party_id')
    )
    # The outstanding amount is itself an aggregate (over applications), so
    # the sum per bucket is done here, over rows already reduced to one per document.
    by_party: dict[tuple, dict] = {}
    for row in rows:
        key = (row['party_id'], row['currency'])
        party = by_party.setdefault(
            key,
            {'party': row['party_id'], 'name': row['party__name'], 'currency': row['currency'], 'total': 0}
            | dict.fromkeys(AGING_BUCKETS, 0),
        )
        party[AGING_BUCKETS[row['bucket']]] += row['outstanding']
        party['total'] += row['outstanding']
    return {'kind': kind, 'as_of': as_of, 'parties': list(by_party.values())}


def tie_out():
    """
    For each control account, its balance in the ledger next to the total
    outstanding on open documents. A difference means the subledger and the
    ledger disagree. Returns the rows that differ; empty when they agree.
    """
    differences = []
    for kind, prefix in ((RECEIVABLE, 'AR-'), (PAYABLE, 'AP-')):
        for account in Account.objects.filter(code__startswith=prefix):
            open_total = Invoice.objects.filter(
                kind=kind, entity_id=account.entity_id, currency=account.currency, status=Invoice.Status.OPEN
            ).aggregate(total=Coalesce(Sum(F('total_minor') - F('paid_minor')), 0))['total']
            in_ledger = ledger.balance_of(account)
            if open_total != in_ledger:
                differences.append({'account': account.code, 'ledger': in_ledger, 'subledger': open_total})
    return differences
