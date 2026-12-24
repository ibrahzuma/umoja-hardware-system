from django.db import models
from django.conf import settings
from django.utils import timezone
from simple_history.models import HistoricalRecords

class Customer(models.Model):
    name = models.CharField(max_length=200)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    # Kept as free text, not validated as a number, so the operator may key
    # them with the usual dashes/spaces they are written with on invoices.
    tin = models.CharField('TIN', max_length=30, blank=True)
    vrn = models.CharField('VRN', max_length=30, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

class Vehicle(models.Model):
    TYPES = (
        ('lorry', 'Lorry'),
        ('van', 'Van'),
        ('pickup', 'Pickup'),
        ('truck', 'Truck'),
        ('bike', 'Motorbike'),
        ('other', 'Other'),
    )
    STATUSES = (
        ('active', 'Active'),
        ('busy', 'In Transit'),
        ('maintenance', 'Maintenance'),
        ('inactive', 'Inactive'),
    )
    registration_number = models.CharField(max_length=20, unique=True)
    driver_name = models.CharField(max_length=100)
    vehicle_type = models.CharField(max_length=20, choices=TYPES, default='lorry')
    status = models.CharField(max_length=20, choices=STATUSES, default='active', db_index=True)
    capacity = models.DecimalField(max_digits=10, decimal_places=2, default=0.00, help_text="Carrying capacity in kg")
    current_mileage = models.DecimalField(max_digits=10, decimal_places=1, default=0.0)
    last_condition = models.CharField(max_length=200, blank=True, help_text="Condition recorded at last return")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.registration_number} ({self.driver_name})"

class Sale(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('partial', 'Partly Delivered'),
        ('dispatched', 'Dispatched'),
        ('cancelled', 'Cancelled'),
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    
    # Approval info
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_sales')
    approved_at = models.DateTimeField(null=True, blank=True)
    dispatch_manager = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='managed_dispatches')
    
    # Delivery info
    store_keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_deliveries')
    vehicle = models.ForeignKey(Vehicle, on_delete=models.SET_NULL, null=True, blank=True, related_name='deliveries')
    lorry_info = models.CharField(max_length=100, blank=True)
    
    invoice_number = models.CharField(max_length=50, unique=True)
    branch = models.ForeignKey('inventory.Branch', on_delete=models.CASCADE, related_name='sales')
    # The godown or shop the goods leave from (blank: the branch's default).
    godown = models.ForeignKey('inventory.Godown', on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='sales')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='sales')
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name='sales')
    customer_name = models.CharField(max_length=100, blank=True, default="Walk-in Customer")
    # Reference numbers kept against the sale and printed on the invoice. LP is
    # the loading/picking slip; PI and Order are written on the paper document.
    lp_number = models.CharField("LP No.", max_length=50, blank=True)
    pi_number = models.CharField("PI No.", max_length=50, blank=True)
    order_number = models.CharField("Order No.", max_length=50, blank=True)
    # Who actually served the customer at the counter. `user` is the logged-in
    # cashier — several sellers often share one login — so the person on the
    # invoice is captured in their own right.
    salesperson_name = models.CharField("Sales Person", max_length=100, blank=True, default='')
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00,
                                   help_text="Flat discount applied to this sale")
    # Defaults to now, but editable so an admin can key an old sale in with its
    # real date (the books' Sales voucher is then dated on the sale).
    created_at = models.DateTimeField(default=timezone.now)
    # The day the goods actually left the shelf. Set when the Store Keeper
    # presses Dispatch; an admin may back-date it to the real day. Null until
    # dispatched.
    dispatched_at = models.DateTimeField(null=True, blank=True)
    history = HistoricalRecords()

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"Invoice #{self.invoice_number}"

def load_of(items):
    """The weight of a set of sale lines, for the vehicle check.

    Returns (kg, missing): the kg of every line whose weight is known, and the
    names of the products whose weight is not — so a screen can say "at least
    2,840 kg" rather than pass a load it has only partly weighed. Services are
    never loaded onto a truck and are left out of both.
    """
    from decimal import Decimal
    total, missing = Decimal('0'), []
    for item in items:
        product = item.product
        if getattr(product, 'product_type', 'product') == 'service':
            continue
        per_unit = product.unit_weight
        if per_unit is None:
            if product.name not in missing:
                missing.append(product.name)
            continue
        total += per_unit * item.quantity
    return total, missing


class SaleItem(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('inventory.Product', on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()
    # How much of this line has actually gone out. A sale may be delivered in
    # rounds (deliver a few items now, the rest collected later): each dispatch
    # round adds to this, stock leaves only for what is delivered, and the sale
    # is fully `dispatched` only once every line is complete. Stays 0 until the
    # first dispatch; equals `quantity` for a sale delivered in full.
    delivered_quantity = models.PositiveIntegerField(default=0)
    price_at_sale = models.DecimalField(max_digits=10, decimal_places=2)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2)
    commission_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)

    @property
    def outstanding_quantity(self):
        """Still to be delivered on this line (never below zero)."""
        return max((self.quantity or 0) - (self.delivered_quantity or 0), 0)

    def save(self, *args, **kwargs):
        self.subtotal = self.quantity * self.price_at_sale
        
        # Calculate commission if not already set (to preserve historical data if category rate changes)
        if self.commission_amount == 0 and self.product.category.commission_percentage > 0:
            commission_rate = self.product.category.commission_percentage / 100
            self.commission_amount = self.subtotal * commission_rate
            
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.product.name} x {self.quantity}"

class SaleItemDelivery(models.Model):
    """One dispatch round of one sale line: how many went out, and when.

    `SaleItem.delivered_quantity` is the running total; this keeps each round
    with its own date, so a part order delivered over several days shows on
    each day it moved (Reports -> Delivery by Item). Written by dispatch only.
    """
    item = models.ForeignKey(SaleItem, on_delete=models.CASCADE, related_name='deliveries')
    quantity = models.PositiveIntegerField()
    delivered_at = models.DateTimeField(default=timezone.now, db_index=True)
    store_keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                     blank=True, related_name='+')
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                    blank=True, related_name='+')

    class Meta:
        ordering = ['delivered_at', 'id']

    def __str__(self):
        return f"{self.item} - {self.quantity} on {self.delivered_at:%Y-%m-%d}"


class Transaction(models.Model):
    PAYMENT_METHODS = (
        ('cash', 'Cash'),
        ('credit', 'Credit'),
        ('bank', 'Bank Transfer'),
        ('mobile', 'Mobile Money'),
    )
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name='transactions', null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHODS, default='cash')
    reference = models.CharField(max_length=100, blank=True)
    # The cash book or bank account the money went into, picked by whoever took
    # it. Sales Accounting posts the sale's receipt to this ledger.
    deposit_to = models.ForeignKey('finance.LedgerAccount', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='till_receipts',
                                   limit_choices_to={'kind__in': ('cash', 'bank'), 'is_group': False})
    created_at = models.DateTimeField(auto_now_add=True)
    
    # Can also be used for generic income/outcome if we expand
    transaction_type = models.CharField(max_length=10, default='income', choices=(('income', 'Income'), ('expense', 'Expense')))

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.payment_method} - {self.amount}"

class Quotation(models.Model):
    STATUS_CHOICES = (
        ('draft', 'Draft'),
        ('sent', 'Sent'),
        ('converted', 'Converted to Sale'),
        ('expired', 'Expired'),
    )
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name='quotations')
    customer_name = models.CharField(max_length=100, blank=True, default="Walk-in Customer")
    created_at = models.DateTimeField(auto_now_add=True)
    valid_until = models.DateField(null=True, blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    branch = models.ForeignKey('inventory.Branch', on_delete=models.CASCADE)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"Quote #{self.id} - {self.customer_name}"

class QuotationItem(models.Model):
    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('inventory.Product', on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    total_price = models.DecimalField(max_digits=12, decimal_places=2)

    def save(self, *args, **kwargs):
        self.total_price = self.quantity * self.unit_price
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.product.name} ({self.quantity})"


class SalesReturn(models.Model):
    """A customer returns items against a sale.

    Writes a Journal voucher — Dr Sales Revenue, Cr the customer (credit note)
    or Cr the cash/bank ledger (cash refund) — and puts the returned items
    back into the godown they came from. One return can cover several lines
    of the sale; several returns can be filed against the same sale, provided
    the running total does not exceed what was sold.
    """
    REFUND_METHODS = (
        ('credit', 'Credit Note (sits on the customer ledger)'),
        ('cash', 'Cash Refund'),
        ('bank', 'Bank Transfer'),
        ('mobile', 'Mobile Money'),
        ('cheque', 'Cheque'),
    )
    STATUSES = (
        ('posted', 'Posted'),
        ('cancelled', 'Cancelled'),
    )
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name='returns')
    return_number = models.CharField(max_length=20, unique=True, editable=False)
    return_date = models.DateField(default=timezone.localdate)
    reason = models.TextField(blank=True, help_text="Why the goods were returned")
    refund_method = models.CharField(max_length=10, choices=REFUND_METHODS, default='credit')
    refund_account = models.ForeignKey('finance.LedgerAccount', null=True, blank=True,
                                       on_delete=models.PROTECT, related_name='+',
                                       help_text="The cash book or bank the refund went out of "
                                                 "(blank for a credit note)")
    godown = models.ForeignKey('inventory.Godown', null=True, blank=True, on_delete=models.PROTECT,
                               related_name='+', help_text="Where the returned stock goes back to")
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    voucher = models.ForeignKey('finance.Voucher', null=True, blank=True,
                                on_delete=models.SET_NULL, related_name='+')
    status = models.CharField(max_length=10, choices=STATUSES, default='posted', db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                   related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-return_date', '-id']

    def __str__(self):
        return f"{self.return_number} — {self.sale.invoice_number}"

    def save(self, *args, **kwargs):
        if not self.return_number:
            last = SalesReturn.objects.order_by('-id').first()
            next_id = (last.id if last else 0) + 1
            self.return_number = f"SR-{next_id:05d}"
        super().save(*args, **kwargs)


class SalesReturnLine(models.Model):
    sales_return = models.ForeignKey(SalesReturn, on_delete=models.CASCADE, related_name='lines')
    sale_item = models.ForeignKey(SaleItem, on_delete=models.PROTECT, related_name='returns')
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    total = models.DecimalField(max_digits=12, decimal_places=2)

    def save(self, *args, **kwargs):
        self.total = (self.unit_price or 0) * (self.quantity or 0)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.sale_item.product.name} x {self.quantity}"
