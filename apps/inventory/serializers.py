from .models import Branch, Godown, Category, Product, Stock,Purchase, Supplier, StockTransfer, PurchaseOrder, PurchaseOrderItem, Truck, TruckAllocation, StockAdjustment, GoodsReceivedNote, GRNItem, Driver, TruckMaintenance, TruckCost, DeliveryCheck, DeliveryCheckItem
from rest_framework import serializers

class BranchSerializer(serializers.ModelSerializer):
    class Meta:
        model = Branch
        fields = '__all__'

class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = '__all__'

class ProductSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    unit_display = serializers.CharField(source='get_unit_display', read_only=True)
    unit_weight = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True, allow_null=True)
    opening_stock = serializers.IntegerField(write_only=True, required=False, default=0)
    low_stock_threshold = serializers.IntegerField(write_only=True, required=False, default=10)
    
    class Meta:
        model = Product
        fields = ['id', 'name', 'sku', 'product_type', 'unit', 'unit_display', 'unit_weight', 'category', 'category_name', 'price', 'cost', 'weight', 'description', 'created_at', 'opening_stock', 'low_stock_threshold']

    def create(self, validated_data):
        opening_stock = validated_data.pop('opening_stock', 0)
        low_stock_val = validated_data.pop('low_stock_threshold', 10)
        
        product = Product.objects.create(**validated_data)
        
        # Opening stock goes into the first branch's default godown.
        from .stock import stock_row
        branch = Branch.objects.order_by('id').first() or Branch.objects.create(name="Main Branch")
        row = stock_row(product, branch=branch)
        row.quantity = opening_stock or 0
        row.low_stock_threshold = low_stock_val
        row.save()
        return product

class GodownSerializer(serializers.ModelSerializer):
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    stock_lines = serializers.SerializerMethodField()

    class Meta:
        model = Godown
        fields = ['id', 'branch', 'branch_name', 'name', 'kind', 'kind_display', 'is_default',
                  'is_active', 'stock_lines', 'created_at']
        read_only_fields = ('created_at',)

    def get_stock_lines(self, obj):
        """How many products it holds any of."""
        return obj.stocks.exclude(quantity=0).count()

    def validate(self, attrs):
        branch = attrs.get('branch') or getattr(self.instance, 'branch', None)
        name = (attrs.get('name') or getattr(self.instance, 'name', '')).strip()
        if not name:
            raise serializers.ValidationError({'name': 'Give the godown a name.'})
        attrs['name'] = name
        clash = Godown.objects.filter(branch=branch, name__iexact=name)
        if self.instance:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError({'name': f'{branch} already has a godown called {name}.'})
        if self.instance and 'branch' in attrs and attrs['branch'] != self.instance.branch \
                and self.instance.stocks.exclude(quantity=0).exists():
            raise serializers.ValidationError(
                {'branch': 'This godown holds stock; it cannot move to another branch.'})
        if attrs.get('is_active') is False and (self.instance and self.instance.is_default):
            raise serializers.ValidationError({'is_active': 'The default godown cannot be switched off.'})
        return attrs


class StockSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    product_sku = serializers.CharField(source='product.sku', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    godown_name = serializers.CharField(source='godown.name', read_only=True, default='')

    class Meta:
        model = Stock
        fields = '__all__'

class SupplierSerializer(serializers.ModelSerializer):
    class Meta:
        model = Supplier
        fields = '__all__'

class PurchaseSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)

    class Meta:
        model = Purchase
        fields = '__all__'
        read_only_fields = ('total_cost',)   # computed from quantity * unit_cost

class StockTransferSerializer(serializers.ModelSerializer):
    from_godown_name = serializers.CharField(source='from_godown.name', read_only=True, default='')
    to_godown_name = serializers.CharField(source='to_godown.name', read_only=True, default='')
    product_name = serializers.CharField(source='product.name', read_only=True)
    from_branch_name = serializers.CharField(source='from_branch.name', read_only=True)
    to_branch_name = serializers.CharField(source='to_branch.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True, default='')

    class Meta:
        model = StockTransfer
        fields = '__all__'
        read_only_fields = ('created_by', 'batch')

class StockAdjustmentSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    godown_name = serializers.CharField(source='godown.name', read_only=True, default='')

    def validate(self, attrs):
        godown, branch = attrs.get('godown'), attrs.get('branch')
        if godown is not None and branch is not None and godown.branch_id != branch.pk:
            raise serializers.ValidationError({'godown': f'{godown.name} is not in that branch.'})
        return attrs
    user_name = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = StockAdjustment
        fields = '__all__'
        read_only_fields = ('user', 'created_at')

class PurchaseOrderItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    outstanding = serializers.IntegerField(read_only=True)

    class Meta:
        model = PurchaseOrderItem
        fields = '__all__'
        read_only_fields = ('total_cost', 'received_quantity')


class DeliveryCheckItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='item.product.name', read_only=True)
    unit = serializers.CharField(source='item.unit', read_only=True)
    shortfall = serializers.IntegerField(read_only=True)

    class Meta:
        model = DeliveryCheckItem
        fields = '__all__'


class DeliveryCheckSerializer(serializers.ModelSerializer):
    """One delivery round: what was counted, who explained a shortfall and what
    the Admin decided about it."""
    lines = DeliveryCheckItemSerializer(many=True, read_only=True)
    checked_by_name = serializers.CharField(source='checked_by.username', read_only=True)
    decided_by_name = serializers.CharField(source='decided_by.username', read_only=True)
    decision_label = serializers.CharField(source='get_decision_display', read_only=True)

    class Meta:
        model = DeliveryCheck
        fields = '__all__'


class PurchaseOrderSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source='supplier.name', read_only=True)
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)
    decided_by_name = serializers.CharField(source='decided_by.username', read_only=True)
    items = PurchaseOrderItemSerializer(many=True, read_only=True)
    checks = DeliveryCheckSerializer(many=True, read_only=True)
    # Accept all line items in one request when creating the order.
    items_input = serializers.ListField(
        child=serializers.DictField(), write_only=True, required=False
    )

    godown_name = serializers.CharField(source='godown.name', read_only=True, default='')

    class Meta:
        model = PurchaseOrder
        fields = '__all__'
        read_only_fields = ('created_by', 'created_at', 'updated_at', 'total_amount',
                            'checked_by', 'checked_at', 'has_discrepancy', 'store_note',
                            'afisa_comment', 'decided_by', 'decided_at', 'admin_note')

    def validate(self, attrs):
        attrs = super().validate(attrs)
        godown = attrs.get('godown', getattr(self.instance, 'godown', None))
        branch = attrs.get('branch', getattr(self.instance, 'branch', None))
        if godown is not None and branch is not None and godown.branch_id != branch.pk:
            raise serializers.ValidationError({'godown': f'{godown.name} is not in that branch.'})
        return attrs

    def create(self, validated_data):
        from decimal import Decimal
        items = validated_data.pop('items_input', [])
        po = PurchaseOrder.objects.create(**validated_data)
        for it in items:
            pid = it.get('product')
            qty = int(it.get('quantity') or 0)
            cost = Decimal(str(it.get('unit_cost') or 0))
            if pid and qty > 0:
                PurchaseOrderItem.objects.create(
                    purchase_order=po, product_id=pid, quantity=qty, unit_cost=cost,
                    unit=(it.get('unit') or 'pcs')
                )
        po.total_amount = sum((i.total_cost for i in po.items.all()), Decimal('0'))
        po.save()
        return po

class TruckSerializer(serializers.ModelSerializer):
    class Meta:
        model = Truck
        fields = '__all__'

class TruckAllocationSerializer(serializers.ModelSerializer):
    truck_reg = serializers.CharField(source='truck.registration_number', read_only=True)
    po_ref = serializers.CharField(source='purchase_order.__str__', read_only=True)

    class Meta:
        model = TruckAllocation
        fields = '__all__'

class GRNItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    
    class Meta:
        model = GRNItem
        fields = '__all__'

class GoodsReceivedNoteSerializer(serializers.ModelSerializer):
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True)
    items = GRNItemSerializer(many=True, read_only=True)
    po_ref = serializers.CharField(source='purchase_order.__str__', read_only=True)

    class Meta:
        model = GoodsReceivedNote
        fields = '__all__'
        read_only_fields = ('created_by', 'received_date')

class DriverSerializer(serializers.ModelSerializer):
    class Meta:
        model = Driver
        fields = '__all__'

class TruckMaintenanceSerializer(serializers.ModelSerializer):
    truck_reg = serializers.CharField(source='truck.registration_number', read_only=True)
    performed_by_name = serializers.CharField(source='recorded_by.username', read_only=True)

    class Meta:
        model = TruckMaintenance
        fields = '__all__'
        read_only_fields = ('recorded_by',)

class TruckCostSerializer(serializers.ModelSerializer):
    truck_reg = serializers.CharField(source='truck.registration_number', read_only=True)
    cost_type_display = serializers.CharField(source='get_cost_type_display', read_only=True)
    recorded_by_name = serializers.CharField(source='recorded_by.username', read_only=True)
    allocation_ref = serializers.CharField(source='allocation.__str__', read_only=True)

    class Meta:
        model = TruckCost
        fields = '__all__'
        read_only_fields = ('recorded_by',)
