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

    # Optional. PostgreSQL's UNIQUE allows any number of NULLs.
    code = models.CharField(max_length=32, unique=True, null=True, blank=True)
    name = models.CharField(max_length=255)
    type = models.CharField(max_length=9, choices=AccountType.choices, default=AccountType.ASSET)
    balance_minor = models.BigIntegerField(default=0, validators=[MinValueValidator(0)])
    currency = models.CharField(max_length=3, default='USD', validators=[validate_currency_code])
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
                condition=Q(balance_minor__gte=0) | Q(type=AccountType.EQUITY),
                name='account_balance_minor_non_negative',
            ),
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
        return self.type == AccountType.EQUITY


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
    debit_minor = models.BigIntegerField(default=0)
    credit_minor = models.BigIntegerField(default=0)
    currency = models.CharField(max_length=3)

    class Meta:
        db_table = 'journal_line'
        constraints = [
            models.CheckConstraint(
                condition=Q(debit_minor__gte=0) & Q(credit_minor__gte=0),
                name='journal_line_amounts_non_negative',
            ),
            # A CHECK sees one row. That an entry's debits equal its credits
            # is a rule about a group of rows; a constraint trigger holds it.
            models.CheckConstraint(
                condition=Q(debit_minor__gt=0, credit_minor=0) | Q(debit_minor=0, credit_minor__gt=0),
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
