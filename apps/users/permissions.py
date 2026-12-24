from rest_framework import permissions


# Roles that work across every shop: they oversee, approve, or keep the books.
ALL_SHOP_ROLES = ('admin', 'manager', 'accountant', 'sales_credit_manager')


def home_branch(user):
    """The one shop this user sells from, or None when they work across all.

    Admins, managers, the accountant and the Sales & Credit Manager see every
    shop. Everyone else with a shop set on their user record is tied to it:
    the POS opens on it and cannot be switched, a sale for another shop is
    refused, and the sales lists show that shop's sales only. A user with no
    shop set is not restricted — give them one to tie them to it.
    """
    if not (user and user.is_authenticated) or is_privileged(user):
        return None
    if (getattr(user, 'role', '') in ALL_SHOP_ROLES
            or getattr(user, 'is_accountant', False) or getattr(user, 'is_sales_manager', False)
            or user.groups.filter(name__in=['Manager', 'manager']).exists()):
        return None
    return getattr(user, 'branch', None)


def home_godown(user):
    """The godown or shop this user sells from, or None. Only someone tied to
    a branch can be tied to a godown, and only to one in that branch."""
    branch = home_branch(user)
    godown = getattr(user, 'godown', None) if branch is not None else None
    if godown is None or godown.branch_id != branch.pk or not godown.is_active:
        return None
    return godown


def is_privileged(user):
    """Top-level access. Django superusers and the in-app 'admin' role can use
    every endpoint — they oversee the whole system. Keep this the single source
    of truth so individual role permissions don't each re-implement it."""
    return bool(
        user and user.is_authenticated
        and (user.is_superuser or getattr(user, 'is_admin_role', False))
    )


def may_backdate(user):
    """Who may key an old date on a sale, dispatch or purchase order.

    Admins and superusers always may (`is_privileged`). Any other user whose
    `can_backdate` flag an admin has ticked in User Management may too. Staff
    without the flag cannot slip a sale back into a closed month. One helper,
    used by the serializers, the views and the template `{% if %}`s — so the
    rule can never drift between the API and the UI."""
    if is_privileged(user):
        return True
    return bool(user and user.is_authenticated and getattr(user, 'can_backdate', False))


class _RolePermission(permissions.BasePermission):
    """Base for role-scoped API access.

    A request is allowed when the user is privileged (superuser/admin) OR has
    any of the User boolean role-properties named in `allowed`. Subclasses only
    declare `allowed`, so admins never get locked out of a specialist endpoint.
    """
    allowed = ()

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        if is_privileged(user):
            return True
        return any(getattr(user, prop, False) for prop in self.allowed)


class _ReadAnyWriteRole(_RolePermission):
    """Any authenticated user may read; only privileged users or the listed
    roles may write. For shared, non-sensitive resources that several
    workspaces need to *see* but only some may edit (mirrors how DRF's
    DjangoModelPermissions already leaves GET open across the app)."""
    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        if request.method in permissions.SAFE_METHODS:
            return True
        return super().has_permission(request, view)


class IsAdminOrSuperUser(_RolePermission):
    allowed = ()


class IsManager(_RolePermission):
    allowed = ('is_manager',)


class IsAccountant(_RolePermission):
    allowed = ('is_accountant',)


class IsStoreManager(_RolePermission):
    allowed = ('is_store_manager',)


class IsSales(_RolePermission):
    allowed = ('is_sales_rep', 'is_manager')


class IsStockController(_RolePermission):
    allowed = ('is_stock_controller',)


class IsAfisaUgavi(_RolePermission):
    allowed = ('is_procurement_officer',)


class IsStoreKeeper(_RolePermission):
    allowed = ('is_store_keeper',)


class CanManageFleet(_RolePermission):
    """Truck pages live in both the Afisa Ugavi and Store Manager workspaces;
    managers oversee operations — so all of them may add/allocate trucks."""
    allowed = ('is_manager', 'is_store_manager', 'is_procurement_officer')


class CanHandleGRN(_RolePermission):
    """Goods Received Notes: stock controllers raise them, store keepers verify
    them — both workspaces link to the GRN screens."""
    allowed = ('is_stock_controller', 'is_store_keeper')


class CanRecordSupplierPayment(_RolePermission):
    """Paying a supplier is the cash desk's job and nobody else's.

    Afisa Ugavi raises the order; the cashier settles it. Keeping the two apart
    means the person who commits the company to a purchase is not also the
    person who pays it out. Admins keep blanket access via `is_privileged`.
    Mirrored by `apps/finance/views.py::can_record_supplier_payment`, which
    gates the screen."""
    allowed = ('is_cashier',)


class CanHandleSalesReturn(_RolePermission):
    """Who can file a sales return: the accountant (it hits the books), the
    cashier (they pay the refund out) and admins. The seller does not: a
    return is a correction to a sale they already made."""
    allowed = ('is_accountant', 'is_cashier')


class CanHandleCash(_RolePermission):
    """The cashier's own registers — petty cash and other payments.

    The accountant is included because they reconcile the float and answer for
    the money; the cashier only ever holds it. One class for both registers so
    the Cashier menu can never offer a screen that then returns 403."""
    allowed = ('is_cashier', 'is_accountant')


class CanManagePurchaseOrders(_ReadAnyWriteRole):
    """Afisa Ugavi (and admins) create/edit purchase orders; receiving roles
    (stock controller, store keeper) must be able to read them to raise GRNs."""
    allowed = ('is_procurement_officer',)


class CanManageVehicles(_ReadAnyWriteRole):
    """Sales reps and managers manage the delivery fleet; store keepers and
    other dispatch staff need to read vehicles for loading/offloading."""
    allowed = ('is_sales_rep', 'is_manager', 'is_store_manager')


class CanApproveSales(_RolePermission):
    """Approving/declining pending sales orders is a supervisory action: the
    Sales & Credit Manager (is_sales_manager) and general managers, plus
    admins. Deliberately NOT sales reps, who raise the orders."""
    allowed = ('is_sales_manager', 'is_manager')
