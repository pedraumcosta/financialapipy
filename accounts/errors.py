class DomainError(Exception):
    """A business rule refused the request. `code` names the rule for API clients."""

    code = 'domain_error'


class AccountNotFound(DomainError):
    code = 'account_not_found'

    def __init__(self, account_id):
        super().__init__(f'Account {account_id} does not exist.')


class EntryNotFound(DomainError):
    code = 'entry_not_found'

    def __init__(self, entry_id):
        super().__init__(f'Journal entry {entry_id} does not exist.')


class InsufficientFunds(DomainError):
    code = 'insufficient_funds'


class InvalidAmount(DomainError):
    code = 'invalid_amount'


class SameAccount(DomainError):
    code = 'same_account'


class CurrencyMismatch(DomainError):
    code = 'currency_mismatch'


class NotAnAssetAccount(DomainError):
    code = 'not_an_asset_account'


class AccountNotEmpty(DomainError):
    code = 'account_not_empty'


class AccountHasHistory(DomainError):
    code = 'account_has_history'


class InvalidEntry(DomainError):
    code = 'invalid_entry'


class UnbalancedEntry(DomainError):
    code = 'unbalanced_entry'


class EntryAlreadyReversed(DomainError):
    code = 'entry_already_reversed'


class NotABankAccount(DomainError):
    code = 'not_a_bank_account'


class BalanceLimitExceeded(DomainError):
    code = 'balance_limit_exceeded'


class Busy(DomainError):
    """Another request holds a lock this one needs, and has held it for longer than the lock timeout."""

    code = 'busy'


class PeriodNotFound(DomainError):
    code = 'period_not_found'

    def __init__(self, period_id):
        super().__init__(f'Accounting period {period_id} does not exist.')


class PeriodClosed(DomainError):
    code = 'period_closed'


class PeriodAlreadyClosed(DomainError):
    code = 'period_already_closed'


class PeriodNotClosed(DomainError):
    code = 'period_not_closed'


class PeriodOverlaps(DomainError):
    code = 'period_overlaps'


class InvalidPeriod(DomainError):
    code = 'invalid_period'


class AccountClosed(DomainError):
    code = 'account_closed'


class DraftNotFound(DomainError):
    code = 'draft_not_found'

    def __init__(self, draft_id):
        super().__init__(f'Draft entry {draft_id} does not exist.')


class DraftAlreadyDecided(DomainError):
    code = 'draft_already_decided'


class SelfApproval(DomainError):
    code = 'self_approval'


class SelfReversal(DomainError):
    code = 'self_reversal'


class NotThePreparer(DomainError):
    code = 'not_the_preparer'


class AccountForbidden(DomainError):
    code = 'account_forbidden'


class BankLineNotFound(DomainError):
    code = 'bank_line_not_found'

    def __init__(self, line_id):
        super().__init__(f'Bank line {line_id} does not exist on this account.')


class MatchNotFound(DomainError):
    code = 'match_not_found'

    def __init__(self, match_id):
        super().__init__(f'Match {match_id} does not exist.')


class MatchConflict(DomainError):
    code = 'match_conflict'


class MatchAlreadyDecided(DomainError):
    code = 'match_already_decided'


class MatchDoesNotBalance(DomainError):
    code = 'match_does_not_balance'


class PartyNotFound(DomainError):
    code = 'party_not_found'

    def __init__(self, party_id):
        super().__init__(f'Party {party_id} does not exist.')


class InvoiceNotFound(DomainError):
    code = 'invoice_not_found'

    def __init__(self, invoice_id):
        super().__init__(f'Invoice {invoice_id} does not exist.')


class PaymentNotFound(DomainError):
    code = 'payment_not_found'

    def __init__(self, payment_id):
        super().__init__(f'Payment {payment_id} does not exist.')


class InvalidInvoice(DomainError):
    code = 'invalid_invoice'


class InvoiceNotDraft(DomainError):
    code = 'invoice_not_draft'


class InvoiceNotOpen(DomainError):
    code = 'invoice_not_open'


class InvoiceHasPayments(DomainError):
    code = 'invoice_has_payments'


class InvalidPayment(DomainError):
    code = 'invalid_payment'


class PaymentExceedsInvoice(DomainError):
    code = 'payment_exceeds_invoice'


class PaymentAlreadyVoided(DomainError):
    code = 'payment_already_voided'


class EntityNotFound(DomainError):
    code = 'entity_not_found'

    def __init__(self, entity_id):
        super().__init__(f'Entity {entity_id} does not exist.')


class DifferentEntities(DomainError):
    code = 'different_entities'


class SameEntity(DomainError):
    code = 'same_entity'


class AccountCodeTaken(DomainError):
    code = 'account_code_taken'


class RateNotFound(DomainError):
    code = 'rate_not_found'


class InvalidExchange(DomainError):
    code = 'invalid_exchange'


class InvalidAccount(DomainError):
    code = 'invalid_account'


class OverdraftInUse(DomainError):
    code = 'overdraft_in_use'
