"""
How a refused request looks to a client.

A 400 means the body could not be read as a request at all. A DomainError is
a request that was understood and then refused by a business rule: 409 when
the refusal comes from the current state of an account or an entry, 422
when the request is wrong whatever that state is.
"""
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from accounts import errors

ERROR_STATUS = {
    errors.AccountNotFound: status.HTTP_404_NOT_FOUND,
    errors.EntryNotFound: status.HTTP_404_NOT_FOUND,
    errors.InsufficientFunds: status.HTTP_409_CONFLICT,
    errors.AccountNotEmpty: status.HTTP_409_CONFLICT,
    errors.AccountHasHistory: status.HTTP_409_CONFLICT,
    errors.EntryAlreadyReversed: status.HTTP_409_CONFLICT,
    errors.InvalidAmount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.SameAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.CurrencyMismatch: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.NotAnAssetAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.NotABankAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.InvalidEntry: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.UnbalancedEntry: status.HTTP_422_UNPROCESSABLE_ENTITY,
}


def error_response(error):
    body = {'code': error.code, 'detail': str(error)}
    return Response(body, status=ERROR_STATUS[type(error)])


def exception_handler(exception, context):
    """DRF's handler, plus the business rules: a view can let a DomainError escape."""
    if isinstance(exception, errors.DomainError):
        return error_response(exception)
    return drf_exception_handler(exception, context)
