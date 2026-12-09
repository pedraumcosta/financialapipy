from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import mixins, status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.decorators import action, api_view
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts import access, approvals, bank, fx, ledger, periods, rates, receivables
from accounts.authentication import expires_at
from accounts.errors import (
    DraftNotFound,
    EntityNotFound,
    InvoiceNotFound,
    MatchNotFound,
    PartyNotFound,
    PaymentNotFound,
    PeriodNotFound,
)
from accounts.idempotency import idempotent
from accounts.models import (
    Account,
    AccountingPeriod,
    BankMatch,
    BankTransaction,
    Currency,
    DraftEntry,
    Entity,
    ExchangeRate,
    Invoice,
    JournalEntry,
    Party,
    Payment,
    Transfer,
)
from accounts.pagination import ByCode, NewestFirst, OldestFirst
from accounts.permissions import (
    CanApprove,
    CanClosePeriods,
    CanManageAccess,
    CanManageEntities,
    CanPost,
    CanPrepare,
    CanReconcile,
    CanReverse,
)
from accounts.search import search_entries
from accounts.serializers import (
    AccountAccessSerializer,
    AccountSerializer,
    AccountUpdateSerializer,
    AgingQuerySerializer,
    AgingSerializer,
    ApprovalSerializer,
    AsOfSerializer,
    BankImportResultSerializer,
    BankImportSerializer,
    BankMatchQuerySerializer,
    BankMatchSerializer,
    BankTransactionQuerySerializer,
    BankTransactionSerializer,
    ConsolidationQuerySerializer,
    ConsolidationSerializer,
    CurrencySerializer,
    DecisionNoteSerializer,
    DraftEntrySerializer,
    DraftQuerySerializer,
    EntitySerializer,
    EntryRequestSerializer,
    EntrySearchSerializer,
    ErrorSerializer,
    ExchangeRateQuerySerializer,
    ExchangeRateSerializer,
    ExchangeRequestSerializer,
    InvoiceQuerySerializer,
    InvoiceRequestSerializer,
    InvoiceSerializer,
    JournalEntrySerializer,
    ManualMatchSerializer,
    PartyQuerySerializer,
    PartySerializer,
    PaymentRequestSerializer,
    PaymentSerializer,
    PeriodCloseSerializer,
    PeriodSerializer,
    PostedFromBankLineSerializer,
    PostFromBankLineSerializer,
    RevaluationSerializer,
    ReversalRequestSerializer,
    RotatedTokenSerializer,
    SuggestedSerializer,
    TransferRequestSerializer,
    TransferSerializer,
    TrialBalanceQuerySerializer,
    TrialBalanceSerializer,
    VoidSerializer,
)
from accounts.usecases import (
    AccountNotFound,
    EntryNotFound,
    close_account,
    create_entity,
    delete_account,
    intercompany_transfer,
    open_account,
    reopen_account,
    transfer,
    update_account,
)

# What the generated OpenAPI description says beyond what DRF can infer.
IDEMPOTENCY_KEY = OpenApiParameter(
    'Idempotency-Key',
    str,
    OpenApiParameter.HEADER,
    required=False,
    description='Names this request. Repeating it with the same key takes effect once; '
    'the repeat gets the stored response with Idempotent-Replayed: true.',
)
ID = OpenApiParameter('id', int, OpenApiParameter.PATH)
REFUSED = {404: ErrorSerializer, 409: ErrorSerializer, 422: ErrorSerializer}


class IntegerIds:
    # Anything else in the id position of a path is a 404, not a failed query.
    lookup_value_regex = '[0-9]+'


def validated(serializer_class, data):
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


@extend_schema_view(
    list=extend_schema(summary='List accounts, oldest first'),
    create=extend_schema(
        summary='Open an account',
        parameters=[IDEMPOTENCY_KEY],
        description='An opening balance is posted as a journal entry against OPENING-<currency>.',
        responses={201: AccountSerializer, **REFUSED},
    ),
    retrieve=extend_schema(
        summary='Read an account', parameters=[ID], responses={200: AccountSerializer, 404: ErrorSerializer}
    ),
    update=extend_schema(
        summary='Rename an account or change its overdraft limit',
        parameters=[ID],
        request=AccountUpdateSerializer,
        responses={200: AccountSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
    destroy=extend_schema(
        summary='Delete an account that is empty and has no history',
        parameters=[ID],
        responses={204: None, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class AccountViewSet(IntegerIds, viewsets.GenericViewSet):
    """
    The chart of accounts. Every write goes through a use case: the viewset
    does not use DRF's create and destroy mixins, because opening an account
    may post an entry and deleting one has rules.
    """

    queryset = Account.objects.all()
    serializer_class = AccountSerializer
    pagination_class = OldestFirst
    permission_classes = [CanPost]

    def get_account(self):
        try:
            return Account.objects.get(pk=self.kwargs['pk'])
        except Account.DoesNotExist:
            raise AccountNotFound(self.kwargs['pk'])

    def list(self, request):
        page = self.paginate_queryset(self.get_queryset()) or []
        # One query for the balances that are not kept on the row, not one per account.
        derived = ledger.balances_of([account for account in page if account.balance_derived])
        for account in page:
            account.derived_balance = derived.get(account.pk)
        return self.get_paginated_response(AccountSerializer(page, many=True).data)

    @idempotent
    def create(self, request):
        data = validated(AccountSerializer, request.data)
        entity = data.pop('entity_id', None)
        account = open_account(**data, entity=entity, posted_by=request.user)
        return Response(AccountSerializer(account).data, status=status.HTTP_201_CREATED)

    def retrieve(self, request, pk):
        return Response(AccountSerializer(self.get_account()).data)

    def update(self, request, pk):
        account = update_account(pk, **validated(AccountUpdateSerializer, request.data))
        return Response(AccountSerializer(account).data)

    def destroy(self, request, pk):
        delete_account(pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary='Post the entry an unmatched bank line calls for, and match the two',
        parameters=[ID, OpenApiParameter('line_id', int, OpenApiParameter.PATH), IDEMPOTENCY_KEY],
        request=PostFromBankLineSerializer,
        responses={201: PostedFromBankLineSerializer, **REFUSED},
    )
    @action(detail=True, methods=['post'], url_path=r'bank-transactions/(?P<line_id>[0-9]+)/post')
    @idempotent
    def post_bank_line(self, request, pk, line_id):
        data = validated(PostFromBankLineSerializer, request.data)
        entry, match = bank.post_from_bank_line(
            int(pk),
            int(line_id),
            data['account'],
            request.user,
            memo=data.get('memo'),
            entry_date=data.get('entry_date'),
        )
        entry = JournalEntry.objects.select_related('reversed_by').prefetch_related('lines').get(pk=entry.pk)
        body = {'entry': JournalEntrySerializer(entry).data, 'match': BankMatchSerializer(match).data}
        return Response(body, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Run the matcher for this bank account now; it only suggests',
        parameters=[ID],
        request=None,
        responses={200: SuggestedSerializer, 404: ErrorSerializer, 422: ErrorSerializer},
    )
    @action(detail=True, methods=['post'], url_path='suggest-matches', permission_classes=[CanReconcile])
    def suggest_matches(self, request, pk):
        bank.bank_account(pk)
        return Response({'suggested': bank.suggest_matches(int(pk))})

    @extend_schema(
        methods=['get'],
        summary='Whether the account is restricted, and who may post to it',
        parameters=[ID],
        responses={200: AccountAccessSerializer, 404: ErrorSerializer},
    )
    @extend_schema(
        methods=['put'],
        summary='Restrict the account, or not, and replace the list of users who may post to it',
        parameters=[ID],
        request=AccountAccessSerializer,
        responses={200: AccountAccessSerializer, 404: ErrorSerializer},
    )
    @action(detail=True, methods=['get', 'put'], url_path='access', permission_classes=[CanManageAccess])
    def access(self, request, pk):
        if request.method == 'PUT':
            data = validated(AccountAccessSerializer, request.data)
            return Response(access.set_access(pk, data['restricted'], data['users']))
        return Response(access.get_access(pk))

    @extend_schema(
        summary='Retire an account that holds no money; it keeps its history and takes no new lines',
        parameters=[ID],
        request=None,
        responses={200: AccountSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    )
    @action(detail=True, methods=['post'])
    def close(self, request, pk):
        return Response(AccountSerializer(close_account(pk)).data)

    @extend_schema(
        summary='Reopen a closed account',
        parameters=[ID],
        request=None,
        responses={200: AccountSerializer, 404: ErrorSerializer},
    )
    @action(detail=True, methods=['post'])
    def reopen(self, request, pk):
        return Response(AccountSerializer(reopen_account(pk)).data)

    @extend_schema(
        methods=['get'],
        summary='List the bank lines of an account, newest first',
        parameters=[ID, BankTransactionQuerySerializer],
        responses={200: BankTransactionSerializer(many=True), 404: ErrorSerializer},
    )
    @extend_schema(
        methods=['post'],
        summary='Import a bank feed; stored lines are skipped, corrected ones are updated',
        parameters=[ID],
        request=BankImportSerializer,
        responses={200: BankImportResultSerializer, 404: ErrorSerializer, 422: ErrorSerializer},
    )
    @action(detail=True, methods=['get', 'post'], url_path='bank-transactions')
    def bank_transactions(self, request, pk):
        if request.method == 'POST':
            # No Idempotency-Key here: the import is idempotent by its data.
            # The bank's own id for each line is the key.
            lines = validated(BankImportSerializer, request.data)['transactions']
            result = bank.import_bank_transactions(pk, lines)
            changed = len(result['imported']) + len(result['corrected'])
            return Response(
                {
                    'received': len(lines),
                    'imported': len(result['imported']),
                    'corrected': len(result['corrected']),
                    'duplicates': len(lines) - changed,
                }
            )

        state = validated(BankTransactionQuerySerializer, request.query_params).get('state')
        lines = bank.with_match(BankTransaction.objects.filter(bank_account=self.get_account()))
        if state == 'unmatched':
            lines = lines.filter(match_status__isnull=True)
        elif state:
            lines = lines.filter(match_status=state)
        paginator = NewestFirst()
        page: list = paginator.paginate_queryset(lines, request, view=self) or []
        return paginator.get_paginated_response(BankTransactionSerializer(page, many=True).data)


@extend_schema_view(
    list=extend_schema(summary='List transfers, newest first'),
    retrieve=extend_schema(summary='Read a transfer', parameters=[ID]),
    create=extend_schema(
        summary='Move money between two asset accounts',
        parameters=[IDEMPOTENCY_KEY],
        request=TransferRequestSerializer,
        responses={201: TransferSerializer, **REFUSED},
    ),
)
class TransferViewSet(IntegerIds, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    queryset = Transfer.objects.all()
    serializer_class = TransferSerializer
    pagination_class = NewestFirst
    permission_classes = [CanPost]

    @idempotent
    def create(self, request):
        data = validated(TransferRequestSerializer, request.data)
        record = transfer(data['from_account'], data['to_account'], data['amount_minor'], posted_by=request.user)
        return Response(TransferSerializer(record).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary='Move money between asset accounts of two entities, keeping each entity balanced',
        parameters=[IDEMPOTENCY_KEY],
        request=TransferRequestSerializer,
        responses={201: TransferSerializer, **REFUSED},
    )
    @action(detail=False, methods=['post'], permission_classes=[CanManageEntities])
    @idempotent
    def intercompany(self, request):
        data = validated(TransferRequestSerializer, request.data)
        record = intercompany_transfer(
            data['from_account'], data['to_account'], data['amount_minor'], posted_by=request.user
        )
        return Response(TransferSerializer(record).data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    list=extend_schema(
        summary='List and search journal entries, newest first',
        parameters=[EntrySearchSerializer],
        responses={200: JournalEntrySerializer(many=True)},
    ),
    retrieve=extend_schema(
        summary='Read an entry with its lines',
        parameters=[ID],
        responses={200: JournalEntrySerializer, 404: ErrorSerializer},
    ),
    create=extend_schema(
        summary='Post a balanced entry',
        parameters=[IDEMPOTENCY_KEY],
        request=EntryRequestSerializer,
        responses={201: JournalEntrySerializer, **REFUSED},
    ),
    reversal=extend_schema(
        summary='Post the entry that undoes this one',
        parameters=[ID, IDEMPOTENCY_KEY],
        request=ReversalRequestSerializer,
        responses={201: JournalEntrySerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class EntryViewSet(IntegerIds, viewsets.GenericViewSet):
    """
    The journal. GET lists and searches it; POST posts a balanced entry;
    POST <id>/reversal posts the entry that undoes one. There is no PUT and
    no DELETE, and the database would refuse them.
    """

    serializer_class = JournalEntrySerializer
    pagination_class = NewestFirst
    permission_classes = [CanPost]

    @staticmethod
    def with_lines(entries):
        # Two more queries for the whole page, not two per entry.
        return entries.select_related('reversed_by').prefetch_related('lines')

    def get_entry(self, pk):
        try:
            return self.with_lines(JournalEntry.objects.all()).get(pk=pk)
        except JournalEntry.DoesNotExist:
            raise EntryNotFound(pk)

    def list(self, request):
        filters = validated(EntrySearchSerializer, request.query_params)
        page = self.paginate_queryset(self.with_lines(search_entries(**filters)))
        return self.get_paginated_response(JournalEntrySerializer(page, many=True).data)

    def retrieve(self, request, pk):
        return Response(JournalEntrySerializer(self.get_entry(pk)).data)

    @idempotent
    def create(self, request):
        data = validated(EntryRequestSerializer, request.data)
        entry = ledger.post_entry(
            [(line['account'], line['debit_minor'], line['credit_minor']) for line in data['lines']],
            memo=data['memo'],
            entry_date=data.get('entry_date'),
            posted_by=request.user,
        )
        return Response(JournalEntrySerializer(self.get_entry(entry.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], permission_classes=[CanReverse])
    @idempotent
    def reversal(self, request, pk):
        data = validated(ReversalRequestSerializer, request.data)
        approvals.refuse_reversal_of_own_entry(pk, request.user)
        reversal = ledger.reverse_entry(pk, memo=data.get('memo'), posted_by=request.user)
        return Response(JournalEntrySerializer(self.get_entry(reversal.pk)).data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    list=extend_schema(
        summary="List draft entries, oldest first; status=pending is the approver's queue",
        parameters=[DraftQuerySerializer],
    ),
    retrieve=extend_schema(
        summary='Read a draft', parameters=[ID], responses={200: DraftEntrySerializer, 404: ErrorSerializer}
    ),
    create=extend_schema(
        summary='Prepare a draft entry; it posts nothing',
        parameters=[IDEMPOTENCY_KEY],
        request=EntryRequestSerializer,
        responses={201: DraftEntrySerializer, 403: ErrorSerializer, 404: ErrorSerializer, 422: ErrorSerializer},
    ),
    approve=extend_schema(
        summary='Approve a draft prepared by someone else: this posts the journal entry',
        parameters=[ID, IDEMPOTENCY_KEY],
        request=ApprovalSerializer,
        responses={200: DraftEntrySerializer, 403: ErrorSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
    reject=extend_schema(
        summary='Reject a draft; nothing is posted',
        parameters=[ID],
        request=DecisionNoteSerializer,
        responses={200: DraftEntrySerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
    withdraw=extend_schema(
        summary='Withdraw a draft you prepared',
        parameters=[ID],
        request=None,
        responses={200: DraftEntrySerializer, 403: ErrorSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class DraftViewSet(IntegerIds, viewsets.GenericViewSet):
    serializer_class = DraftEntrySerializer
    pagination_class = OldestFirst
    permission_classes = [CanPrepare]

    def get_draft(self, pk):
        try:
            return DraftEntry.objects.prefetch_related('lines').get(pk=pk)
        except DraftEntry.DoesNotExist:
            raise DraftNotFound(pk)

    def list(self, request):
        drafts = DraftEntry.objects.prefetch_related('lines')
        wanted = validated(DraftQuerySerializer, request.query_params).get('status')
        if wanted:
            drafts = drafts.filter(status=wanted)
        page = self.paginate_queryset(drafts)
        return self.get_paginated_response(DraftEntrySerializer(page, many=True).data)

    def retrieve(self, request, pk):
        return Response(DraftEntrySerializer(self.get_draft(pk)).data)

    @idempotent
    def create(self, request):
        data = validated(EntryRequestSerializer, request.data)
        draft = approvals.prepare_draft(
            [(line['account'], line['debit_minor'], line['credit_minor']) for line in data['lines']],
            memo=data['memo'],
            prepared_by=request.user,
            entry_date=data.get('entry_date'),
        )
        return Response(DraftEntrySerializer(self.get_draft(draft.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], permission_classes=[CanApprove])
    @idempotent
    def approve(self, request, pk):
        data = validated(ApprovalSerializer, request.data)
        approvals.approve_draft(pk, request.user, entry_date=data.get('entry_date'), note=data['note'])
        return Response(DraftEntrySerializer(self.get_draft(pk)).data)

    @action(detail=True, methods=['post'], permission_classes=[CanApprove])
    def reject(self, request, pk):
        data = validated(DecisionNoteSerializer, request.data)
        approvals.reject_draft(pk, request.user, note=data['note'])
        return Response(DraftEntrySerializer(self.get_draft(pk)).data)

    @action(detail=True, methods=['post'])
    def withdraw(self, request, pk):
        approvals.withdraw_draft(pk, request.user)
        return Response(DraftEntrySerializer(self.get_draft(pk)).data)


@extend_schema_view(
    list=extend_schema(
        summary='List matches between bank lines and entries, newest first',
        parameters=[BankMatchQuerySerializer],
    ),
    retrieve=extend_schema(
        summary='Read a match', parameters=[ID], responses={200: BankMatchSerializer, 404: ErrorSerializer}
    ),
    create=extend_schema(
        summary='Match bank lines and entries by hand; the amounts must agree',
        request=ManualMatchSerializer,
        responses={201: BankMatchSerializer, **REFUSED},
    ),
    confirm=extend_schema(
        summary='Confirm a suggested match',
        parameters=[ID],
        request=None,
        responses={200: BankMatchSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
    reject=extend_schema(
        summary='Reject a suggestion, or undo a confirmed match; its lines and entries become free',
        parameters=[ID],
        request=DecisionNoteSerializer,
        responses={200: BankMatchSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class BankMatchViewSet(IntegerIds, viewsets.GenericViewSet):
    serializer_class = BankMatchSerializer
    pagination_class = NewestFirst
    permission_classes = [CanReconcile]

    def get_match(self, pk):
        try:
            return BankMatch.objects.prefetch_related('items').get(pk=pk)
        except BankMatch.DoesNotExist:
            raise MatchNotFound(pk)

    def list(self, request):
        filters = validated(BankMatchQuerySerializer, request.query_params)
        matches = BankMatch.objects.prefetch_related('items')
        if 'account' in filters:
            matches = matches.filter(bank_account_id=filters['account'])
        if 'status' in filters:
            matches = matches.filter(status=filters['status'])
        page = self.paginate_queryset(matches)
        return self.get_paginated_response(BankMatchSerializer(page, many=True).data)

    def retrieve(self, request, pk):
        return Response(BankMatchSerializer(self.get_match(pk)).data)

    def create(self, request):
        data = validated(ManualMatchSerializer, request.data)
        match = bank.manual_match(data['account'], data['bank_transactions'], data['entries'], request.user)
        return Response(BankMatchSerializer(self.get_match(match.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def confirm(self, request, pk):
        bank.confirm_match(pk, request.user)
        return Response(BankMatchSerializer(self.get_match(pk)).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk):
        data = validated(DecisionNoteSerializer, request.data)
        bank.reject_match(pk, request.user, note=data['note'])
        return Response(BankMatchSerializer(self.get_match(pk)).data)


@extend_schema_view(
    list=extend_schema(summary='List accounting periods, oldest first'),
    retrieve=extend_schema(summary='Read a period', parameters=[ID]),
    create=extend_schema(
        summary='Create an open period',
        responses={201: PeriodSerializer, 409: ErrorSerializer, 422: ErrorSerializer},
    ),
    close=extend_schema(
        summary='Close a period: no entry can be dated inside it afterwards',
        parameters=[ID],
        request=PeriodCloseSerializer,
        responses={200: PeriodSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
    reopen=extend_schema(
        summary='Reopen a closed period; its closing entry, if any, is reversed',
        parameters=[ID],
        request=None,
        responses={200: PeriodSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class PeriodViewSet(IntegerIds, mixins.ListModelMixin, viewsets.GenericViewSet):
    queryset = AccountingPeriod.objects.all()
    serializer_class = PeriodSerializer
    pagination_class = OldestFirst
    permission_classes = [CanClosePeriods]

    def retrieve(self, request, pk):
        try:
            return Response(PeriodSerializer(AccountingPeriod.objects.get(pk=pk)).data)
        except AccountingPeriod.DoesNotExist:
            raise PeriodNotFound(pk)

    def create(self, request):
        period = periods.create_period(**validated(PeriodSerializer, request.data))
        return Response(PeriodSerializer(period).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def close(self, request, pk):
        data = validated(PeriodCloseSerializer, request.data)
        period = periods.close_period(pk, closed_by=request.user, transfer_income=data['transfer_income'])
        return Response(PeriodSerializer(period).data)

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk):
        return Response(PeriodSerializer(periods.reopen_period(pk, reopened_by=request.user)).data)


@extend_schema_view(
    list=extend_schema(summary='List customers and vendors, oldest first', parameters=[PartyQuerySerializer]),
    create=extend_schema(summary='Create a customer or a vendor'),
    retrieve=extend_schema(summary='Read a party', parameters=[ID]),
)
class PartyViewSet(IntegerIds, mixins.CreateModelMixin, viewsets.GenericViewSet):
    queryset = Party.objects.all()
    serializer_class = PartySerializer
    pagination_class = OldestFirst
    permission_classes = [CanPost]

    def list(self, request):
        parties = Party.objects.all()
        kind = validated(PartyQuerySerializer, request.query_params).get('kind')
        if kind:
            parties = parties.filter(kind=kind)
        page = self.paginate_queryset(parties)
        return self.get_paginated_response(PartySerializer(page, many=True).data)

    def retrieve(self, request, pk):
        try:
            return Response(PartySerializer(Party.objects.get(pk=pk)).data)
        except Party.DoesNotExist:
            raise PartyNotFound(pk)


@extend_schema_view(
    list=extend_schema(summary='List invoices and bills, newest first', parameters=[InvoiceQuerySerializer]),
    retrieve=extend_schema(
        summary='Read an invoice or bill', parameters=[ID], responses={200: InvoiceSerializer, 404: ErrorSerializer}
    ),
    create=extend_schema(
        summary='Draft an invoice (kind receivable) or a bill (kind payable); it posts nothing',
        parameters=[IDEMPOTENCY_KEY],
        request=InvoiceRequestSerializer,
        responses={201: InvoiceSerializer, 404: ErrorSerializer, 422: ErrorSerializer},
    ),
    issue=extend_schema(
        summary='Issue a draft: date it, number it, post its entry',
        parameters=[ID, IDEMPOTENCY_KEY],
        request=None,
        responses={200: InvoiceSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
    void=extend_schema(
        summary='Void an issued document that has no payments, by reversing its entry',
        parameters=[ID],
        request=VoidSerializer,
        responses={200: InvoiceSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class InvoiceViewSet(IntegerIds, viewsets.GenericViewSet):
    serializer_class = InvoiceSerializer
    pagination_class = NewestFirst
    permission_classes = [CanPost]

    def get_invoice(self, pk):
        try:
            return Invoice.objects.prefetch_related('lines').get(pk=pk)
        except Invoice.DoesNotExist:
            raise InvoiceNotFound(pk)

    def list(self, request):
        filters = validated(InvoiceQuerySerializer, request.query_params)
        invoices = Invoice.objects.prefetch_related('lines')
        for name in ('kind', 'status'):
            if name in filters:
                invoices = invoices.filter(**{name: filters[name]})
        if 'party' in filters:
            invoices = invoices.filter(party_id=filters['party'])
        page = self.paginate_queryset(invoices)
        return self.get_paginated_response(InvoiceSerializer(page, many=True).data)

    def retrieve(self, request, pk):
        return Response(InvoiceSerializer(self.get_invoice(pk)).data)

    @idempotent
    def create(self, request):
        data = validated(InvoiceRequestSerializer, request.data)
        invoice = receivables.create_invoice(
            data['kind'],
            data['party'],
            [
                {
                    'description': line['description'],
                    'account': line['account_id'],
                    'amount_minor': line['amount_minor'],
                }
                for line in data['lines']
            ],
            currency=data['currency'],
            reference=data['reference'],
            issued_on=data.get('issued_on'),
            due_on=data.get('due_on'),
        )
        return Response(InvoiceSerializer(self.get_invoice(invoice.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    @idempotent
    def issue(self, request, pk):
        receivables.issue_invoice(pk, user=request.user)
        return Response(InvoiceSerializer(self.get_invoice(pk)).data)

    @action(detail=True, methods=['post'])
    def void(self, request, pk):
        data = validated(VoidSerializer, request.data)
        receivables.void_invoice(pk, user=request.user, entry_date=data.get('entry_date'))
        return Response(InvoiceSerializer(self.get_invoice(pk)).data)


@extend_schema_view(
    list=extend_schema(summary='List payments, newest first'),
    retrieve=extend_schema(
        summary='Read a payment', parameters=[ID], responses={200: PaymentSerializer, 404: ErrorSerializer}
    ),
    create=extend_schema(
        summary='Record a payment received or made, applied in full to open documents',
        parameters=[IDEMPOTENCY_KEY],
        request=PaymentRequestSerializer,
        responses={201: PaymentSerializer, **REFUSED},
    ),
    void=extend_schema(
        summary='Void a payment: reverse its entry and reopen what it paid',
        parameters=[ID],
        request=VoidSerializer,
        responses={200: PaymentSerializer, 404: ErrorSerializer, 409: ErrorSerializer},
    ),
)
class PaymentViewSet(IntegerIds, viewsets.GenericViewSet):
    serializer_class = PaymentSerializer
    pagination_class = NewestFirst
    permission_classes = [CanPost]

    def get_payment(self, pk):
        try:
            return Payment.objects.prefetch_related('applications').get(pk=pk)
        except Payment.DoesNotExist:
            raise PaymentNotFound(pk)

    def list(self, request):
        page = self.paginate_queryset(Payment.objects.prefetch_related('applications'))
        return self.get_paginated_response(PaymentSerializer(page, many=True).data)

    def retrieve(self, request, pk):
        return Response(PaymentSerializer(self.get_payment(pk)).data)

    @idempotent
    def create(self, request):
        data = validated(PaymentRequestSerializer, request.data)
        payment = receivables.record_payment(
            data['kind'],
            data['party'],
            data['bank_account'],
            data['amount_minor'],
            [{'invoice': a['invoice_id'], 'amount_minor': a['amount_minor']} for a in data['applications']],
            paid_on=data.get('paid_on'),
            user=request.user,
        )
        return Response(PaymentSerializer(self.get_payment(payment.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def void(self, request, pk):
        data = validated(VoidSerializer, request.data)
        receivables.void_payment(pk, user=request.user, entry_date=data.get('entry_date'))
        return Response(PaymentSerializer(self.get_payment(pk)).data)


@extend_schema(
    summary='What each customer owes, or each vendor is owed, by days past due',
    parameters=[AgingQuerySerializer],
    responses={200: AgingSerializer},
)
@api_view(['GET'])
def get_aging(request):
    query = validated(AgingQuerySerializer, request.query_params)
    return Response(AgingSerializer(receivables.aging(query['kind'], as_of=query.get('as_of'))).data)


@extend_schema_view(
    list=extend_schema(summary='List entities, oldest first'),
    retrieve=extend_schema(
        summary='Read an entity', parameters=[ID], responses={200: EntitySerializer, 404: ErrorSerializer}
    ),
    create=extend_schema(
        summary='Create an entity: a set of books of its own',
        responses={201: EntitySerializer, 404: ErrorSerializer},
    ),
)
class EntityViewSet(IntegerIds, mixins.ListModelMixin, viewsets.GenericViewSet):
    queryset = Entity.objects.all()
    serializer_class = EntitySerializer
    pagination_class = OldestFirst
    permission_classes = [CanManageEntities]

    def retrieve(self, request, pk):
        try:
            return Response(EntitySerializer(Entity.objects.get(pk=pk)).data)
        except Entity.DoesNotExist:
            raise EntityNotFound(pk)

    def create(self, request):
        data = validated(EntitySerializer, request.data)
        entity = create_entity(data['code'], data['name'], data.get('base_currency', 'USD'), data.get('parent_id'))
        return Response(EntitySerializer(entity).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Bring the base value of the entity's foreign balances to the rate of a date",
        parameters=[ID],
        request=AsOfSerializer,
        responses={200: RevaluationSerializer, 404: ErrorSerializer, 422: ErrorSerializer},
    )
    @action(detail=True, methods=['post'], permission_classes=[CanClosePeriods])
    def revalue(self, request, pk):
        as_of = validated(AsOfSerializer, request.data).get('as_of') or timezone.localdate()
        entry = fx.revalue(pk, as_of=as_of, posted_by=request.user)
        return Response({'as_of': as_of, 'entry': entry.pk if entry else None})

    @extend_schema(
        summary='The entity and its subsidiaries as one, in one currency, with intercompany balances removed',
        parameters=[ID, ConsolidationQuerySerializer],
        responses={200: ConsolidationSerializer, 404: ErrorSerializer, 422: ErrorSerializer},
    )
    @action(detail=True, methods=['get'])
    def consolidation(self, request, pk):
        query = validated(ConsolidationQuerySerializer, request.query_params)
        report = fx.consolidate(pk, as_of=query.get('as_of'), currency=query.get('currency'))
        return Response(ConsolidationSerializer(report).data)


@extend_schema_view(
    list=extend_schema(summary='List the currencies whose minor unit is set here'),
    create=extend_schema(summary='Set the number of decimal places of a currency', responses={200: CurrencySerializer}),
)
class CurrencyViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    queryset = Currency.objects.all()
    serializer_class = CurrencySerializer
    pagination_class = ByCode
    permission_classes = [CanManageEntities]

    def create(self, request):
        data = validated(CurrencySerializer, request.data)
        currency, _ = Currency.objects.update_or_create(
            code=data['code'], defaults={'name': data.get('name', ''), 'exponent': data.get('exponent', 2)}
        )
        return Response(CurrencySerializer(currency).data)


@extend_schema_view(
    list=extend_schema(summary='List exchange rates, newest first', parameters=[ExchangeRateQuerySerializer]),
    create=extend_schema(
        summary='Set the rate between two currencies from a date on', responses={200: ExchangeRateSerializer}
    ),
)
class ExchangeRateViewSet(viewsets.GenericViewSet):
    serializer_class = ExchangeRateSerializer
    pagination_class = NewestFirst
    permission_classes = [CanClosePeriods]

    def list(self, request):
        filters = validated(ExchangeRateQuerySerializer, request.query_params)
        page = self.paginate_queryset(ExchangeRate.objects.filter(**filters))
        return self.get_paginated_response(ExchangeRateSerializer(page, many=True).data)

    def create(self, request):
        data = validated(ExchangeRateSerializer, request.data)
        stored = rates.set_rate(data['from_currency'], data['to_currency'], data['as_of'], data['rate'])
        return Response(ExchangeRateSerializer(stored).data)


@extend_schema(
    summary='Exchange one currency for another between two asset accounts of an entity',
    parameters=[IDEMPOTENCY_KEY],
    request=ExchangeRequestSerializer,
    responses={201: JournalEntrySerializer, **REFUSED},
)
class ExchangeView(APIView):
    permission_classes = [CanPost]

    @idempotent
    def post(self, request):
        data = validated(ExchangeRequestSerializer, request.data)
        entry = fx.exchange(
            data['from_account'],
            data['to_account'],
            data['from_amount_minor'],
            data['to_amount_minor'],
            posted_by=request.user,
        )
        entry = JournalEntry.objects.select_related('reversed_by').prefetch_related('lines').get(pk=entry.pk)
        return Response(JournalEntrySerializer(entry).data, status=status.HTTP_201_CREATED)


@extend_schema(
    summary='Swap the token this request was made with for a new one; the old one stops working',
    request=None,
    responses={200: RotatedTokenSerializer},
)
class RotateTokenView(APIView):
    def post(self, request):
        if not isinstance(request.auth, Token):
            # A browser session has no token to rotate.
            raise PermissionDenied('This request was not made with a token.')
        with transaction.atomic():
            request.auth.delete()
            token = Token.objects.create(user=request.user)
        return Response({'token': token.key, 'expires_at': expires_at(token)})


@extend_schema(
    summary='Total debits and credits per account',
    parameters=[TrialBalanceQuerySerializer],
    responses={200: TrialBalanceSerializer},
)
@api_view(['GET'])
def get_trial_balance(request):
    query = validated(TrialBalanceQuerySerializer, request.query_params)
    report = ledger.trial_balance(as_of=query.get('as_of'), entity_id=query.get('entity'))
    return Response(TrialBalanceSerializer(report).data)
