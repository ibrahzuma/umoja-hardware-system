from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
    ROLE_CHOICES = (
        ('admin', 'Admin'),
        ('manager', 'Manager'),
        ('staff', 'Staff'),
        ('afisa_ugavi', 'Afisa Ugavi'),
        ('stock_controller', 'Stock Controller'),
        ('sales_rep', 'Sales Representative'),
        ('store_manager', 'Store Manager'),
        ('accountant', 'Accountant'),
        ('store_keeper', 'Store Keeper'),
        ('hr_officer', 'HR Officer'),
        ('hr_manager', 'HR Manager'),
        ('sales_credit_manager', 'Sales & Credit Manager'),
        ('cashier', 'Cashier'),
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='staff')
    branch = models.ForeignKey('inventory.Branch', on_delete=models.SET_NULL, null=True, blank=True, related_name='users')
    # Staff tied to a branch can also be tied to one godown or shop in it.
    godown = models.ForeignKey('inventory.Godown', on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='users')
    # A per-user grant that lets a non-admin key an old date — on a POS sale, a
    # dispatch, a purchase order, a purchase. Admins / superusers may always
    # back-date (see users.permissions.may_backdate); this flag is for the
    # named staff an admin wants to trust with the same.
    can_backdate = models.BooleanField(
        default=False,
        help_text=("Let this user key an old date on sales, deliveries and "
                   "purchase orders. Admins and superusers may always back-date."))

    @property
    def is_manager(self):
        return self.role == 'manager' or self.groups.filter(name__in=['Manager', 'Store Manager', 'manager']).exists()

    @property
    def is_admin_role(self):
        return self.role == 'admin' or self.groups.filter(name__in=['Admin', 'admin']).exists()

    @property
    def is_sales_manager(self):
        return self.role == 'sales_credit_manager' or self.groups.filter(
            name__in=['Sales Manager', 'sales_manager', 'Sales & Credit Manager']
        ).exists()

    @property
    def is_procurement_officer(self):
        return self.role == 'afisa_ugavi' or self.groups.filter(name__in=['Afisa Ugavi', 'Procurement Officer']).exists()

    @property
    def is_stock_controller(self):
        return self.role == 'stock_controller' or self.groups.filter(name__in=['Stock Controller', 'stock_controller']).exists()

    @property
    def is_sales_rep(self):
        return self.role == 'sales_rep' or self.groups.filter(name__in=['Sales Representative', 'Sales Rep']).exists()

    @property
    def is_store_manager(self):
        return self.role == 'store_manager' or self.groups.filter(name__in=['Store Manager']).exists()

    @property
    def is_accountant(self):
        return self.role == 'accountant' or self.groups.filter(name__in=['Accountant']).exists()

    @property
    def is_cashier(self):
        return self.role == 'cashier' or self.groups.filter(name__in=['Cashier']).exists()

    @property
    def is_store_keeper(self):
        return self.role == 'store_keeper' or self.groups.filter(name__in=['Store Keeper']).exists()

    @property
    def is_hr(self):
        return self.role in ('hr_officer', 'hr_manager') or self.groups.filter(
            name__in=['HR Officer', 'HR Manager']
        ).exists()

    @property
    def can_view_reports(self):
        """Who may open the Reports section (stock in vs out, and friends).

        Everyone who answers for goods or for money: the office, the people who
        move the stock, and the people who account for it. One predicate, used
        by both the sidebar and the report views, so the menu can never offer a
        screen that then returns 403.
        """
        return (
            self.is_superuser
            or self.is_admin_role
            or self.is_manager
            or self.is_accountant
            or self.is_stock_controller
            or self.is_store_manager
            or self.is_store_keeper
            or self.is_procurement_officer
            or self.is_sales_manager
        )

    def __str__(self):
        return f"{self.username} ({self.role})"
