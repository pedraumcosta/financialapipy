from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.utils import timezone

from accounts import ledger
from accounts.errors import (  # noqa: F401  (the errors are part of this module's interface)
    AccountClosed,
    AccountCodeTaken,
    AccountHasHistory,
    AccountNotEmpty,
    AccountNotFound,
    BalanceLimitExceeded,
    Busy,
    CurrencyMismatch,
    DifferentEntities,
    DomainError,
    EntityNotFound,
    EntryAlreadyReversed,
    EntryNotFound,
    InsufficientFunds,
    InvalidAccount,
    InvalidAmount,
    InvalidEntry,
    NotABankAccount,
    NotAnAssetAccount,
    OverdraftInUse,
    PeriodClosed,
    RateNotFound,
    SameAccount,
    SameEntity,
    UnbalancedEntry,
)
from accounts.models import Account, AccountType, Entity, Transfer, default_entity


def system_account(entity, code, name, type, currency, **extra):
    """An account the system keeps for an entity, found by its code and created on first use."""
    account, _ = Account.objects.get_or_create(
        entity=entity,
        code=code,
        defaults={'name': name, 'type': type, 'currency': currency, **extra},
    )
    return account


def opening_balance_account(entity, currency):
    """The equity account that is the other side of every opening balance of the entity in `currency`."""
    return system_account(
        entity,
        f'OPENING-{currency}',
        f'Opening balances ({currency})',
        AccountType.EQUITY,
        currency,
        # One side of every opening balance in the currency: with a balance on
        # its row, every account opened would wait for the one before.
        balance_derived=True,
    )


def get_entity(entity_id):
    if entity_id is None:
        return default_entity()
    try:
        return Entity.objects.get(pk=entity_id)
    except Entity.DoesNotExist:
        raise EntityNotFound(entity_id)


def open_account(
    name,
    currency='USD',
    balance_minor=0,
    type=AccountType.ASSET,
    code=None,
    posted_by=None,
    entity=None,
    balance_derived=False,
    overdraft_limit_minor=0,
):
    """
    Create an account in an entity (the main one unless told otherwise). An
    opening balance is not a number written on the account: it is an entry
    between the account and the entity's opening-balance equity account, so
    it appears in the journal like any other money.
    """
    with transaction.atomic():
        entity = get_entity(entity)
        if balance_derived and type in (AccountType.ASSET, AccountType.LIABILITY):
            raise InvalidAccount(
                'An asset or liability account keeps its balance on its row: '
                'that is what lets the ledger refuse an overdraft.'
            )
        try:
            # Its own savepoint: a refused insert must not spoil the caller's transaction.
            with transaction.atomic():
                account = Account.objects.create(
                    entity=entity,
                    name=name,
                    currency=currency,
                    type=type,
                    code=code,
                    balance_derived=balance_derived,
                    overdraft_limit_minor=overdraft_limit_minor,
                )
        except IntegrityError as error:
            if 'account_code_unique_per_entity' in str(error):
                raise AccountCodeTaken(f'Entity {entity.code} already has an account with the code {code}.')
            raise
        if balance_minor:
            equity = opening_balance_account(entity, currency)
            if account.is_debit_normal:
                lines = [ledger.debit(account.pk, balance_minor), ledger.credit(equity.pk, balance_minor)]
            else:
                lines = [ledger.debit(equity.pk, balance_minor), ledger.credit(account.pk, balance_minor)]
            ledger.post_entry(lines, memo='Opening balance', posted_by=posted_by)
            account.refresh_from_db()
        return account


def create_entity(code, name, base_currency='USD', parent=None):
    parent_entity = None
    if parent is not None:
        try:
            parent_entity = Entity.objects.get(pk=parent)
        except Entity.DoesNotExist:
            raise EntityNotFound(parent)
    return Entity.objects.create(code=code, name=name, base_currency=base_currency, parent=parent_entity)


def intercompany_account(entity, counterparty, currency):
    """
    What `counterparty` owes `entity` in `currency`, net: positive when it
    owes, negative when `entity` owes it. Each of the two entities has one
    such account for the other, and the two balances are always opposite.
    """
    return system_account(
        entity,
        f'IC-{counterparty.code}-{currency}',
        f'Intercompany: {counterparty.name} ({currency})',
        AccountType.ASSET,
        currency,
        counterparty=counterparty,
    )


def intercompany_transfer(from_account_id, to_account_id, amount_minor, posted_by=None):
    """
    Move money from an asset account of one entity to an asset account of
    another. Each entity's books must balance on their own, so the entry has
    four lines: the paying entity credits its bank and debits what the other
    now owes it; the receiving entity debits its bank and credits what it
    now owes. The two intercompany balances mirror each other and cancel
    when the entities are consolidated.
    """
    if not ledger.is_amount(amount_minor) or amount_minor == 0:
        raise InvalidAmount('amount_minor must be a positive integer.')
    if from_account_id == to_account_id:
        raise SameAccount('from_account and to_account must be different accounts.')
    with transaction.atomic():
        # Read first, without a lock, to find the two intercompany accounts;
        # the posting then locks all four in primary-key order like any other.
        ends = Account.objects.select_related('entity').in_bulk([from_account_id, to_account_id])
        for account_id in (from_account_id, to_account_id):
            if account_id not in ends:
                raise AccountNotFound(account_id)
        source, destination = ends[from_account_id], ends[to_account_id]
        for account in (source, destination):
            if account.type != AccountType.ASSET:
                raise NotAnAssetAccount(f'Account {account.pk} is a {account.type} account.')
        if source.entity_id == destination.entity_id:
            raise SameEntity('Both accounts belong to the same entity; this is an ordinary transfer.')
        if source.currency != destination.currency:
            raise CurrencyMismatch(
                f'Account {source.pk} is in {source.currency} '
                f'and account {destination.pk} is in {destination.currency}.'
            )
        due_from_receiver = intercompany_account(source.entity, destination.entity, source.currency)
        due_from_payer = intercompany_account(destination.entity, source.entity, source.currency)
        entry = ledger.post_entry(
            [
                ledger.credit(source.pk, amount_minor),
                ledger.debit(due_from_receiver.pk, amount_minor),
                ledger.debit(destination.pk, amount_minor),
                ledger.credit(due_from_payer.pk, amount_minor),
            ],
            memo=f'Intercompany transfer from {source.entity.code} to {destination.entity.code}',
            posted_by=posted_by,
        )
        return Transfer.objects.create(
            from_account=source,
            to_account=destination,
            amount_minor=amount_minor,
            currency=source.currency,
            entry=entry,
        )


def transfer(from_account_id, to_account_id, amount_minor, posted_by=None):
    """
    Move amount_minor from one asset account to another and return the
    Transfer that records it. The money moves in one journal entry: a debit
    to the destination and a credit to the source. Either the entry, both
    balances and the record are committed, or nothing is.
    """
    if not ledger.is_amount(amount_minor) or amount_minor == 0:
        raise InvalidAmount('amount_minor must be a positive integer.')
    if from_account_id == to_account_id:
        raise SameAccount('from_account and to_account must be different accounts.')

    with transaction.atomic():
        # Both rows stay locked until commit, so no other posting can change
        # a balance between the funds check and the update.
        accounts = ledger.lock_accounts([from_account_id, to_account_id])
        source = accounts[from_account_id]
        destination = accounts[to_account_id]

        for account in (source, destination):
            if account.type != AccountType.ASSET:
                raise NotAnAssetAccount(f'Account {account.pk} is a {account.type} account.')
        if source.entity_id != destination.entity_id:
            raise DifferentEntities(
                'The accounts belong to different entities. An intercompany transfer '
                "keeps each entity's books balanced."
            )
        if source.currency != destination.currency:
            raise CurrencyMismatch(
                f'Account {source.pk} is in {source.currency} '
                f'and account {destination.pk} is in {destination.currency}.'
            )

        entry = ledger.post_to_locked_accounts(
            accounts,
            [ledger.debit(destination.pk, amount_minor), ledger.credit(source.pk, amount_minor)],
            memo=f'Transfer from account {source.pk} to account {destination.pk}',
            posted_by=posted_by,
        )
        return Transfer.objects.create(
            from_account=source,
            to_account=destination,
            amount_minor=amount_minor,
            currency=source.currency,
            entry=entry,
        )


def update_account(account_id, name=None, overdraft_limit_minor=None):
    """Rename an account, change how far it may be overdrawn, or both."""
    with transaction.atomic():
        # Locked: the balance must not move between the check and the write.
        account = locked_account(account_id)
        changed = ['updated_at']
        if name is not None:
            account.name = name
            changed.append('name')
        if overdraft_limit_minor is not None:
            if account.balance_minor < -overdraft_limit_minor:
                raise OverdraftInUse(
                    f'Account {account.pk} is overdrawn by {-account.balance_minor}; the limit cannot go below that.'
                )
            account.overdraft_limit_minor = overdraft_limit_minor
            changed.append('overdraft_limit_minor')
        # Only the named columns: a full save would write back the balance as
        # this request read it.
        account.save(update_fields=changed)
        return account


def locked_account(account_id):
    try:
        return Account.objects.select_for_update().get(pk=account_id)
    except Account.DoesNotExist:
        raise AccountNotFound(account_id)


def close_account(account_id):
    """
    Retire an account that holds no money. It keeps its history and its
    place in reports, and takes no new lines.
    """
    with transaction.atomic():
        # Locked, as a posting locks it: no line can arrive between the
        # balance check and the close.
        account = locked_account(account_id)
        if ledger.balance_of(account) != 0:
            raise AccountNotEmpty(f'Account {account_id} still holds a balance.')
        if not account.closed_at:
            account.closed_at = timezone.now()
            account.save(update_fields=['closed_at', 'updated_at'])
        return account


def reopen_account(account_id):
    with transaction.atomic():
        account = locked_account(account_id)
        account.closed_at = None
        account.save(update_fields=['closed_at', 'updated_at'])
        return account


def delete_account(account_id):
    """
    Delete an account that holds no money and has never been posted to.
    """
    with transaction.atomic():
        # Locked so that an entry cannot post to the account between the
        # balance check and the delete.
        try:
            account = Account.objects.select_for_update().get(pk=account_id)
        except Account.DoesNotExist:
            raise AccountNotFound(account_id)
        if ledger.balance_of(account) != 0:
            raise AccountNotEmpty(f'Account {account_id} still holds a balance.')
        try:
            account.delete()
        except ProtectedError:
            raise AccountHasHistory(f'Account {account_id} appears in the journal.')
