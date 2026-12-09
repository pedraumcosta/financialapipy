from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status
from accounts import bank, ledger
from accounts.idempotency import idempotent
from accounts.models import Account
from accounts.serializers import (
    AccountSerializer,
    AccountUpdateSerializer,
    BankImportSerializer,
    TransferRequestSerializer,
    TransferSerializer,
    TrialBalanceQuerySerializer,
    TrialBalanceSerializer,
)
from accounts.usecases import (
    AccountHasHistory,
    AccountNotEmpty,
    AccountNotFound,
    CurrencyMismatch,
    DomainError,
    EntryAlreadyReversed,
    EntryNotFound,
    InsufficientFunds,
    InvalidAmount,
    InvalidEntry,
    NotABankAccount,
    NotAnAssetAccount,
    SameAccount,
    UnbalancedEntry,
    delete_account,
    open_account,
    transfer,
)

# A 400 means the body could not be read as a request at all. These are for
# requests that were understood and then refused by a business rule: 409 when
# the refusal comes from the current state of an account, 422 when the
# request is wrong whatever that state is.
ERROR_STATUS = {
    AccountNotFound: status.HTTP_404_NOT_FOUND,
    InsufficientFunds: status.HTTP_409_CONFLICT,
    AccountNotEmpty: status.HTTP_409_CONFLICT,
    AccountHasHistory: status.HTTP_409_CONFLICT,
    EntryNotFound: status.HTTP_404_NOT_FOUND,
    EntryAlreadyReversed: status.HTTP_409_CONFLICT,
    InvalidAmount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    SameAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    CurrencyMismatch: status.HTTP_422_UNPROCESSABLE_ENTITY,
    NotAnAssetAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    NotABankAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    InvalidEntry: status.HTTP_422_UNPROCESSABLE_ENTITY,
    UnbalancedEntry: status.HTTP_422_UNPROCESSABLE_ENTITY,
}


def error_response(error):
    body = {'code': error.code, 'detail': str(error)}
    return Response(body, status=ERROR_STATUS[type(error)])


@api_view(['GET', 'DELETE', 'PUT'])
def get_delete_update_account(request, pk):
    # delete a single account, if it is empty
    if request.method == 'DELETE':
        try:
            delete_account(pk)
        except DomainError as error:
            return error_response(error)
        return Response(status=status.HTTP_204_NO_CONTENT)

    try:
        account = Account.objects.get(pk=pk)
    except Account.DoesNotExist:
        return error_response(AccountNotFound(pk))

    # get details of a single account
    if request.method == 'GET':
        serializer = AccountSerializer(account)
        return Response(serializer.data)
    # update the name of a single account
    elif request.method == 'PUT':
        serializer = AccountUpdateSerializer(account, data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'POST'])
@idempotent
def get_post_accounts(request):
    # get all accounts
    if request.method == 'GET':
        accounts = Account.objects.order_by('pk')
        serializer = AccountSerializer(accounts, many=True)
        return Response(serializer.data)
    # open an account; an opening balance is posted as a journal entry
    elif request.method == 'POST':
        serializer = AccountSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            account = open_account(**serializer.validated_data)
        except DomainError as error:
            return error_response(error)
        return Response(AccountSerializer(account).data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@idempotent
def post_transfer(request):
    serializer = TransferRequestSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    data = serializer.validated_data
    try:
        record = transfer(data['from_account'], data['to_account'], data['amount_minor'])
    except DomainError as error:
        return error_response(error)
    return Response(TransferSerializer(record).data, status=status.HTTP_201_CREATED)


@api_view(['GET'])
def get_trial_balance(request):
    query = TrialBalanceQuerySerializer(data=request.query_params)
    if not query.is_valid():
        return Response(query.errors, status=status.HTTP_400_BAD_REQUEST)
    report = ledger.trial_balance(as_of=query.validated_data.get('as_of'))
    return Response(TrialBalanceSerializer(report).data)


@api_view(['POST'])
def post_bank_transactions(request, pk):
    # No Idempotency-Key here: the import is idempotent by its data. The
    # bank's own id for each line is the key.
    serializer = BankImportSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    lines = serializer.validated_data['transactions']
    try:
        imported = bank.import_bank_transactions(pk, lines)
    except DomainError as error:
        return error_response(error)
    return Response({
        'received': len(lines),
        'imported': len(imported),
        'duplicates': len(lines) - len(imported),
    })
