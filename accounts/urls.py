from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import SimpleRouter

from . import views

# '/?' makes the trailing slash optional. The 2021 API had it on the account
# list and nowhere else; both forms of every path are accepted.
router = SimpleRouter()
router.trailing_slash = '/?'
router.register('accounts', views.AccountViewSet, basename='account')
router.register('transfers', views.TransferViewSet, basename='transfer')
router.register('entries', views.EntryViewSet, basename='entry')
router.register('periods', views.PeriodViewSet, basename='period')
router.register('drafts', views.DraftViewSet, basename='draft')
router.register('bank-matches', views.BankMatchViewSet, basename='bank-match')
router.register('parties', views.PartyViewSet, basename='party')
router.register('entities', views.EntityViewSet, basename='entity')
router.register('currencies', views.CurrencyViewSet, basename='currency')
router.register('exchange-rates', views.ExchangeRateViewSet, basename='exchange-rate')
router.register('invoices', views.InvoiceViewSet, basename='invoice')
router.register('payments', views.PaymentViewSet, basename='payment')

urlpatterns = [
    path('api/v1/', include(router.urls)),
    path('api/v1/trial-balance', views.get_trial_balance, name='trial-balance'),
    path('api/v1/aging', views.get_aging, name='aging'),
    path('api/v1/exchanges', views.ExchangeView.as_view(), name='exchange'),
    path('api/v1/token/rotate', views.RotateTokenView.as_view(), name='token-rotate'),
    # The OpenAPI description, generated from the views, and a page to read it.
    path('api/v1/schema', SpectacularAPIView.as_view(), name='schema'),
    path('api/v1/docs', SpectacularSwaggerView.as_view(url_name='schema'), name='docs'),
]
