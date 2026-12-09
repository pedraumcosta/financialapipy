from rest_framework import serializers

from accounts import ledger
from accounts.models import (
    Account,
    AccountingPeriod,
    BankMatch,
    BankTransaction,
    Currency,
    DraftEntry,
    DraftLine,
    Entity,
    ExchangeRate,
    Invoice,
    InvoiceLine,
    JournalEntry,
    JournalLine,
    Party,
    Payment,
    PaymentApplication,
    Transfer,
    validate_currency_code,
)


class AccountSerializer(serializers.ModelSerializer):
    # An id. Left out, the account goes to the main entity.
    entity = serializers.IntegerField(source='entity_id', required=False)

    class Meta:
        model = Account
        fields = (
            'id',
            'entity',
            'code',
            'name',
            'type',
            'balance_minor',
            'overdraft_limit_minor',
            'balance_derived',
            'currency',
            'counterparty',
            'restricted',
            'closed_at',
            'created_at',
            'updated_at',
        )
        read_only_fields = ('counterparty', 'restricted', 'closed_at')
        # The code is unique within an entity; the use case reports a clash.
        validators: list = []

    def to_representation(self, account):
        data = super().to_representation(account)
        if account.balance_derived:
            # Not on the row: a list view works these out in one query and
            # leaves them on the instances (ledger.balances_of).
            balance = getattr(account, 'derived_balance', None)
            data['balance_minor'] = balance if balance is not None else ledger.balance_of(account)
        return data


class AccountUpdateSerializer(serializers.Serializer):
    """What can be changed on an account after it is opened."""

    name = serializers.CharField(max_length=255)
    overdraft_limit_minor = serializers.IntegerField(required=False, min_value=0, max_value=2**63 - 1)


class TransferRequestSerializer(serializers.Serializer):
    # Plain integers, not related fields: only the use case reads the
    # accounts, and it does so under a lock.
    from_account = serializers.IntegerField()
    to_account = serializers.IntegerField()
    amount_minor = serializers.IntegerField()


class TransferSerializer(serializers.ModelSerializer):
    class Meta:
        model = Transfer
        fields = ('id', 'from_account', 'to_account', 'amount_minor', 'currency', 'entry', 'created_at')


class TrialBalanceQuerySerializer(serializers.Serializer):
    as_of = serializers.DateField(required=False)
    entity = serializers.IntegerField(required=False)


class TrialBalanceAccountSerializer(serializers.ModelSerializer):
    entity = serializers.IntegerField(source='entity_id')
    debit_minor = serializers.IntegerField()
    credit_minor = serializers.IntegerField()
    debit_base = serializers.IntegerField()
    credit_base = serializers.IntegerField()

    class Meta:
        model = Account
        fields = (
            'id',
            'entity',
            'code',
            'name',
            'type',
            'currency',
            'debit_minor',
            'credit_minor',
            'debit_base',
            'credit_base',
        )


class TrialBalanceTotalSerializer(serializers.Serializer):
    entity = serializers.IntegerField()
    currency = serializers.CharField()
    debit_minor = serializers.IntegerField()
    credit_minor = serializers.IntegerField()


class TrialBalanceBaseTotalSerializer(serializers.Serializer):
    entity = serializers.IntegerField()
    currency = serializers.CharField()
    debit_base = serializers.IntegerField()
    credit_base = serializers.IntegerField()


class TrialBalanceSerializer(serializers.Serializer):
    as_of = serializers.DateField(allow_null=True)
    balanced = serializers.BooleanField()
    totals = TrialBalanceTotalSerializer(many=True)
    base_totals = TrialBalanceBaseTotalSerializer(many=True)
    accounts = TrialBalanceAccountSerializer(many=True)


class BankLineSerializer(serializers.ModelSerializer):
    # Optional: a feed that has no ids gets them from the content of its lines.
    external_id = serializers.CharField(max_length=255, required=False, allow_blank=True)

    class Meta:
        model = BankTransaction
        fields = ('external_id', 'posted_on', 'amount_minor', 'description')

    def validate_amount_minor(self, value):
        if value == 0:
            raise serializers.ValidationError('A bank line cannot be for zero.')
        return value


class BankImportSerializer(serializers.Serializer):
    transactions = BankLineSerializer(many=True, allow_empty=False, max_length=5000)  # type: ignore[call-arg]  # DRF passes it to the list serializer


class BankTransactionSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankTransaction
        fields = (
            'id',
            'bank_account',
            'external_id',
            'posted_on',
            'amount_minor',
            'description',
            'generated_id',
            'corrected_at',
            'state',
            'match',
            'created_at',
        )

    # From the annotations of accounts.bank.with_match.
    state = serializers.SerializerMethodField()
    match = serializers.IntegerField(source='match_id', allow_null=True, read_only=True)

    def get_state(self, line) -> str:
        return line.match_status or 'unmatched'


class BankTransactionQuerySerializer(serializers.Serializer):
    state = serializers.ChoiceField(choices=['unmatched', 'suggested', 'confirmed'], required=False)


class JournalLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = JournalLine
        fields = ('id', 'account', 'debit_minor', 'credit_minor', 'currency', 'debit_base', 'credit_base')

    def to_representation(self, line):
        data = super().to_representation(line)
        # Stored as NULL when they equal the amounts in the account's currency.
        if data['debit_base'] is None:
            data['debit_base'], data['credit_base'] = data['debit_minor'], data['credit_minor']
        return data


class JournalEntrySerializer(serializers.ModelSerializer):
    lines = JournalLineSerializer(many=True)
    reversed_by = serializers.SerializerMethodField()

    class Meta:
        model = JournalEntry
        fields = (
            'id',
            'entry_date',
            'memo',
            'posted_at',
            'posted_by',
            'prepared_by',
            'reverses',
            'reversed_by',
            'lines',
        )
        read_only_fields = fields

    def get_reversed_by(self, entry) -> int | None:
        # The reverse side of a one-to-one raises when there is no row.
        reversal = getattr(entry, 'reversed_by', None)
        return reversal.pk if reversal else None


class EntryLineRequestSerializer(serializers.Serializer):
    account = serializers.IntegerField()
    debit_minor = serializers.IntegerField(default=0)
    credit_minor = serializers.IntegerField(default=0)


class EntryRequestSerializer(serializers.Serializer):
    memo = serializers.CharField(max_length=2000)
    entry_date = serializers.DateField(required=False)
    lines = EntryLineRequestSerializer(many=True, allow_empty=False, max_length=1000)  # type: ignore[call-arg]  # DRF passes it to the list serializer


class ReversalRequestSerializer(serializers.Serializer):
    memo = serializers.CharField(max_length=2000, required=False)


class EntrySearchSerializer(serializers.Serializer):
    """
    The filters of GET /api/v1/entries. All optional, combined with AND.
    """

    # Three characters is one trigram: shorter patterns cannot use the index.
    q = serializers.CharField(required=False, min_length=3, max_length=200)
    account = serializers.IntegerField(required=False)
    amount_min = serializers.IntegerField(required=False, min_value=0)
    amount_max = serializers.IntegerField(required=False, min_value=0)
    date_from = serializers.DateField(required=False)
    date_to = serializers.DateField(required=False)
    account_name = serializers.CharField(required=False, min_length=2, max_length=200)
    bank_description = serializers.CharField(required=False, min_length=3, max_length=200)

    def validate(self, filters):
        if filters.get('amount_min', 0) > filters.get('amount_max', float('inf')):
            raise serializers.ValidationError({'amount_max': 'amount_max is below amount_min.'})
        if 'date_from' in filters and 'date_to' in filters and filters['date_from'] > filters['date_to']:
            raise serializers.ValidationError({'date_to': 'date_to is before date_from.'})
        return filters


class BankImportResultSerializer(serializers.Serializer):
    received = serializers.IntegerField()
    imported = serializers.IntegerField()
    corrected = serializers.IntegerField()
    duplicates = serializers.IntegerField()


class ErrorSerializer(serializers.Serializer):
    """A request that a business rule refused."""

    code = serializers.CharField()
    detail = serializers.CharField()


class PeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = AccountingPeriod
        fields = ('id', 'name', 'start_date', 'end_date', 'closed_at', 'closed_by', 'closing_entry')
        read_only_fields = ('closed_at', 'closed_by', 'closing_entry')


class PeriodCloseSerializer(serializers.Serializer):
    transfer_income = serializers.BooleanField(default=False)


class DraftLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = DraftLine
        fields = ('account', 'debit_minor', 'credit_minor')


class DraftEntrySerializer(serializers.ModelSerializer):
    lines = DraftLineSerializer(many=True)

    class Meta:
        model = DraftEntry
        fields = (
            'id',
            'status',
            'memo',
            'entry_date',
            'lines',
            'prepared_by',
            'prepared_at',
            'decided_by',
            'decided_at',
            'decision_note',
            'entry',
        )
        read_only_fields = fields


class DraftQuerySerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=DraftEntry.Status.choices, required=False)


class ApprovalSerializer(serializers.Serializer):
    # Moves the entry to another date, when the draft's own is in a period that has closed.
    entry_date = serializers.DateField(required=False)
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default='')


class DecisionNoteSerializer(serializers.Serializer):
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default='')


class AccountAccessSerializer(serializers.Serializer):
    restricted = serializers.BooleanField()
    users = serializers.ListField(child=serializers.IntegerField(), allow_empty=True, max_length=1000)


class BankMatchSerializer(serializers.ModelSerializer):
    bank_transactions = serializers.SerializerMethodField()
    entries = serializers.SerializerMethodField()

    class Meta:
        model = BankMatch
        fields = (
            'id',
            'bank_account',
            'status',
            'rule',
            'bank_transactions',
            'entries',
            'note',
            'created_at',
            'created_by',
            'decided_by',
            'decided_at',
        )
        read_only_fields = fields

    def get_bank_transactions(self, match) -> list[int]:
        return sorted(item.bank_transaction_id for item in match.items.all() if item.bank_transaction_id)

    def get_entries(self, match) -> list[int]:
        return sorted(item.entry_id for item in match.items.all() if item.entry_id)


class BankMatchQuerySerializer(serializers.Serializer):
    account = serializers.IntegerField(required=False)
    status = serializers.ChoiceField(choices=BankMatch.Status.choices, required=False)


class ManualMatchSerializer(serializers.Serializer):
    account = serializers.IntegerField()
    bank_transactions = serializers.ListField(child=serializers.IntegerField(), allow_empty=False, max_length=200)
    entries = serializers.ListField(child=serializers.IntegerField(), allow_empty=False, max_length=200)


class PostFromBankLineSerializer(serializers.Serializer):
    account = serializers.IntegerField(help_text='The account on the other side of the entry.')
    memo = serializers.CharField(max_length=2000, required=False)
    entry_date = serializers.DateField(required=False)


class PostedFromBankLineSerializer(serializers.Serializer):
    entry = JournalEntrySerializer()
    match = BankMatchSerializer()


class SuggestedSerializer(serializers.Serializer):
    suggested = serializers.IntegerField()


class PartySerializer(serializers.ModelSerializer):
    class Meta:
        model = Party
        fields = ('id', 'kind', 'name', 'created_at')


class PartyQuerySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Party.Kind.choices, required=False)


class InvoiceLineSerializer(serializers.ModelSerializer):
    account = serializers.IntegerField(source='account_id')

    class Meta:
        model = InvoiceLine
        fields = ('description', 'account', 'amount_minor')


class InvoiceSerializer(serializers.ModelSerializer):
    lines = InvoiceLineSerializer(many=True)
    outstanding_minor = serializers.IntegerField(read_only=True)

    class Meta:
        model = Invoice
        fields = (
            'id',
            'kind',
            'party',
            'status',
            'number',
            'reference',
            'issued_on',
            'due_on',
            'currency',
            'total_minor',
            'paid_minor',
            'outstanding_minor',
            'entry',
            'lines',
            'created_at',
        )
        read_only_fields = fields


class InvoiceRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Invoice.Kind.choices)
    party = serializers.IntegerField()
    currency = serializers.RegexField(r'^[A-Z]{3}\Z', default='USD')
    reference = serializers.CharField(max_length=64, required=False, allow_blank=True, default='')
    issued_on = serializers.DateField(required=False)
    due_on = serializers.DateField(required=False)
    lines = InvoiceLineSerializer(many=True, allow_empty=False, max_length=500)  # type: ignore[call-arg]  # DRF passes it to the list serializer


class InvoiceQuerySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Invoice.Kind.choices, required=False)
    status = serializers.ChoiceField(choices=Invoice.Status.choices, required=False)
    party = serializers.IntegerField(required=False)


class VoidSerializer(serializers.Serializer):
    # The date of the reversing entry; today when left out.
    entry_date = serializers.DateField(required=False)


class PaymentApplicationSerializer(serializers.ModelSerializer):
    invoice = serializers.IntegerField(source='invoice_id')

    class Meta:
        model = PaymentApplication
        fields = ('invoice', 'amount_minor')


class PaymentSerializer(serializers.ModelSerializer):
    applications = PaymentApplicationSerializer(many=True)

    class Meta:
        model = Payment
        fields = (
            'id',
            'kind',
            'party',
            'bank_account',
            'paid_on',
            'amount_minor',
            'currency',
            'entry',
            'applications',
            'voided_at',
            'created_at',
        )
        read_only_fields = fields


class PaymentRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Invoice.Kind.choices)
    party = serializers.IntegerField()
    bank_account = serializers.IntegerField()
    amount_minor = serializers.IntegerField()
    paid_on = serializers.DateField(required=False)
    applications = PaymentApplicationSerializer(many=True, allow_empty=False, max_length=500)  # type: ignore[call-arg]  # DRF passes it to the list serializer


class AgingQuerySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Invoice.Kind.choices, default=Invoice.Kind.RECEIVABLE)
    as_of = serializers.DateField(required=False)


class AgingPartySerializer(serializers.Serializer):
    party = serializers.IntegerField()
    name = serializers.CharField()
    currency = serializers.CharField()
    current = serializers.IntegerField()
    days_1_30 = serializers.IntegerField()
    days_31_60 = serializers.IntegerField()
    days_61_90 = serializers.IntegerField()
    days_over_90 = serializers.IntegerField()
    total = serializers.IntegerField()


class AgingSerializer(serializers.Serializer):
    kind = serializers.CharField()
    as_of = serializers.DateField()
    parties = AgingPartySerializer(many=True)


class EntitySerializer(serializers.ModelSerializer):
    parent = serializers.IntegerField(source='parent_id', required=False, allow_null=True)  # type: ignore[assignment]

    class Meta:
        model = Entity
        fields = ('id', 'code', 'name', 'base_currency', 'parent', 'created_at')


class CurrencySerializer(serializers.ModelSerializer):
    class Meta:
        model = Currency
        fields = ('code', 'name', 'exponent')
        # Posting a code that exists replaces it; the view does that.
        extra_kwargs = {'code': {'validators': [validate_currency_code]}}


class ExchangeRateSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExchangeRate
        fields = ('id', 'from_currency', 'to_currency', 'as_of', 'rate')
        # The same pair and date replaces the rate; the view does that.
        validators: list = []

    def validate(self, data):
        if data['from_currency'] == data['to_currency']:
            raise serializers.ValidationError({'to_currency': 'A rate is between two different currencies.'})
        if data['rate'] <= 0:
            raise serializers.ValidationError({'rate': 'A rate is above zero.'})
        return data


class ExchangeRateQuerySerializer(serializers.Serializer):
    from_currency = serializers.RegexField(r'^[A-Z]{3}\Z', required=False)
    to_currency = serializers.RegexField(r'^[A-Z]{3}\Z', required=False)


class ExchangeRequestSerializer(serializers.Serializer):
    from_account = serializers.IntegerField()
    to_account = serializers.IntegerField()
    from_amount_minor = serializers.IntegerField()
    to_amount_minor = serializers.IntegerField()


class AsOfSerializer(serializers.Serializer):
    as_of = serializers.DateField(required=False)


class RevaluationSerializer(serializers.Serializer):
    as_of = serializers.DateField()
    entry = serializers.IntegerField(allow_null=True, help_text='The entry posted, or null when nothing had moved.')


class ConsolidationQuerySerializer(serializers.Serializer):
    as_of = serializers.DateField(required=False)
    currency = serializers.RegexField(r'^[A-Z]{3}\Z', required=False)


class ConsolidatedAccountSerializer(serializers.Serializer):
    entity = serializers.IntegerField()
    account = serializers.IntegerField()
    code = serializers.CharField(allow_null=True)
    name = serializers.CharField()
    type = serializers.CharField()
    debit = serializers.IntegerField()
    credit = serializers.IntegerField()


class DebitCreditSerializer(serializers.Serializer):
    debit = serializers.IntegerField()
    credit = serializers.IntegerField()


class ConsolidationSerializer(serializers.Serializer):
    entity = serializers.IntegerField()
    entities = serializers.ListField(child=serializers.IntegerField())
    as_of = serializers.DateField()
    currency = serializers.CharField()
    accounts = ConsolidatedAccountSerializer(many=True)
    eliminated = ConsolidatedAccountSerializer(many=True)
    elimination_difference = serializers.IntegerField()
    translation_adjustment = DebitCreditSerializer()
    totals = DebitCreditSerializer()
    by_type = serializers.DictField(child=serializers.IntegerField())


class RotatedTokenSerializer(serializers.Serializer):
    token = serializers.CharField()
    expires_at = serializers.DateTimeField()
