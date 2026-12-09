from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeBoundary, RangeOperators
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models
from django.db.models import F, Func, Q
from django.db.models.functions import Upper

validate_currency_code = RegexValidator(r'^[A-Z]{3}\Z', 'Enter a three-letter currency code, such as USD.')


class AccountType(models.TextChoices):
    ASSET = 'asset'
    LIABILITY = 'liability'
    EQUITY = 'equity'
    REVENUE = 'revenue'
    EXPENSE = 'expense'


# A debit raises the balance of these account types; a credit raises the rest.
DEBIT_NORMAL = frozenset({AccountType.ASSET, AccountType.EXPENSE})


class Entity(models.Model):
    """
    One set of books: a company, a subsidiary, a branch. Every account
    belongs to one entity, and a journal entry balances within each entity
    it touches. Entities form a tree for consolidation.
    """

    code = models.CharField(max_length=16, unique=True)
    name = models.CharField(max_length=255)
    # The currency the entity keeps its books in.
    base_currency = models.CharField(max_length=3, default='USD', validators=[validate_currency_code])
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='children')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'entity'
        permissions = [
            ('manage_entities', 'Can create entities and move money between them'),
        ]
        constraints = [
            models.CheckConstraint(condition=~Q(parent=F('id')), name='entity_is_not_its_own_parent'),
        ]


MAIN_ENTITY_CODE = 'MAIN'


def default_entity():
    """The entity an account belongs to when none is named: the first set of books, created on demand."""
    entity, _ = Entity.objects.get_or_create(code=MAIN_ENTITY_CODE, defaults={'name': 'Main entity'})
    return entity


def default_entity_id():
    return default_entity().pk


class AccountManager(models.Manager):
    def find_by_name(self, name):
        return self.filter(name=name)


class Account(models.Model):
    """
    One account in the chart of accounts.

    balance_minor is a cache: the truth is the account's journal lines, and
    only accounts.ledger changes this column, in the transaction that inserts
    the lines. It is stated on the account's normal side: debits less credits
    for an asset or an expense, credits less debits for the rest. Only an
    equity account may go below zero (a deficit).
    """

    entity = models.ForeignKey(Entity, on_delete=models.PROTECT, related_name='accounts', default=default_entity_id)
    # Optional, and unique within the entity. PostgreSQL's unique indexes
    # allow any number of NULLs.
    code = models.CharField(max_length=32, null=True, blank=True)  # noqa: DJ001  (NULL means no code; '' would collide)
    # Set on an intercompany account: the entity on the other side. Its
    # balance is what that entity owes this one, and is negative when this
    # one owes. Removed when the two are consolidated.
    counterparty = models.ForeignKey(Entity, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    name = models.CharField(max_length=255)
    type = models.CharField(max_length=9, choices=AccountType.choices, default=AccountType.ASSET)
    balance_minor = models.BigIntegerField(default=0, validators=[MinValueValidator(0)])
    # How far below zero the balance may go. Zero for most accounts; a bank
    # account with an agreed overdraft has the size of the facility here.
    overdraft_limit_minor = models.BigIntegerField(default=0, validators=[MinValueValidator(0)])
    currency = models.CharField(max_length=3, default='USD', validators=[validate_currency_code])
    # When set, the balance is not kept on this row: it is the sum of the
    # account's lines whenever it is asked for, and balance_minor stays at
    # zero. A posting then takes no lock on the row, so an account that is
    # one side of most entries does not make every posting wait for the
    # previous one. The price: the ledger cannot refuse to take such an
    # account below zero, so it is not offered for assets and liabilities.
    balance_derived = models.BooleanField(default=False)
    # When set, only the users listed in AccountAccess may post to it.
    restricted = models.BooleanField(default=False)
    # Set when the account is retired. A closed account keeps its history and
    # takes no new lines; the database refuses them.
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AccountManager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(balance_minor__gte=-F('overdraft_limit_minor'))
                | Q(type=AccountType.EQUITY)
                | Q(counterparty__isnull=False),
                name='account_balance_within_overdraft_limit',
            ),
            models.CheckConstraint(
                condition=Q(overdraft_limit_minor__gte=0), name='account_overdraft_limit_not_negative'
            ),
            models.UniqueConstraint(fields=['entity', 'code'], name='account_code_unique_per_entity'),
            models.CheckConstraint(
                condition=Q(type__in=AccountType.values),
                name='account_type_known',
            ),
        ]

    @property
    def is_debit_normal(self):
        return self.type in DEBIT_NORMAL

    @property
    def may_go_negative(self):
        return self.type == AccountType.EQUITY or self.counterparty_id is not None


class JournalEntry(models.Model):
    """
    One posted, balanced set of journal lines. Rows are never updated or
    deleted (a trigger refuses both); a mistake is corrected by posting
    another entry that reverses this one.
    """

    entry_date = models.DateField()
    posted_at = models.DateTimeField(auto_now_add=True)
    memo = models.TextField()
    # One-to-one, so the database lets an entry be reversed at most once.
    reverses = models.OneToOneField(
        'self',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='reversed_by',
    )
    # The transaction that posted the entry. A trigger lets lines be inserted
    # only by that transaction, which closes the entry when it commits.
    # Who posted it. NULL on entries made by a migration or by code that
    # runs for no user. PROTECT, not SET_NULL: clearing it would be an UPDATE
    # of a posted entry, which the journal refuses.
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='+',
    )
    # Who drafted it, when it was posted by an approval. NULL on an entry
    # that was posted directly.
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='+',
    )
    posted_txid = models.BigIntegerField(
        db_default=Func(function='txid_current', output_field=models.BigIntegerField()),
        editable=False,
    )

    class Meta:
        db_table = 'journal_entry'
        permissions = [
            ('post_entries', 'Can open accounts, post entries and transfers, and import bank feeds'),
            ('reverse_entries', 'Can reverse a posted entry'),
        ]
        indexes = [
            # Substring search on the memo. A B-tree cannot serve a pattern
            # that starts with a wildcard; trigrams can. The index is on
            # UPPER(memo) because that is what the ORM's icontains compares:
            # UPPER(memo) LIKE UPPER('%rent%'). An index on memo itself is
            # never used by that query (a test reads the plan to check).
            GinIndex(OpClass(Upper('memo'), name='gin_trgm_ops'), name='journal_entry_memo_trgm'),
            models.Index(name='journal_entry_date', fields=['entry_date']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~Q(reverses=F('id')),
                name='journal_entry_does_not_reverse_itself',
            ),
        ]


class JournalLine(models.Model):
    """
    One side of an entry on one account: a debit or a credit, never both.
    """

    entry = models.ForeignKey(JournalEntry, on_delete=models.PROTECT, related_name='lines')
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='lines')
    # The amount in the account's own currency.
    debit_minor = models.BigIntegerField(default=0)
    credit_minor = models.BigIntegerField(default=0)
    currency = models.CharField(max_length=3)
    # The same amount in the base currency of the account's entity, which is
    # the currency the entity's books balance in. NULL means "the same as
    # the amount above": true of every line on an account kept in the base
    # currency, which is most lines. A revaluation line has a base amount
    # and no amount in the account's currency.
    debit_base = models.BigIntegerField(null=True, blank=True)
    credit_base = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = 'journal_line'
        constraints = [
            models.CheckConstraint(
                condition=Q(debit_minor__gte=0) & Q(credit_minor__gte=0),
                name='journal_line_amounts_non_negative',
            ),
            models.CheckConstraint(
                # Spelled out with IS NOT NULL: a comparison with NULL is
                # unknown, and a CHECK lets unknown through.
                condition=Q(debit_base__isnull=True, credit_base__isnull=True)
                | Q(debit_base__isnull=False, credit_base__isnull=False, debit_base__gte=0, credit_base__gte=0),
                name='journal_line_base_both_or_neither',
            ),
            # A CHECK sees one row. That an entry's debits equal its credits
            # is a rule about a group of rows; a constraint trigger holds it.
            # A line is a debit or a credit: with no base amounts, exactly one
            # of the two amounts is above zero; with them, one side is zero
            # in both currencies and the other is above zero in at least one.
            models.CheckConstraint(
                condition=(
                    Q(debit_base__isnull=True)
                    & (Q(debit_minor__gt=0, credit_minor=0) | Q(debit_minor=0, credit_minor__gt=0))
                )
                | (
                    Q(debit_base__isnull=False)
                    & (
                        (Q(credit_minor=0, credit_base=0) & (Q(debit_minor__gt=0) | Q(debit_base__gt=0)))
                        | (Q(debit_minor=0, debit_base=0) & (Q(credit_minor__gt=0) | Q(credit_base__gt=0)))
                    )
                ),
                name='journal_line_has_exactly_one_side',
            ),
        ]


class Transfer(models.Model):
    """
    The business record of one transfer: who paid whom, how much and when.
    The money itself moves in the journal entry it owns.
    """

    from_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='outgoing_transfers')
    to_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='incoming_transfers')
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)
    # NULL only on transfers made before the ledger existed; their effect is
    # inside the opening-balance entries.
    entry = models.OneToOneField(
        JournalEntry,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='transfer',
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(amount_minor__gt=0),
                name='transfer_amount_minor_positive',
            ),
            models.CheckConstraint(
                condition=~Q(from_account=F('to_account')),
                name='transfer_accounts_differ',
            ),
        ]


class BankTransaction(models.Model):
    """
    One line of a bank feed for one bank account, as the bank reported it.
    The pair (bank account, the bank's own id) is unique, so a feed that is
    delivered twice is stored once.
    """

    bank_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='bank_transactions')
    external_id = models.CharField(max_length=255)
    posted_on = models.DateField()
    # Signed: positive is money in, negative is money out.
    amount_minor = models.BigIntegerField()
    description = models.TextField(blank=True)
    # True when the feed gave no id for the line and one was derived from its content.
    generated_id = models.BooleanField(default=False)
    # Set when the bank later sent the same id with different content. The
    # earlier content is in BankTransactionRevision.
    corrected_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'bank_transaction'
        constraints = [
            models.UniqueConstraint(
                fields=['bank_account', 'external_id'],
                name='bank_transaction_unique_per_account',
            ),
            models.CheckConstraint(
                condition=~Q(amount_minor=0),
                name='bank_transaction_amount_not_zero',
            ),
        ]


class IdempotencyKey(models.Model):
    """
    The stored outcome of one request that carried an Idempotency-Key header.
    It is written in the transaction that did the work, so the key exists if
    and only if the work was committed.
    """

    # A key belongs to the user who sent it: two users may use the same key,
    # and neither can replay the other's response.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    key = models.CharField(max_length=255)
    # SHA-256 of the method, the path and the body: the same key with a
    # different request is a client error, not a replay.
    request_fingerprint = models.CharField(max_length=64)
    response_status = models.PositiveSmallIntegerField()
    response_body = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'idempotency_key'
        constraints = [
            models.UniqueConstraint(fields=['user', 'key'], name='idempotency_key_unique_per_user'),
        ]


class DateRange(Func):
    function = 'daterange'
    output_field = DateRangeField()


class AccountingPeriod(models.Model):
    """
    A span of dates that is either open or closed. No entry can be posted
    with a date inside a closed period: the service refuses it and so does a
    trigger. Dates that belong to no period are open.
    """

    name = models.CharField(max_length=64)
    start_date = models.DateField()
    end_date = models.DateField()
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='+',
    )
    # The entry that moved the period's revenue and expenses to retained
    # earnings, when the close was asked to do that.
    closing_entry = models.OneToOneField(
        JournalEntry,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='closes_period',
    )

    class Meta:
        db_table = 'accounting_period'
        permissions = [
            ('close_periods', 'Can create, close and reopen accounting periods'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__gte=F('start_date')),
                name='accounting_period_ends_after_it_starts',
            ),
            # Two periods never share a day. A unique constraint compares
            # values for equality; this compares ranges for overlap.
            ExclusionConstraint(
                name='accounting_period_no_overlap',
                expressions=[
                    (
                        DateRange(
                            'start_date',
                            'end_date',
                            RangeBoundary(inclusive_lower=True, inclusive_upper=True),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]

    @property
    def is_closed(self):
        return self.closed_at is not None


class PeriodEvent(models.Model):
    """The history of a period: each close and each reopening, by whom and when."""

    class Action(models.TextChoices):
        CLOSED = 'closed'
        REOPENED = 'reopened'

    period = models.ForeignKey(AccountingPeriod, on_delete=models.CASCADE, related_name='events')
    action = models.CharField(max_length=8, choices=Action.choices)
    by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='+',
    )
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'accounting_period_event'


class AccountAccess(models.Model):
    """One user who may post to one restricted account."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='access')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')

    class Meta:
        db_table = 'account_access'
        permissions = [
            ('manage_account_access', 'Can restrict accounts and choose who may post to them'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['account', 'user'], name='account_access_unique'),
        ]


class DraftEntry(models.Model):
    """
    An entry that someone prepared and that is not in the journal. It moves
    no money and appears in no balance. Approving it posts a journal entry;
    the approval is the posting event. Unlike the journal, a draft's row is
    updated, once, when it is decided.
    """

    class Status(models.TextChoices):
        PENDING = 'pending'
        APPROVED = 'approved'
        REJECTED = 'rejected'
        WITHDRAWN = 'withdrawn'

    memo = models.TextField()
    entry_date = models.DateField()
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    prepared_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    prepared_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='+',
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True)
    # The journal entry the approval posted.
    entry = models.OneToOneField(
        JournalEntry,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='draft',
    )

    class Meta:
        db_table = 'draft_entry'
        permissions = [
            ('prepare_entries', 'Can prepare draft entries for approval'),
            ('approve_entries', 'Can approve or reject draft entries prepared by others'),
        ]
        constraints = [
            # Approved exactly when it has an entry; decided exactly when someone decided.
            models.CheckConstraint(
                condition=Q(status='approved', entry__isnull=False) | (~Q(status='approved') & Q(entry__isnull=True)),
                name='draft_entry_approved_has_an_entry',
            ),
            models.CheckConstraint(
                condition=Q(status='pending', decided_at__isnull=True)
                | (~Q(status='pending') & Q(decided_at__isnull=False)),
                name='draft_entry_decided_has_a_time',
            ),
            # The person who prepared it is not the person who approved it.
            models.CheckConstraint(
                condition=~Q(status='approved') | ~Q(decided_by=F('prepared_by')),
                name='draft_entry_not_approved_by_its_preparer',
            ),
        ]
        indexes = [
            # The approver's queue: pending drafts, oldest first.
            models.Index(fields=['id'], name='draft_entry_pending', condition=Q(status='pending')),
        ]


class DraftLine(models.Model):
    draft = models.ForeignKey(DraftEntry, on_delete=models.CASCADE, related_name='lines')
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='+')
    debit_minor = models.BigIntegerField(default=0)
    credit_minor = models.BigIntegerField(default=0)

    class Meta:
        db_table = 'draft_line'
        constraints = [
            models.CheckConstraint(
                condition=Q(debit_minor__gt=0, credit_minor=0) | Q(debit_minor=0, credit_minor__gt=0),
                name='draft_line_has_exactly_one_side',
            ),
        ]


class BankTransactionRevision(models.Model):
    """What a bank line said before the bank corrected it."""

    bank_transaction = models.ForeignKey(BankTransaction, on_delete=models.CASCADE, related_name='revisions')
    posted_on = models.DateField()
    amount_minor = models.BigIntegerField()
    description = models.TextField(blank=True)
    replaced_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'bank_transaction_revision'


class BankMatch(models.Model):
    """
    The statement that some bank lines and some journal entries are the same
    money: one to one, one to many, or many to many, as long as the amounts
    agree. The matcher only suggests; a person confirms or rejects.
    """

    class Status(models.TextChoices):
        SUGGESTED = 'suggested'
        CONFIRMED = 'confirmed'
        REJECTED = 'rejected'

    class Rule(models.TextChoices):
        EXACT = 'exact'  # one bank line, one entry, same amount
        SUM = 'sum'  # one bank line, several entries that add up to it
        MANUAL = 'manual'  # chosen by a person
        POSTED = 'posted'  # the entry was posted from the bank line

    bank_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='bank_matches')
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.SUGGESTED)
    rule = models.CharField(max_length=6, choices=Rule.choices)
    # Identifies the set of lines and entries, so that a rejected suggestion is not made again.
    signature = models.CharField(max_length=64)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+'
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+'
    )
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'bank_match'
        permissions = [
            ('reconcile', 'Can confirm, reject and create bank matches'),
        ]
        indexes = [
            models.Index(fields=['bank_account', 'status'], name='bank_match_account_status'),
            models.Index(fields=['signature'], name='bank_match_signature'),
        ]


class BankMatchItem(models.Model):
    """
    One member of a match: a bank line or a journal entry. While the match
    is suggested or confirmed the item is active, and a bank line, or an
    entry on a given bank account, is in at most one active match. An entry
    that moves money between two bank accounts can be matched once on each.
    """

    match = models.ForeignKey(BankMatch, on_delete=models.CASCADE, related_name='items')
    bank_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='+')
    bank_transaction = models.ForeignKey(
        BankTransaction, null=True, blank=True, on_delete=models.PROTECT, related_name='match_items'
    )
    entry = models.ForeignKey(JournalEntry, null=True, blank=True, on_delete=models.PROTECT, related_name='match_items')
    active = models.BooleanField(default=True)

    class Meta:
        db_table = 'bank_match_item'
        constraints = [
            models.CheckConstraint(
                condition=Q(bank_transaction__isnull=False, entry__isnull=True)
                | Q(bank_transaction__isnull=True, entry__isnull=False),
                name='bank_match_item_is_a_line_or_an_entry',
            ),
            models.UniqueConstraint(
                fields=['bank_transaction'],
                condition=Q(active=True, bank_transaction__isnull=False),
                name='bank_line_in_one_active_match',
            ),
            models.UniqueConstraint(
                fields=['bank_account', 'entry'],
                condition=Q(active=True, entry__isnull=False),
                name='entry_in_one_active_match_per_bank_account',
            ),
        ]


class FailedTask(models.Model):
    """
    A background task that failed after all its retries: the dead-letter
    list. Nothing is lost silently; `manage.py retry_failed_tasks` sends
    them again.
    """

    name = models.CharField(max_length=255)
    args = models.JSONField(default=list)
    error = models.TextField()
    failed_at = models.DateTimeField(auto_now_add=True)
    retried_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'failed_task'


class Party(models.Model):
    """Someone the organisation invoices (a customer) or is billed by (a vendor)."""

    class Kind(models.TextChoices):
        CUSTOMER = 'customer'
        VENDOR = 'vendor'

    kind = models.CharField(max_length=8, choices=Kind.choices)
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'party'


class DocumentSequence(models.Model):
    """
    The next number for a kind of document. The row is locked while a number
    is taken and the number is used in the same transaction, so numbers have
    no gaps: a transaction that rolls back gives its number back. A database
    sequence would be faster and would leave a gap on every rollback.
    """

    name = models.CharField(max_length=32, unique=True)
    next_number = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = 'document_sequence'


class Invoice(models.Model):
    """
    A receivable (an invoice sent to a customer) or a payable (a bill from a
    vendor). A draft has no effect on the books. Issuing it posts one entry
    against the control account, and from then on its amount does not change:
    it is paid, or voided by a reversing entry.
    """

    class Kind(models.TextChoices):
        RECEIVABLE = 'receivable'
        PAYABLE = 'payable'

    class Status(models.TextChoices):
        DRAFT = 'draft'
        OPEN = 'open'
        PAID = 'paid'
        VOID = 'void'

    entity = models.ForeignKey(Entity, on_delete=models.PROTECT, related_name='invoices', default=default_entity_id)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name='invoices')
    status = models.CharField(max_length=5, choices=Status.choices, default=Status.DRAFT)
    # Assigned when a receivable is issued, without gaps. A bill has none.
    number = models.PositiveIntegerField(null=True, blank=True)
    # The vendor's own number on a bill, or a purchase-order number on an invoice.
    reference = models.CharField(max_length=64, blank=True)
    issued_on = models.DateField(null=True, blank=True)
    due_on = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=3, default='USD', validators=[validate_currency_code])
    total_minor = models.BigIntegerField(default=0)
    # A cache of the payments applied, kept under the row lock that applying one takes.
    paid_minor = models.BigIntegerField(default=0)
    entry = models.OneToOneField(JournalEntry, null=True, blank=True, on_delete=models.PROTECT, related_name='invoice')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'invoice'
        constraints = [
            models.UniqueConstraint(
                fields=['entity', 'kind', 'number'],
                condition=Q(number__isnull=False),
                name='invoice_number_unique_per_entity_and_kind',
            ),
            models.CheckConstraint(
                condition=Q(paid_minor__gte=0) & Q(paid_minor__lte=F('total_minor')),
                name='invoice_not_paid_more_than_its_total',
            ),
            # Only a draft may lack a date, a due date or an entry.
            models.CheckConstraint(
                condition=Q(status='draft') | Q(issued_on__isnull=False, due_on__isnull=False, entry__isnull=False),
                name='invoice_issued_is_complete',
            ),
            models.CheckConstraint(
                condition=~Q(status='paid') | Q(paid_minor=F('total_minor')),
                name='invoice_paid_means_paid_in_full',
            ),
        ]
        indexes = [
            # What aging and the collections list read: open documents by due date.
            models.Index(fields=['kind', 'due_on'], name='invoice_open_by_due', condition=Q(status='open')),
        ]

    @property
    def outstanding_minor(self):
        return self.total_minor - self.paid_minor


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='lines')
    description = models.CharField(max_length=255)
    # A revenue account on an invoice; an expense or asset account on a bill.
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='+')
    amount_minor = models.BigIntegerField()

    class Meta:
        db_table = 'invoice_line'
        constraints = [
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name='invoice_line_amount_positive'),
        ]


class Payment(models.Model):
    """
    Money received from a customer or paid to a vendor, through a bank
    account, applied in full to one or more open invoices or bills.
    """

    kind = models.CharField(max_length=10, choices=Invoice.Kind.choices)
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name='payments')
    bank_account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name='+')
    paid_on = models.DateField()
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    entry = models.OneToOneField(JournalEntry, on_delete=models.PROTECT, related_name='payment')
    voided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'payment'
        constraints = [
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name='payment_amount_positive'),
        ]


class PaymentApplication(models.Model):
    """How much of a payment went to one invoice."""

    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name='applications')
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name='applications')
    amount_minor = models.BigIntegerField()

    class Meta:
        db_table = 'payment_application'
        constraints = [
            models.CheckConstraint(condition=Q(amount_minor__gt=0), name='payment_application_amount_positive'),
            models.UniqueConstraint(fields=['payment', 'invoice'], name='payment_applied_to_an_invoice_once'),
        ]


class Currency(models.Model):
    """
    A currency whose minor unit is not a hundredth: the yen has none, the
    Bahraini dinar has a thousandth. A currency with no row here has two
    decimal places, or what accounts.rates knows about it from ISO 4217.
    """

    code = models.CharField(max_length=3, primary_key=True, validators=[validate_currency_code])
    name = models.CharField(max_length=64, blank=True)
    # Decimal places of the minor unit: amount_minor = amount * 10 ** exponent.
    exponent = models.PositiveSmallIntegerField(default=2)

    class Meta:
        db_table = 'currency'
        constraints = [
            models.CheckConstraint(condition=Q(exponent__lte=6), name='currency_exponent_at_most_six'),
        ]


class ExchangeRate(models.Model):
    """One major unit of `from_currency` is worth `rate` major units of `to_currency`, from `as_of` on."""

    from_currency = models.CharField(max_length=3, validators=[validate_currency_code])
    to_currency = models.CharField(max_length=3, validators=[validate_currency_code])
    as_of = models.DateField()
    rate = models.DecimalField(max_digits=24, decimal_places=12)

    class Meta:
        db_table = 'exchange_rate'
        constraints = [
            models.UniqueConstraint(fields=['from_currency', 'to_currency', 'as_of'], name='exchange_rate_unique'),
            models.CheckConstraint(condition=Q(rate__gt=0), name='exchange_rate_positive'),
            models.CheckConstraint(
                condition=~Q(from_currency=F('to_currency')), name='exchange_rate_between_two_currencies'
            ),
        ]
