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
        'api/v1/transfer/<int:from_account>/<int:to_account>/<int:amount>',
        views.get_transfer,
        name='get_transfer'
    )
]
