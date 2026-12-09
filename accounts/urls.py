from django.urls import path
from . import views


urlpatterns = [
    path(
        'api/v1/accounts/<int:pk>',
        views.get_delete_update_account,
        name='get_delete_update_account'
    ),
    path(
        'api/v1/accounts/',
        views.get_post_accounts,
        name='get_post_accounts'
    ),
    path(
        'api/v1/accounts/<int:pk>/bank-transactions',
        views.post_bank_transactions,
        name='post_bank_transactions'
    ),
    path(
        'api/v1/transfers',
        views.post_transfer,
        name='post_transfer'
    ),
    path(
        'api/v1/trial-balance',
        views.get_trial_balance,
        name='get_trial_balance'
    ),
]
