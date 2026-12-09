from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.response import Response

from accounts import bank, ledger
from accounts.idempotency import idempotent
from accounts.models import Account, BankTransaction, JournalEntry, Transfer
from accounts.pagination import NewestFirst, OldestFirst
from accounts.permissions import CanPost, CanReverse
from accounts.search import search_entries
from accounts.serializers import (
    AccountSerializer,
    AccountUpdateSerializer,
    BankImportSerializer,
    BankTransactionQuerySerializer,
    BankTransactionSerializer,
    EntryRequestSerializer,
    EntrySearchSerializer,
    JournalEntrySerializer,
    ReversalRequestSerializer,
    TransferRequestSerializer,
    TransferSerializer,
    TrialBalanceQuerySerializer,
    TrialBalanceSerializer,
)
from accounts.usecases import AccountNotFound, EntryNotFound, delete_account, open_account, transfer


class IntegerIds:
    # Anything else in the id position of a path is a 404, not a failed query.
    lookup_value_regex = '[0-9]+'


def validated(serializer_class, data):
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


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
        page = self.paginate_queryset(self.get_queryset())
        return self.get_paginated_response(AccountSerializer(page, many=True).data)

    @idempotent
    def create(self, request):
        account = open_account(**validated(AccountSerializer, request.data))
        return Response(AccountSerializer(account).data, status=status.HTTP_201_CREATED)

    def retrieve(self, request, pk):
        return Response(AccountSerializer(self.get_account()).data)

    def update(self, request, pk):
        serializer = AccountUpdateSerializer(self.get_account(), data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def destroy(self, request, pk):
        delete_account(pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get', 'post'], url_path='bank-transactions')
    def bank_transactions(self, request, pk):
        if request.method == 'POST':
            # No Idempotency-Key here: the import is idempotent by its data.
            # The bank's own id for each line is the key.
            lines = validated(BankImportSerializer, request.data)['transactions']
            imported = bank.import_bank_transactions(pk, lines)
            return Response({
                'received': len(lines),
                'imported': len(imported),
                'duplicates': len(lines) - len(imported),
            })

        matched = validated(BankTransactionQuerySerializer, request.query_params)['matched']
        lines = BankTransaction.objects.filter(bank_account=self.get_account())
        if matched is not None:
            lines = lines.filter(matched_entry__isnull=not matched)
        paginator = NewestFirst()
        page = paginator.paginate_queryset(lines, request, view=self)
        return paginator.get_paginated_response(BankTransactionSerializer(page, many=True).data)


class TransferViewSet(IntegerIds, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    queryset = Transfer.objects.all()
    serializer_class = TransferSerializer
    pagination_class = NewestFirst
    permission_classes = [CanPost]

    @idempotent
    def create(self, request):
        data = validated(TransferRequestSerializer, request.data)
        record = transfer(data['from_account'], data['to_account'], data['amount_minor'])
        return Response(TransferSerializer(record).data, status=status.HTTP_201_CREATED)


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
        )
        return Response(JournalEntrySerializer(self.get_entry(entry.pk)).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], permission_classes=[CanReverse])
    @idempotent
    def reversal(self, request, pk):
        data = validated(ReversalRequestSerializer, request.data)
        reversal = ledger.reverse_entry(pk, memo=data.get('memo'))
        return Response(JournalEntrySerializer(self.get_entry(reversal.pk)).data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
def get_trial_balance(request):
    query = validated(TrialBalanceQuerySerializer, request.query_params)
    report = ledger.trial_balance(as_of=query.get('as_of'))
    return Response(TrialBalanceSerializer(report).data)
