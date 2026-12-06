"""Stock Summary and Stock Ledger.

Stock Summary — per item: opening balance, in, out, closing balance.
Stock Ledger — one item, movement by movement, with a running balance
(DATE, BRANCH, ORDER NO, PI NO, CUSTOMER NAME, IN, OUT, RUNNING BALANCE).
Both are built from the same rows and the same anchor, so the ledger's
opening and last balance are exactly the summary's opening and closing.

The office's sheet: STOCK SUMMARY REPORT, a PERIOD, "based on" one branch or
all of them and on SALES or DELIVERIES, then ITEM NAME, OPENING BALANCE, IN,
OUT, CLOSING BALANCE.

Everything comes off the stock ledger (`movements.collect_movements`): the
ins are PO deliveries, purchases, GRNs, transfers in and additions; the outs
are transfers out and deductions plus, by the basis chosen,

  * deliveries — every dispatch round (`SaleItemDelivery`) on the day it left
    the shelf. Anchored on the stock on hand, so a period ending today closes
    on exactly what the shelves hold.
  * sales — every line sold (cancelled sales aside) on the day of the sale,
    delivered or not. Anchored on what is on hand less what is sold but not
    yet delivered — the stock that is still free to sell.

A correction (an adjustment that sets the count outright) inside the period
is shown as the in or out it amounted to, so OPENING + IN - OUT = CLOSING on
every row.
"""
from collections import defaultdict
from datetime import datetime, time

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Sum
from django.http import HttpResponse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from . import movements
from .models import Branch, Category, Product, Stock

BASES = (('deliveries', 'Deliveries'), ('sales', 'Sales'))


def _parse_day(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def summary_filters(request):
    from apps.users.permissions import home_branch
    today = timezone.localdate()
    date_from = _parse_day(request.GET.get('date_from')) or today.replace(day=1)
    date_to = _parse_day(request.GET.get('date_to')) or today
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    locked = home_branch(request.user)
    branch_id = locked.id if locked else (request.GET.get('branch') or '')
    basis = request.GET.get('basis')
    category = request.GET.get('category') or ''
    return {
        'date_from': date_from,
        'date_to': date_to,
        'branch_id': str(branch_id) if str(branch_id).isdigit() else '',
        'branch_locked': bool(locked),
        'basis': basis if basis in dict(BASES) else 'deliveries',
        'category_id': category if category.isdigit() else '',
        'q': (request.GET.get('q') or '').strip(),
    }


def _sale_rows(product_ids, branch_id, basis):
    """The sales side of the ledger, by basis, plus the anchor correction:
    what is sold but not yet delivered (taken off the stock on hand for the
    sales basis)."""
    from apps.sales.models import SaleItem, SaleItemDelivery

    rows = []
    undelivered = defaultdict(int)
    if basis == 'deliveries':
        rounds = (SaleItemDelivery.objects
                  .filter(item__product_id__in=product_ids)
                  .select_related('item__sale__customer', 'item__sale__branch'))
        if branch_id:
            rounds = rounds.filter(item__sale__branch_id=branch_id)
        for d in rounds:
            rows.append(_sale_movement(d.item.sale, d.item.product_id, d.delivered_at,
                                       d.quantity, 'delivery', 'Delivered'))
        return rows, undelivered

    items = (SaleItem.objects.filter(product_id__in=product_ids)
             .select_related('sale__customer', 'sale__branch'))
    if branch_id:
        items = items.filter(sale__branch_id=branch_id)
    for it in items:
        sale = it.sale
        delivered = it.delivered_quantity or 0
        if sale.status == 'cancelled':
            # Goods that left before the cancel still left.
            sold = delivered
        else:
            sold = max(it.quantity or 0, delivered)
            undelivered[it.product_id] += max((it.quantity or 0) - delivered, 0)
        if sold:
            rows.append(_sale_movement(sale, it.product_id, sale.created_at, sold, 'sold', 'Sold'))
    return rows, undelivered


def _sale_movement(sale, product_id, when, qty, kind, label):
    row = movements.Movement(
        date=when, reference=sale.invoice_number or f'SALE-{sale.id}', kind=kind, label=label,
        detail=(sale.customer.name if sale.customer_id else (sale.customer_name or 'Walk-in Customer')),
        branch=sale.branch.name if sale.branch_id else '', product_id=product_id, qty_out=qty)
    row.order_no = sale.order_number or ''
    row.pi_no = sale.pi_number or ''
    return row


def _item_rows(product_ids, branch_id, basis):
    """Every movement of these products, the sales side by basis, grouped by
    product; and the anchor (stock on hand, less what is sold but not
    delivered on the sales basis)."""
    by_product = defaultdict(list)
    for row in movements.collect_movements(product_ids, branch_id=branch_id):
        if row.kind != 'sale':          # the sales side is added by basis below
            by_product[row.product_id].append(row)
    sale_rows, undelivered = _sale_rows(product_ids, branch_id, basis)
    for row in sale_rows:
        by_product[row.product_id].append(row)

    stock = Stock.objects.filter(product_id__in=product_ids)
    if branch_id:
        stock = stock.filter(branch_id=branch_id)
    on_hand = {r['product_id']: r['qty'] or 0
               for r in stock.values('product_id').annotate(qty=Sum('quantity'))}
    anchors = {pid: on_hand.get(pid, 0) - undelivered.get(pid, 0) for pid in product_ids}
    return by_product, anchors


def _local_day(moment):
    if hasattr(moment, 'date'):
        if timezone.is_aware(moment):
            moment = timezone.localtime(moment)
        return moment.date()
    return moment


def _ledger(rows, anchor, date_from, date_to):
    """The balance brought into the period and the period's rows, each with
    the in/out it amounted to (a correction's change shown as one or the
    other) and the balance it left."""
    rows = sorted(rows, key=lambda r: (r.date, r.reference))
    start = anchor - movements._run_balance(rows, 0)   # what the records don't explain
    balance = opening = start
    shown = []
    for row in rows:
        before = balance
        balance = row.set_to if row.is_correction else balance + row.qty_in - row.qty_out
        day = _local_day(row.date)
        if day < date_from:
            opening = balance
            continue
        if day > date_to:
            break
        qty_in, qty_out = row.qty_in, row.qty_out
        if row.is_correction:
            delta = balance - before
            qty_in, qty_out = (delta, 0) if delta > 0 else (0, -delta)
        shown.append({
            'date': day,
            'branch': row.branch if row.branch != '—' else '',
            'order_no': getattr(row, 'order_no', None) or ('' if hasattr(row, 'pi_no') else row.reference),
            'pi_no': getattr(row, 'pi_no', ''),
            'invoice': row.reference if hasattr(row, 'pi_no') else '',
            'customer': row.detail,
            'label': row.label,
            'in': qty_in,
            'out': qty_out,
            'balance': balance,
        })
    return opening, shown


def _summarise(rows, anchor, date_from, date_to):
    """Opening, in, out and closing for one item over the period."""
    opening, shown = _ledger(rows, anchor, date_from, date_to)
    qty_in = sum(r['in'] for r in shown)
    qty_out = sum(r['out'] for r in shown)
    return {'opening': opening, 'in': qty_in, 'out': qty_out, 'closing': opening + qty_in - qty_out}


def summary_rows(f):
    products = Product.objects.exclude(product_type='service').select_related('category')
    if f['category_id']:
        products = products.filter(category_id=f['category_id'])
    if f['q']:
        from django.db.models import Q
        products = products.filter(Q(name__icontains=f['q']) | Q(sku__icontains=f['q']))
    products = list(products.order_by('name', 'id'))
    ids = [p.id for p in products]
    if not ids:
        return []

    by_product, anchors = _item_rows(ids, f['branch_id'] or None, f['basis'])
    out = []
    for p in products:
        s = _summarise(by_product.get(p.id, []), anchors[p.id], f['date_from'], f['date_to'])
        if not any((s['opening'], s['in'], s['out'], s['closing'])):
            continue      # nothing held and nothing moved: not worth a line
        s.update(item=p.name, sku=p.sku or '', unit=p.get_unit_display(), product_id=p.id)
        out.append(s)
    return out


def _basis_label(f):
    branch = Branch.objects.filter(id=f['branch_id']).first() if f['branch_id'] else None
    return (branch.name if branch else 'All branches'), dict(BASES)[f['basis']]


class _ReportAccess(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.can_view_reports


class StockSummaryView(_ReportAccess, TemplateView):
    template_name = 'inventory/stock_summary.html'
    paginate_by = 100

    def get_context_data(self, **kwargs):
        from urllib.parse import urlencode
        from django.core.paginator import Paginator
        ctx = super().get_context_data(**kwargs)
        f = summary_filters(self.request)
        rows = summary_rows(f)
        page = Paginator(rows, self.paginate_by).get_page(self.request.GET.get('page'))
        query = {'date_from': f['date_from'].isoformat(), 'date_to': f['date_to'].isoformat(),
                 'basis': f['basis']}
        for key, value in (('branch', f['branch_id']), ('category', f['category_id']), ('q', f['q'])):
            if value:
                query[key] = value
        branch_label, basis_label = _basis_label(f)
        ctx.update({
            'title': 'Stock Summary',
            'rows': page.object_list,
            'page_obj': page,
            'line_count': len(rows),
            'totals': {k: sum(r[k] for r in rows) for k in ('opening', 'in', 'out', 'closing')},
            'f': f,
            'bases': BASES,
            'branch_label': branch_label,
            'basis_label': basis_label,
            'branches': Branch.objects.order_by('name'),
            'categories': Category.objects.order_by('name'),
            'querystring': urlencode(query),
        })
        return ctx


class StockSummaryExportView(_ReportAccess, View):
    def get(self, request, *args, **kwargs):
        from openpyxl import Workbook
        from openpyxl.styles import Border, Font, Side

        f = summary_filters(request)
        rows = summary_rows(f)
        branch_label, basis_label = _basis_label(f)

        wb = Workbook()
        ws = wb.active
        ws.title = 'Stock Summary'
        big = Font(size=14)
        ws['A1'] = 'STOCK SUMMARY REPORT'
        ws['A1'].font = Font(size=14, bold=True)
        ws['A2'], ws['C2'], ws['D2'] = ('PERIOD', f['date_from'].strftime('%d/%m/%Y'),
                                        f['date_to'].strftime('%d/%m/%Y'))
        ws['A3'] = 'BASED ON'
        ws['A4'] = ' - %s' % branch_label.upper()
        ws['A5'] = ' - %s' % basis_label.upper()
        for cell in ('A2', 'C2', 'D2', 'A3', 'A4', 'A5'):
            ws[cell].font = big

        thin = Side(style='thin', color='000000')
        box = Border(left=thin, right=thin, top=thin, bottom=thin)
        r = 6
        for col, text in enumerate(['ITEM NAME', 'OPENING BALANCE', 'IN', 'OUT', 'CLOSING BALANCE'], start=1):
            c = ws.cell(row=r, column=col, value=text)
            c.font = big
            c.border = box
        for row in rows:
            r += 1
            for col, v in enumerate([row['item'], row['opening'], row['in'], row['out'], row['closing']],
                                    start=1):
                ws.cell(row=r, column=col, value=v).border = box
        r += 1
        ws.cell(row=r, column=1, value='TOTAL').font = Font(bold=True)
        for col, key in enumerate(('opening', 'in', 'out', 'closing'), start=2):
            ws.cell(row=r, column=col, value=sum(x[key] for x in rows)).font = Font(bold=True)

        for col, width in zip('ABCDE', (42, 20, 14, 14, 20)):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = 'A7'

        name = 'stock_summary_%s_%s_to_%s.xlsx' % (f['basis'], f['date_from'].isoformat(),
                                                   f['date_to'].isoformat())
        resp = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="%s"' % name
        wb.save(resp)
        return resp


# --------------------------------------------------------------------------
# Stock Ledger — one item
# --------------------------------------------------------------------------

def ledger_for(f, product):
    by_product, anchors = _item_rows([product.id], f['branch_id'] or None, f['basis'])
    opening, rows = _ledger(by_product.get(product.id, []), anchors[product.id],
                            f['date_from'], f['date_to'])
    return opening, rows


def _ledger_product(request):
    pid = request.GET.get('product') or ''
    if not pid.isdigit():
        return None
    return Product.objects.exclude(product_type='service').filter(id=pid).first()


class StockLedgerView(_ReportAccess, TemplateView):
    template_name = 'inventory/stock_ledger.html'
    paginate_by = 100

    def get_context_data(self, **kwargs):
        from urllib.parse import urlencode
        from django.core.paginator import Paginator
        ctx = super().get_context_data(**kwargs)
        f = summary_filters(self.request)
        product = _ledger_product(self.request)
        opening, rows = ledger_for(f, product) if product else (0, [])
        page = Paginator(rows, self.paginate_by).get_page(self.request.GET.get('page'))
        query = {'date_from': f['date_from'].isoformat(), 'date_to': f['date_to'].isoformat(),
                 'basis': f['basis']}
        if product:
            query['product'] = product.id
        if f['branch_id']:
            query['branch'] = f['branch_id']
        branch_label, basis_label = _basis_label(f)
        total_in = sum(r['in'] for r in rows)
        total_out = sum(r['out'] for r in rows)
        ctx.update({
            'title': 'Stock Ledger',
            'product': product,
            'products': (Product.objects.exclude(product_type='service')
                         .order_by('name').values('id', 'name', 'sku')),
            'opening': opening,
            'rows': page.object_list,
            'page_obj': page,
            'line_count': len(rows),
            'total_in': total_in,
            'total_out': total_out,
            'closing': opening + total_in - total_out,
            'f': f,
            'bases': BASES,
            'branch_label': branch_label,
            'basis_label': basis_label,
            'branches': Branch.objects.order_by('name'),
            'querystring': urlencode(query),
        })
        return ctx


class StockLedgerExportView(_ReportAccess, View):
    def get(self, request, *args, **kwargs):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, Side

        f = summary_filters(request)
        product = _ledger_product(request)
        if product is None:
            return HttpResponse('Pick a stock item first.', status=400)
        opening, rows = ledger_for(f, product)
        branch_label, basis_label = _basis_label(f)

        wb = Workbook()
        ws = wb.active
        ws.title = 'Stock Ledger'
        big = Font(size=14)
        ws['A1'] = 'STOCK LEDGER'
        ws['A1'].font = Font(size=14, bold=True)
        ws['A2'], ws['B2'] = 'ITEM', product.name + (f' ({product.sku})' if product.sku else '')
        ws['A3'], ws['C3'], ws['D3'] = ('PERIOD', f['date_from'].strftime('%d/%m/%Y'),
                                        f['date_to'].strftime('%d/%m/%Y'))
        ws['A4'] = 'BASED ON'
        ws['A5'] = ' - %s' % branch_label.upper()
        ws['A6'] = ' - %s' % basis_label.upper()
        for cell in ('A2', 'B2', 'A3', 'C3', 'D3', 'A4', 'A5', 'A6'):
            ws[cell].font = big

        thin = Side(style='thin', color='000000')
        box = Border(left=thin, right=thin, top=thin, bottom=thin)
        headers = ['DATE', 'BRANCH', 'ORDER NO', 'PI NO', 'CUSTOMER NAME', 'IN', 'OUT', 'RUNNING BALANCE']
        r = 8
        for col, text in enumerate(headers, start=1):
            c = ws.cell(row=r, column=col, value=text)
            c.font = big
            c.border = box

        def put(values, bold=False):
            nonlocal r
            r += 1
            for col, v in enumerate(values, start=1):
                c = ws.cell(row=r, column=col, value=v)
                c.border = box
                if bold:
                    c.font = Font(bold=True)
                if col == 1 and v and not isinstance(v, str):
                    c.number_format = 'DD/MM/YYYY'
                    c.alignment = Alignment(horizontal='left')

        put([f['date_from'], '', '', '', 'Opening balance', None, None, opening], bold=True)
        for row in rows:
            put([row['date'], row['branch'], row['order_no'], row['pi_no'], row['customer'],
                 row['in'] or None, row['out'] or None, row['balance']])
        put(['', '', '', '', 'TOTAL / CLOSING', sum(x['in'] for x in rows), sum(x['out'] for x in rows),
             opening + sum(x['in'] for x in rows) - sum(x['out'] for x in rows)], bold=True)

        for col, width in zip('ABCDEFGH', (14, 18, 16, 14, 34, 10, 10, 20)):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = 'A9'

        safe = ''.join(ch if ch.isalnum() else '_' for ch in product.name)[:40]
        name = 'stock_ledger_%s_%s_to_%s.xlsx' % (safe, f['date_from'].isoformat(), f['date_to'].isoformat())
        resp = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="%s"' % name
        wb.save(resp)
        return resp
