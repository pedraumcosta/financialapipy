"""
Currencies and exchange rates: how many decimal places a currency has, what
one currency was worth in another on a date, and converting an amount in
minor units from one to the other.
"""

from decimal import ROUND_HALF_EVEN, Decimal

from accounts.errors import RateNotFound
from accounts.models import Currency, ExchangeRate

# ISO 4217 currencies whose minor unit is not a hundredth. A row in the
# currency table overrides this; anything in neither has two decimal places.
ISO_EXPONENTS = {
    **dict.fromkeys(
        ('BIF', 'CLP', 'DJF', 'GNF', 'ISK', 'JPY', 'KMF', 'KRW', 'PYG', 'RWF', 'UGX', 'VND', 'XAF', 'XOF'), 0
    ),
    **dict.fromkeys(('BHD', 'IQD', 'JOD', 'KWD', 'LYD', 'OMR', 'TND'), 3),
}


def exponent(currency):
    stored = Currency.objects.filter(pk=currency).values_list('exponent', flat=True).first()
    return stored if stored is not None else ISO_EXPONENTS.get(currency, 2)


def rate(from_currency, to_currency, on):
    """
    What one major unit of `from_currency` was worth in `to_currency` on a
    date: the latest rate dated on or before it. A rate stored the other way
    round is used inverted. There is no triangulation through a third
    currency: if neither direction is stored, the rate is not known.
    """
    if from_currency == to_currency:
        return Decimal(1)
    known = ExchangeRate.objects.filter(as_of__lte=on).order_by('-as_of')
    direct = known.filter(from_currency=from_currency, to_currency=to_currency).first()
    inverse = known.filter(from_currency=to_currency, to_currency=from_currency).first()
    if direct and (not inverse or direct.as_of >= inverse.as_of):
        return direct.rate
    if inverse:
        return 1 / inverse.rate
    raise RateNotFound(f'No exchange rate between {from_currency} and {to_currency} on or before {on}.')


def convert(amount_minor, from_currency, to_currency, on, at=None):
    """
    `amount_minor` of `from_currency`, in minor units of `to_currency`, at
    the rate of the date (or at the rate `at`). Rounded to the nearest minor
    unit, ties to the even neighbour; a negative amount converts to the
    negative of its absolute value, so a balance and its opposite stay opposite.
    """
    if from_currency == to_currency:
        return amount_minor
    used = at if at is not None else rate(from_currency, to_currency, on)
    scale = Decimal(10) ** (exponent(to_currency) - exponent(from_currency))
    converted = (Decimal(abs(amount_minor)) * used * scale).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    return int(converted) if amount_minor >= 0 else -int(converted)


def set_rate(from_currency, to_currency, as_of, rate):
    stored, _ = ExchangeRate.objects.update_or_create(
        from_currency=from_currency, to_currency=to_currency, as_of=as_of, defaults={'rate': rate}
    )
    return stored
