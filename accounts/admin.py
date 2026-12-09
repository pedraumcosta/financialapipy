from django.contrib import admin

from accounts.models import Account, BankTransaction, JournalEntry, JournalLine, Transfer


class ReadOnly:
    """Everything here is changed through the API and its use cases, never by hand."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Account)
class AccountAdmin(ReadOnly, admin.ModelAdmin):
    list_display = ('id', 'code', 'name', 'type', 'balance_minor', 'currency')
    list_filter = ('type', 'currency')
    search_fields = ('name', 'code')


class JournalLineInline(ReadOnly, admin.TabularInline):
    model = JournalLine
    fields = ('account', 'debit_minor', 'credit_minor', 'currency')
    extra = 0


@admin.register(JournalEntry)
class JournalEntryAdmin(ReadOnly, admin.ModelAdmin):
    list_display = ('id', 'entry_date', 'memo', 'posted_by', 'posted_at', 'reverses')
    list_select_related = ('posted_by',)
    date_hierarchy = 'entry_date'
    search_fields = ('memo',)
    inlines = [JournalLineInline]


@admin.register(Transfer)
class TransferAdmin(ReadOnly, admin.ModelAdmin):
    list_display = ('id', 'from_account', 'to_account', 'amount_minor', 'currency', 'created_at')


@admin.register(BankTransaction)
class BankTransactionAdmin(ReadOnly, admin.ModelAdmin):
    list_display = ('id', 'bank_account', 'external_id', 'posted_on', 'amount_minor', 'matched_entry')
    list_filter = ('posted_on',)
