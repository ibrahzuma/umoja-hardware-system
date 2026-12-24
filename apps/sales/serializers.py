from rest_framework import serializers
from .models import (Sale, SaleItem, Transaction, Customer, Vehicle, Quotation,
                     QuotationItem, SalesReturn, SalesReturnLine, load_of)
from apps.inventory.models import Product
from .stock_guard import check_lines


def money_account(value, field='deposit_to'):
    """The cash book or bank ledger a payment went into, or None if not given.

    Only a live, postable cash/bank ledger will do — anything else would put
    the money somewhere the cash book cannot see it."""
    if value in (None, ''):
        return None
    from apps.finance.models import LedgerAccount
    pk = getattr(value, 'pk', value)
    ledger = (LedgerAccount.objects
              .filter(pk=pk, kind__in=LedgerAccount.MONEY_KINDS, is_group=False, is_active=True)
              .first())
    if ledger is None:
        raise serializers.ValidationError({field: 'Pick a cash book or bank account.'})
    return ledger

class VehicleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Vehicle
        fields = '__all__'

class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Customer
        fields = '__all__'

class SaleItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_weight = serializers.DecimalField(source='product.unit_weight', max_digits=10, decimal_places=2,
                                              read_only=True, allow_null=True)
    product_unit = serializers.CharField(source='product.get_unit_display', read_only=True)
    
    class Meta:
        model = SaleItem
        fields = '__all__'
        read_only_fields = ('sale', 'subtotal') 

class SaleSerializer(serializers.ModelSerializer):
    items_response = SaleItemSerializer(source='items', many=True, read_only=True)
    items = serializers.ListField(child=serializers.DictField(), write_only=True)
    payment_details = serializers.DictField(write_only=True, required=False)
    
    amount_paid = serializers.SerializerMethodField()
    balance = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    money_accounts = serializers.SerializerMethodField()
    accounts = serializers.SerializerMethodField()
    total_weight = serializers.SerializerMethodField()
    unweighed_items = serializers.SerializerMethodField()
    
    store_keeper_name = serializers.CharField(source='store_keeper.username', read_only=True)
    approved_by_name = serializers.CharField(source='approved_by.username', read_only=True)
    dispatch_manager_name = serializers.CharField(source='dispatch_manager.username', read_only=True)
    created_by_name = serializers.CharField(source='user.username', read_only=True)
    customer_tin = serializers.CharField(source='customer.tin', read_only=True, default='')
    customer_vrn = serializers.CharField(source='customer.vrn', read_only=True, default='')
    customer_phone = serializers.CharField(source='customer.phone', read_only=True, default='')
    customer_address = serializers.CharField(source='customer.address', read_only=True, default='')
    
    vehicle_details = VehicleSerializer(source='vehicle', read_only=True)
    godown_name = serializers.CharField(source='godown.name', read_only=True, default='')
    vehicle = serializers.PrimaryKeyRelatedField(
        queryset=Vehicle.objects.all(), required=False, allow_null=True
    )

    class Meta:
        model = Sale
        fields = [
            'id', 'invoice_number', 'status', 'branch', 'godown', 'godown_name', 'user','created_by_name',
            'customer', 'customer_name',
            'customer_tin', 'customer_vrn', 'customer_phone', 'customer_address',
            'lp_number', 'pi_number', 'order_number', 'salesperson_name',
            'total_amount', 'discount', 'total_weight', 'unweighed_items', 'created_at',
            'dispatched_at', 'items', 'items_response', 'payment_details',
            'amount_paid', 'balance', 'payment_status', 'money_accounts', 'accounts', 'approved_by', 'approved_by_name',
            'approved_at', 'dispatch_manager', 'dispatch_manager_name', 'store_keeper',
            'store_keeper_name', 'lorry_info', 'vehicle', 'vehicle_details'
        ]
        read_only_fields = ('total_amount', 'invoice_number', 'amount_paid', 'balance', 'payment_status', 'status', 'approved_at', 'dispatched_at')

    def get_amount_paid(self, obj):
        return sum(t.amount for t in obj.transactions.all())

    def get_balance(self, obj):
        return obj.total_amount - self.get_amount_paid(obj)

    def get_payment_status(self, obj):
        paid = self.get_amount_paid(obj)
        if paid >= obj.total_amount:
            return 'Paid'
        elif paid > 0:
            return 'Partial'
        return 'Credit'

    def get_money_accounts(self, obj):
        """Where the money was taken in: each income payment's method (Cash,
        Bank Transfer, …) and the cash book or bank ledger it went into
        (`deposit_to`). Empty for a pure credit sale. Used by the print slip."""
        out = []
        for t in obj.transactions.all():
            if t.transaction_type != 'income':
                continue
            out.append({
                'method': t.get_payment_method_display(),
                'account': t.deposit_to.name if t.deposit_to else '',
                'amount': str(t.amount),
            })
        return out

    def get_accounts(self, obj):
        """What Accounts has done with this sale (Sales Accounting). The till's
        "Paid" is only the seller's claim; money is in a cash book or bank only
        once the accountant posts it. Read off the prefetched ledger entry."""
        entry = next(iter(obj.ledger_entries.all()), None)
        if entry is None:
            return {'status': 'none'}
        voucher = next((v.number for v in entry.vouchers.all() if v.status == 'posted'), '')
        who = entry.posted_by
        return {
            'status': entry.status,                     # pending / queried / posted
            'payment_status': entry.payment_status,     # awaiting / confirmed
            'confirmed_amount': str(entry.confirmed_amount),
            'method': entry.get_confirmed_method_display() if entry.confirmed_method else '',
            'account': entry.confirmed_account.name if entry.confirmed_account else '',
            'reference': entry.confirmed_reference,
            'voucher': voucher,
            'posted_at': entry.posted_at.isoformat() if entry.posted_at else None,
            'posted_by': (who.get_full_name() or who.username) if who else '',
            'note': entry.note,
        }

    def get_total_weight(self, obj):
        """kg of every line whose weight is known (see `load_of`)."""
        return load_of(obj.items.all())[0]

    def get_unweighed_items(self, obj):
        """Products on the sale with no weight set — the load is at least
        `total_weight`, not exactly it."""
        return load_of(obj.items.all())[1]

    def validate(self, attrs):
        """Nothing is sold that is not there to sell.

        Enforced here rather than in a screen so it holds for the web POS, the
        Android app and anything else that posts a sale. Stock still leaves at
        dispatch — this only refuses to promise goods the branch does not have,
        counting what earlier undispatched sales have already spoken for.
        """
        # Sales Person — the counter staff's own name, required on a new sale
        # so the invoice always says who served the customer (the logged-in
        # user is often shared across several sellers). Leave it alone on
        # updates so historical sales keyed before this existed are untouched.
        if self.instance is None:
            seller = (attrs.get('salesperson_name') or '').strip()
            if not seller:
                raise serializers.ValidationError({
                    'salesperson_name': 'Enter the name of the sales person serving the customer.',
                })
            attrs['salesperson_name'] = seller

            # Back-dating the sale is admin-only, plus any staff an admin has
            # ticked for back-dating. Staff without the tick cannot slip a sale
            # back into a closed month. A date on today, or absent, is fine.
            created_at = attrs.get('created_at')
            if created_at is not None:
                from datetime import date as _date, datetime as _datetime
                from apps.users.permissions import may_backdate
                request = self.context.get('request')
                actor = getattr(request, 'user', None) if request is not None else None
                day = created_at.date() if isinstance(created_at, _datetime) else created_at
                if isinstance(day, _date) and day != _date.today() and not may_backdate(actor):
                    raise serializers.ValidationError({
                        'created_at': ('You are not allowed to back-date a sale. Leave the '
                                       'sale date on today, or ask an admin to tick your '
                                       '"may back-date" flag.'),
                    })

        # PI No. is unique across sales — a repeat is a keying mistake and
        # must be rejected rather than filed twice against the same supplier
        # bill.
        pi = (attrs.get('pi_number') or '').strip()
        if 'pi_number' in attrs:
            attrs['pi_number'] = pi
        # And it is required on every sale keyed in the browser. The Android
        # app (token login) has no PI No. box yet, so its sales are let through.
        if self._from_the_web() and not pi and (self.instance is None or 'pi_number' in attrs):
            raise serializers.ValidationError({'pi_number': 'PI No. is required.'})
        if pi:
            clash = Sale.objects.filter(pi_number__iexact=pi)
            if self.instance:
                clash = clash.exclude(pk=self.instance.pk)
            other = clash.first()
            if other is not None:
                raise serializers.ValidationError({
                    'pi_number': (f'PI No. "{pi}" is already on invoice '
                                  f'{other.invoice_number}.'),
                })

        items = attrs.get('items') or []
        for line in items:
            # The seller may change the price on a line; never below nothing.
            if line.get('price_at_sale') not in (None, ''):
                try:
                    price = float(line['price_at_sale'])
                except (TypeError, ValueError):
                    raise serializers.ValidationError({'items': ['A price is not a number.']})
                if price < 0:
                    raise serializers.ValidationError({'items': ['A price cannot be negative.']})
        payment = attrs.get('payment_details') or {}
        if payment.get('amount'):
            money_account(payment.get('account'), 'payment_details')
        branch = attrs.get('branch') or getattr(self.instance, 'branch', None)
        request = self.context.get('request')
        if request is not None and branch is not None:
            from apps.users.permissions import home_branch, home_godown
            home = home_branch(request.user)
            if home is not None and getattr(branch, 'pk', branch) != home.pk:
                raise serializers.ValidationError(
                    {'branch': f'You sell from {home.name} only.'})
            # Staff tied to a godown sell from it; others may name any godown
            # of the branch, or none (the branch's default).
            tied = home_godown(request.user)
            if tied is not None:
                if attrs.get('godown') not in (None, tied):
                    raise serializers.ValidationError({'godown': f'You sell from {tied.name} only.'})
                attrs['godown'] = tied
        godown = attrs.get('godown') or getattr(self.instance, 'godown', None)
        if godown is not None and branch is not None and godown.branch_id != getattr(branch, 'pk', branch):
            raise serializers.ValidationError({'godown': f'{godown.name} is not in that branch.'})
        # Checked after the branch/godown rules so their messages come first.
        if self.instance is None and not attrs.get('customer'):
            self._walk_in_pays_cash(items, attrs.get('discount'), payment)
        if not items or branch is None:
            return attrs

        problems = check_lines(
            branch.pk if hasattr(branch, 'pk') else branch,
            [(i.get('product'), i.get('quantity')) for i in items],
            exclude_sale_id=self.instance.pk if self.instance else None,
            godown=godown,
        )
        if problems:
            raise serializers.ValidationError({'items': problems})
        return attrs

    def _from_the_web(self):
        """True for a request signed in through the browser (session), not
        the Android app's token."""
        from rest_framework.authentication import SessionAuthentication
        request = self.context.get('request')
        return isinstance(getattr(request, 'successful_authenticator', None), SessionAuthentication)

    @staticmethod
    def _walk_in_pays_cash(items, discount, payment):
        """A walk-in customer is for cash sales only: a sale on credit — or with
        any part left unpaid — must name a registered customer, so somebody is
        on the books for the balance."""
        from decimal import Decimal, InvalidOperation
        message = ('A walk-in customer is for cash sales only. Pick a registered customer '
                   '(or add one with + New) to sell on credit.')
        if not items:
            return
        if (payment.get('method') or '') == 'credit':
            raise serializers.ValidationError({'customer': message})

        def dec(value, default='0'):
            try:
                return Decimal(str(value if value not in (None, '') else default))
            except (InvalidOperation, ValueError):
                return Decimal(default)

        prices = dict(Product.objects.filter(
            pk__in=[i.get('product') for i in items]).values_list('pk', 'price'))
        total = sum((dec(i.get('price_at_sale'), prices.get(i.get('product'), 0))
                     * dec(i.get('quantity')) for i in items), Decimal('0'))
        total -= min(max(dec(discount), Decimal('0')), total)
        if dec(payment.get('amount')) < total:
            raise serializers.ValidationError({'customer': message})

    def create(self, validated_data):
        from decimal import Decimal
        items_data = validated_data.pop('items')
        payment_data = validated_data.pop('payment_details', None)
        
        # Generate Invoice Number
        import uuid
        validated_data['invoice_number'] = str(uuid.uuid4())[:8].upper()
        validated_data['status'] = 'pending'

        # A walk-in sale may carry a typed name instead of a picked customer.
        # That name is kept on the sale as a reference only (`customer_name`) —
        # it is NOT turned into a sales.Customer and so never reaches the chart
        # of accounts. Only a customer the seller actually picks is linked and
        # put on file. To put a walk-in on the books, register them as a
        # customer first, then pick them.

        sale = Sale.objects.create(**validated_data)

        # Handle Subtotals ONLY (No stock deduction here anymore)
        total = Decimal('0.00')
        for item in items_data:
            product = Product.objects.get(id=item['product'])
            qty = int(item['quantity'])
            price = Decimal(str(item.get('price_at_sale', product.price)))

            subtotal = price * qty
            SaleItem.objects.create(sale=sale, product=product, quantity=qty, price_at_sale=price, subtotal=subtotal)
            total += subtotal

        # Apply the flat discount (never below zero).
        discount = Decimal(str(sale.discount or '0.00'))
        if discount < 0:
            discount = Decimal('0.00')
        if discount > total:
            discount = total
        sale.discount = discount
        sale.total_amount = total - discount
        sale.save()

        # Handle Payment
        if payment_data and payment_data.get('amount'):
            from .models import Transaction
            Transaction.objects.create(
                sale=sale,
                amount=payment_data['amount'],
                payment_method=payment_data.get('method', 'cash'),
                deposit_to=money_account(payment_data.get('account'), 'payment_details'),
                reference=str(payment_data.get('reference') or '')[:100],
                transaction_type='income'
            )

        return sale

class TransactionSerializer(serializers.ModelSerializer):
    deposit_to_name = serializers.CharField(source='deposit_to.name', read_only=True)

    class Meta:
        model = Transaction
        fields = '__all__'

    def validate_deposit_to(self, value):
        return money_account(value)

class QuotationItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_unit = serializers.CharField(source='product.get_unit_display', read_only=True)
    
    class Meta:
        model = QuotationItem
        fields = '__all__'
        read_only_fields = ('total_price',)

class QuotationSerializer(serializers.ModelSerializer):
    items = QuotationItemSerializer(many=True, read_only=True)
    customer_name_display = serializers.CharField(source='customer.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)

    class Meta:
        model = Quotation
        fields = '__all__'
        read_only_fields = ('created_at', 'total_amount', 'created_by')


class SalesReturnLineSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='sale_item.product.name', read_only=True)
    product_unit = serializers.CharField(source='sale_item.product.get_unit_display', read_only=True)
    sold_quantity = serializers.IntegerField(source='sale_item.quantity', read_only=True)

    class Meta:
        model = SalesReturnLine
        fields = ('id', 'sale_item', 'product_name', 'product_unit',
                  'sold_quantity', 'quantity', 'unit_price', 'total')
        read_only_fields = ('total',)


class SalesReturnSerializer(serializers.ModelSerializer):
    """Read-only view of a return. Creation goes through the ViewSet's
    create() which calls `returns.post_return`, so the line data is validated
    against the sale as part of posting rather than via a nested writer."""
    lines = SalesReturnLineSerializer(many=True, read_only=True)
    sale_invoice_number = serializers.CharField(source='sale.invoice_number', read_only=True)
    customer_name = serializers.CharField(source='sale.customer_name', read_only=True)
    refund_method_display = serializers.CharField(source='get_refund_method_display', read_only=True)
    refund_account_name = serializers.CharField(source='refund_account.name', read_only=True, default='')
    godown_name = serializers.CharField(source='godown.name', read_only=True, default='')
    voucher_number = serializers.CharField(source='voucher.number', read_only=True, default='')
    voucher_id = serializers.IntegerField(source='voucher.id', read_only=True, default=None)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)

    class Meta:
        model = SalesReturn
        fields = ('id', 'return_number', 'return_date', 'sale', 'sale_invoice_number',
                  'customer_name', 'reason', 'refund_method', 'refund_method_display',
                  'refund_account', 'refund_account_name', 'godown', 'godown_name',
                  'total_amount', 'voucher', 'voucher_id', 'voucher_number', 'status',
                  'created_by', 'created_by_name', 'created_at', 'lines')
        read_only_fields = fields
