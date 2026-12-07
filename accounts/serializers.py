from accounts.models import Account, Transfer
from rest_framework import serializers


class AccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = Account
        fields = ('id', 'name', 'balance_minor', 'currency', 'created_at', 'updated_at')


class AccountUpdateSerializer(AccountSerializer):
    class Meta(AccountSerializer.Meta):
        read_only_fields = ('balance_minor', 'currency')

    def update(self, instance, validated_data):
        instance.name = validated_data['name']
        # Not a full save(): that would write back the balance as it was when
        # this request read the account, undoing any transfer made since.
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
        fields = ('id', 'from_account', 'to_account', 'amount_minor', 'currency', 'created_at')
