from accounts.models import Account, BankTransaction, Transfer
from rest_framework import serializers


class AccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = Account
        fields = ('id', 'code', 'name', 'type', 'balance_minor', 'currency', 'created_at', 'updated_at')


class AccountUpdateSerializer(AccountSerializer):
    class Meta(AccountSerializer.Meta):
        read_only_fields = ('code', 'type', 'balance_minor', 'currency')

    def update(self, instance, validated_data):
        instance.name = validated_data['name']
        # Not a full save(): that would write back the balance as it was when
        # this request read the account, undoing any entry posted since.
        instance.save(update_fields=['name', 'updated_at'])
        return instance


class TransferRequestSerializer(serializers.Serializer):
    # Plain integers, not related fields: only the use case reads the
    # accounts, and it does so under a lock.
    from_account = serializers.IntegerField()
    to_account = serializers.IntegerField()
    amount_minor = serializers.IntegerField()


class TransferSerializer(serializers.ModelSerializer):
    class Meta:
        model = Transfer
        fields = ('id', 'from_account', 'to_account', 'amount_minor', 'currency', 'entry', 'created_at')


class TrialBalanceQuerySerializer(serializers.Serializer):
    as_of = serializers.DateField(required=False)


class TrialBalanceAccountSerializer(serializers.ModelSerializer):
    debit_minor = serializers.IntegerField()
    credit_minor = serializers.IntegerField()

    class Meta:
        model = Account
        fields = ('id', 'code', 'name', 'type', 'currency', 'debit_minor', 'credit_minor')


class TrialBalanceTotalSerializer(serializers.Serializer):
    currency = serializers.CharField()
    debit_minor = serializers.IntegerField()
    credit_minor = serializers.IntegerField()


class TrialBalanceSerializer(serializers.Serializer):
    as_of = serializers.DateField(allow_null=True)
    balanced = serializers.BooleanField()
    totals = TrialBalanceTotalSerializer(many=True)
    accounts = TrialBalanceAccountSerializer(many=True)


class BankLineSerializer(serializers.ModelSerializer):
    class Meta:
        model = BankTransaction
        fields = ('external_id', 'posted_on', 'amount_minor', 'description')

    def validate_amount_minor(self, value):
        if value == 0:
            raise serializers.ValidationError('A bank line cannot be for zero.')
        return value


class BankImportSerializer(serializers.Serializer):
    transactions = BankLineSerializer(many=True, allow_empty=False, max_length=5000)
