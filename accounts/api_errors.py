"""
How a refused request looks to a client.

A 400 means the body could not be read as a request at all. A DomainError is
a request that was understood and then refused by a business rule: 409 when
the refusal comes from the current state of an account or an entry, 422
when the request is wrong whatever that state is.
"""

from django.db import OperationalError
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from accounts import errors
from accounts.observability import REFUSALS, RETRYABLE_ERRORS

ERROR_STATUS = {
    errors.AccountNotFound: status.HTTP_404_NOT_FOUND,
    errors.EntryNotFound: status.HTTP_404_NOT_FOUND,
    errors.PeriodNotFound: status.HTTP_404_NOT_FOUND,
    errors.DraftNotFound: status.HTTP_404_NOT_FOUND,
    errors.EntityNotFound: status.HTTP_404_NOT_FOUND,
    errors.AccountCodeTaken: status.HTTP_409_CONFLICT,
    errors.OverdraftInUse: status.HTTP_409_CONFLICT,
    errors.DifferentEntities: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.RateNotFound: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.InvalidAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.InvalidExchange: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.SameEntity: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.PartyNotFound: status.HTTP_404_NOT_FOUND,
    errors.InvoiceNotFound: status.HTTP_404_NOT_FOUND,
    errors.PaymentNotFound: status.HTTP_404_NOT_FOUND,
    errors.InvoiceNotDraft: status.HTTP_409_CONFLICT,
    errors.InvoiceNotOpen: status.HTTP_409_CONFLICT,
    errors.InvoiceHasPayments: status.HTTP_409_CONFLICT,
    errors.PaymentExceedsInvoice: status.HTTP_409_CONFLICT,
    errors.PaymentAlreadyVoided: status.HTTP_409_CONFLICT,
    errors.InvalidInvoice: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.InvalidPayment: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.BankLineNotFound: status.HTTP_404_NOT_FOUND,
    errors.MatchNotFound: status.HTTP_404_NOT_FOUND,
    errors.MatchConflict: status.HTTP_409_CONFLICT,
    errors.MatchAlreadyDecided: status.HTTP_409_CONFLICT,
    errors.MatchDoesNotBalance: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.DraftAlreadyDecided: status.HTTP_409_CONFLICT,
    # Understood, and refused because of who is asking.
    errors.SelfApproval: status.HTTP_403_FORBIDDEN,
    errors.SelfReversal: status.HTTP_403_FORBIDDEN,
    errors.NotThePreparer: status.HTTP_403_FORBIDDEN,
    errors.AccountForbidden: status.HTTP_403_FORBIDDEN,
    errors.PeriodClosed: status.HTTP_409_CONFLICT,
    errors.PeriodAlreadyClosed: status.HTTP_409_CONFLICT,
    errors.PeriodNotClosed: status.HTTP_409_CONFLICT,
    errors.PeriodOverlaps: status.HTTP_409_CONFLICT,
    errors.AccountClosed: status.HTTP_409_CONFLICT,
    errors.InvalidPeriod: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.InsufficientFunds: status.HTTP_409_CONFLICT,
    errors.AccountNotEmpty: status.HTTP_409_CONFLICT,
    errors.AccountHasHistory: status.HTTP_409_CONFLICT,
    errors.EntryAlreadyReversed: status.HTTP_409_CONFLICT,
    errors.BalanceLimitExceeded: status.HTTP_409_CONFLICT,
    errors.Busy: status.HTTP_503_SERVICE_UNAVAILABLE,
    errors.InvalidAmount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.SameAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.CurrencyMismatch: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.NotAnAssetAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.NotABankAccount: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.InvalidEntry: status.HTTP_422_UNPROCESSABLE_ENTITY,
    errors.UnbalancedEntry: status.HTTP_422_UNPROCESSABLE_ENTITY,
}


RETRY_AFTER_SECONDS = 1


def error_response(error):
    REFUSALS.labels(error.code).inc()
    body = {'code': error.code, 'detail': str(error)}
    response = Response(body, status=ERROR_STATUS[type(error)])
    if isinstance(error, errors.Busy):
        response['Retry-After'] = str(RETRY_AFTER_SECONDS)
    return response


# PostgreSQL errors that mean "not now, and nothing was written; the same
# request can be sent again":
#   55P03 lock_not_available      waited longer than lock_timeout for a lock
#   40001 serialization_failure   another transaction changed what this one read
#                                 (only above the default isolation level)
#   40P01 deadlock_detected       two transactions each held what the other needed
RETRYABLE = {'55P03': 'lock timeout', '40001': 'serialization failure', '40P01': 'deadlock'}


def retryable_reason(exception):
    cause = exception.__cause__
    if isinstance(exception, OperationalError):
        return RETRYABLE.get(getattr(cause, 'sqlstate', None) or '')
    return None


def exception_handler(exception, context):
    """DRF's handler, plus the business rules: a view can let a DomainError escape."""
    if isinstance(exception, errors.DomainError):
        return error_response(exception)
    reason = retryable_reason(exception)
    if reason:
        RETRYABLE_ERRORS.labels(reason).inc()
        # Nothing was written: the transaction the statement was in is gone.
        # The client may send the same request again.
        return error_response(errors.Busy('Another request is using the same account. Try again.'))
    return drf_exception_handler(exception, context)
