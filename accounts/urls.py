from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

# '/?' makes the trailing slash optional. The 2021 API had it on the account
# list and nowhere else; both forms of every path are accepted.
router = SimpleRouter()
router.trailing_slash = '/?'
router.register('accounts', views.AccountViewSet, basename='account')
router.register('transfers', views.TransferViewSet, basename='transfer')
router.register('entries', views.EntryViewSet, basename='entry')

urlpatterns = [
    path('api/v1/', include(router.urls)),
    path('api/v1/trial-balance', views.get_trial_balance, name='trial-balance'),
]
