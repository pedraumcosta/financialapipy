from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status
from accounts.models import Account
from accounts.serializers import (
    AccountSerializer,
    AccountUpdateSerializer,
    TransferRequestSerializer,
    TransferSerializer,
)
from accounts.usecases import (
    AccountHasTransfers,
    AccountNotEmpty,
    AccountNotFound,
    CurrencyMismatch,
    DomainError,
    InsufficientFunds,
    InvalidAmount,
    SameAccount,
    delete_account,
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
    AccountHasTransfers: status.HTTP_409_CONFLICT,
    InvalidAmount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    SameAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    CurrencyMismatch: status.HTTP_422_UNPROCESSABLE_ENTITY,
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
def get_post_accounts(request):
    # get all accounts
    if request.method == 'GET':
        accounts = Account.objects.order_by('pk')
        serializer = AccountSerializer(accounts, many=True)
        return Response(serializer.data)
    # insert a new record for a account; the opening balance can only be set here
    elif request.method == 'POST':
        serializer = AccountSerializer(data=request.data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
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
