"""Post a sales return — stock goes back and the books are corrected.

A `SalesReturn` is one act, like the accountant's Post on a sale: it writes a
Journal voucher — Dr Sales Revenue for the returned amount, Cr the money that
went out (cash refund) or the customer's own ledger (credit note) — and puts
the returned units back into the godown they came from. A StockAdjustment
row per line makes the move visible in the inventory audit trail.

The whole thing runs inside one `atomic()`: if any part is refused — the
books, a line over-returned, the godown rejected — nothing is kept.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from apps.inventory.stock import add_stock
from apps.inventory.models import StockAdjustment

from .models import Sale, SaleItem, SalesReturn, SalesReturnLine


_CASH_METHODS = {'cash'}
_BANK_METHODS = {'bank', 'mobile', 'cheque'}


def returned_quantity(sale_item):
    """How many of a line have already been returned on earlier returns."""
    agg = (SalesReturnLine.objects.filter(sale_item=sale_item,
                                          sales_return__status='posted')
           .aggregate(total=Sum('quantity')))
    return int(agg['total'] or 0)


def returnable_quantity(sale_item):
    """What's still open to return on a line — the lesser of sold or dispatched,
    minus what's already been returned on earlier returns. A sale not yet
    dispatched cannot be returned (nothing has actually left the shelves)."""
    out = min(sale_item.quantity or 0, sale_item.delivered_quantity or 0)
    return max(out - returned_quantity(sale_item), 0)


@transaction.atomic
def post_return(*, sale, lines, refund_method, refund_account, godown, reason, user,
                return_date=None, request=None):
    """Create and post a SalesReturn in one transaction.

    `lines`: list of {'sale_item': SaleItem-or-id, 'quantity': int}.
    `refund_account`: a `LedgerAccount` for cash/bank/mobile/cheque; None for a
                       credit note.
    `godown`: a `Godown` for where the stock goes back; None means the sale's.
    """
    from apps.finance.sales_ledger import (_customer_ledger,
                                           _branch_cash_book, _money_ledger,
                                           _revenue_ledger)
    from apps.finance.models import AccountingSettings, LedgerAccount
    from apps.finance.vouchers import post_voucher, open_the_books

    if not isinstance(sale, Sale):
        try:
            sale = Sale.objects.select_for_update().get(pk=sale)
        except Sale.DoesNotExist:
            raise ValidationError({'detail': 'Unknown sale.'})
    if sale.status in ('cancelled',):
        raise ValidationError({'detail': 'This sale is cancelled — nothing to return.'})

    valid_methods = dict(SalesReturn.REFUND_METHODS)
    if refund_method not in valid_methods:
        raise ValidationError({'detail': 'Say how the customer was refunded: '
                                         + ', '.join(valid_methods)})

    # One of the five methods needs a cash-or-bank ledger to credit; the credit
    # note does not — that goes straight onto the customer's ledger.
    needs_money = refund_method != 'credit'
    if needs_money:
        if refund_account is None or not isinstance(refund_account, LedgerAccount):
            raise ValidationError({'detail': 'Pick the cash book or bank the refund came out of.'})
        if (refund_account.kind not in LedgerAccount.MONEY_KINDS
                or refund_account.is_group or not refund_account.is_active):
            raise ValidationError({'detail': 'Pick an active cash book or bank.'})
    else:
        if sale.customer_id is None:
            raise ValidationError(
                {'detail': 'A walk-in sale cannot be credit-noted — pay the customer back in cash.'})

    # Resolve + validate the lines against what the sale still has to give.
    cleaned = []  # (sale_item, quantity, unit_price, total)
    seen = set()
    for raw in (lines or []):
        item_id = raw.get('sale_item') if isinstance(raw, dict) else raw
        try:
            qty = int((raw.get('quantity') if isinstance(raw, dict) else 0) or 0)
        except (TypeError, ValueError):
            raise ValidationError({'detail': 'Quantities must be whole numbers.'})
        if qty <= 0:
            continue
        if item_id in seen:
            raise ValidationError({'detail': 'One line of the sale was named twice.'})
        seen.add(item_id)
        try:
            sale_item = SaleItem.objects.select_for_update().get(pk=item_id, sale=sale)
        except SaleItem.DoesNotExist:
            raise ValidationError({'detail': f'Item {item_id} is not on this sale.'})
        allowed = returnable_quantity(sale_item)
        if qty > allowed:
            raise ValidationError({'detail': (
                f'{sale_item.product.name}: only {allowed} of {sale_item.quantity} '
                f'can be returned now (already dispatched less any earlier returns).')})
        total = (sale_item.price_at_sale or Decimal('0')) * qty
        cleaned.append((sale_item, qty, sale_item.price_at_sale, total))

    if not cleaned:
        raise ValidationError({'detail': 'Name at least one item to return.'})

    total_amount = sum(t for *_, t in cleaned)

    # Where the stock goes back: the sale's godown unless a different one was
    # picked. The branch is always the sale's.
    if godown is None:
        godown = sale.godown or None  # resolve_godown will fall back to the branch default

    sr = SalesReturn.objects.create(
        sale=sale,
        return_date=return_date or sale.created_at.date(),
        reason=(reason or '').strip()[:1000],
        refund_method=refund_method,
        refund_account=refund_account if needs_money else None,
        godown=godown if hasattr(godown, 'pk') else None,
        total_amount=total_amount,
        created_by=user,
    )
    for sale_item, qty, unit_price, total in cleaned:
        SalesReturnLine.objects.create(sales_return=sr, sale_item=sale_item,
                                       quantity=qty, unit_price=unit_price, total=total)

    # Put the goods back and write the audit row for each product.
    for sale_item, qty, *_ in cleaned:
        add_stock(sale_item.product, qty, branch=sale.branch, godown=godown)
        StockAdjustment.objects.create(
            product=sale_item.product, branch=sale.branch,
            godown=godown if hasattr(godown, 'pk') else None,
            adjustment_type='addition', quantity=qty,
            reason=f'Sales return {sr.return_number} against invoice {sale.invoice_number}',
            user=user,
        )

    # Books: Journal voucher. Dr Sales Revenue (the ledger the original sale
    # credited), Cr the money ledger (cash refund) or the customer's own
    # ledger (credit note). A walk-in cash refund is the simplest; a credit
    # note on a registered customer puts the amount on their sub-ledger.
    open_the_books()
    settings = AccountingSettings.get_solo()
    revenue = _revenue_ledger(settings)
    if needs_money:
        money = refund_account
    else:
        # Walk-ins were rejected above; this must be a registered customer
        # with a sub-ledger. Fake an entry so _customer_ledger reuses its logic.
        class _ShimEntry:
            pass
        shim = _ShimEntry()
        shim.sale = sale
        money = _customer_ledger(shim)
        if money is None:
            raise ValidationError({'detail': 'This customer has no ledger — ask Accounts to open one.'})

    lines_voucher = [
        {'account': revenue.id, 'side': 'debit', 'amount': str(total_amount),
         'narration': f'Sales return {sr.return_number} against {sale.invoice_number}'},
        {'account': money.id, 'side': 'credit', 'amount': str(total_amount),
         'narration': (f'Refund to {sale.customer_name or "Walk-in Customer"} '
                       f'({valid_methods.get(refund_method, refund_method)})')},
    ]
    voucher = post_voucher(
        'journal', sr.return_date,
        f'Sales return {sr.return_number} against {sale.invoice_number}',
        lines_voucher, user, request=request, reference=sr.return_number,
    )
    voucher.branch_id = sale.branch_id
    voucher.save(update_fields=['branch'])

    sr.voucher = voucher
    sr.save(update_fields=['voucher'])
    return sr
