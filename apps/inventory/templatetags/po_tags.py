"""{% awaiting_arrival %} — the warning that part of a purchase order is still
on its way: a part delivery was received and the balance is owed."""

from django import template

register = template.Library()


def _may_see(user):
    return bool(user and user.is_authenticated and (
        user.is_superuser or user.is_admin_role or user.is_manager
        or user.is_procurement_officer or user.is_store_manager
        or user.is_stock_controller or user.is_store_keeper))


def orders_awaiting_arrival(user=None):
    """Orders with a part delivery in stock and the rest still owed, each
    with its outstanding lines. Narrowed to the user's shop if they have one."""
    from apps.inventory.models import PurchaseOrder
    qs = (PurchaseOrder.objects.filter(status='partial')
          .select_related('supplier', 'branch').prefetch_related('items__product')
          .order_by('order_date', 'id'))
    if user is not None:
        from apps.users.permissions import home_branch
        branch = home_branch(user)
        if branch is not None:
            qs = qs.filter(branch=branch)
    out = []
    for po in qs:
        waiting = [it for it in po.items.all() if it.outstanding > 0]
        if waiting:
            out.append({'po': po, 'waiting': waiting})
    return out


@register.inclusion_tag('inventory/partials/awaiting_arrival.html', takes_context=True)
def awaiting_arrival(context):
    request = context.get('request')
    user = getattr(request, 'user', None)
    if not _may_see(user):
        return {'orders': []}
    return {'orders': orders_awaiting_arrival(user), 'user': user}
