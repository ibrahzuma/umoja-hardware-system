"""Sales by Item and Delivery by Item — one row per item in a period.

Sales by Item: every line sold, dated on the sale. Delivery by Item: every
dispatch round of every line (`SaleItemDelivery`), dated on the day it went
out, with the quantity that went out that round.

The layout is the office's own sheet: a PERIOD line, then DATE, ORDER NO,
PI NO, CUSTOMER NAME, ITEM, QTY. The page and the Excel download are built
from the same rows (`report_rows`), so what is on screen is what gets saved.
Cancelled sales are left out; a seller tied to a shop sees that shop only.
"""
from datetime import datetime, time

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.http import HttpResponse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from apps.inventory.models import Branch
from apps.users.permissions import home_branch

from .models import SaleItem, SaleItemDelivery


def _parse_day(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def report_filters(request):
    """Period (default: the 1st of this month to today), branch and search."""
    today = timezone.localdate()
    date_from = _parse_day(request.GET.get('date_from')) or today.replace(day=1)
    date_to = _parse_day(request.GET.get('date_to')) or today
    if date_to < date_from:
        date_from, date_to = date_to, date_from
    locked = home_branch(request.user)
    branch_id = locked.id if locked else (request.GET.get('branch') or '')
    return {
        'date_from': date_from,
        'date_to': date_to,
        'branch_id': str(branch_id) if str(branch_id).isdigit() else '',
        'branch_locked': bool(locked),
        'q': (request.GET.get('q') or '').strip(),
    }


def _window(filters):
    tz = timezone.get_current_timezone()
    return (tz,
            timezone.make_aware(datetime.combine(filters['date_from'], time.min), tz),
            timezone.make_aware(datetime.combine(filters['date_to'], time.max), tz))


def _search(qs, q, prefix):
    from django.db.models import Q
    if not q:
        return qs
    p = prefix
    return qs.filter(
        Q(**{p + 'product__name__icontains': q}) | Q(**{p + 'product__sku__icontains': q})
        | Q(**{p + 'sale__order_number__icontains': q}) | Q(**{p + 'sale__pi_number__icontains': q})
        | Q(**{p + 'sale__invoice_number__icontains': q})
        | Q(**{p + 'sale__customer__name__icontains': q})
        | Q(**{p + 'sale__customer_name__icontains': q}))


def _row(day, item, qty):
    sale = item.sale
    return {
        'date': day,
        'branch': sale.branch.name if sale.branch_id else '',
        'order_no': sale.order_number or '',
        'pi_no': sale.pi_number or '',
        'invoice': sale.invoice_number,
        'customer': (sale.customer.name if sale.customer_id
                     else (sale.customer_name or 'Walk-in Customer')),
        'item': item.product.name,
        'unit': item.product.get_unit_display() if hasattr(item.product, 'get_unit_display') else '',
        'qty': qty,
    }


def delivery_rows(filters):
    """Every dispatch round in the period, dated on the day the goods left."""
    tz, start, end = _window(filters)
    rounds = (SaleItemDelivery.objects
              .select_related('item__sale__customer', 'item__sale__branch', 'item__product')
              .filter(delivered_at__gte=start, delivered_at__lte=end))
    if filters['branch_id']:
        rounds = rounds.filter(item__sale__branch_id=filters['branch_id'])
    rounds = _search(rounds, filters['q'], 'item__')
    return [_row(timezone.localtime(d.delivered_at, tz).date(), d.item, d.quantity)
            for d in rounds.order_by('delivered_at', 'item__sale_id', 'item_id', 'id')]


def report_rows(filters):
    tz, start, end = _window(filters)
    items = (SaleItem.objects
             .select_related('sale', 'sale__customer', 'sale__branch', 'product')
             .filter(sale__created_at__gte=start, sale__created_at__lte=end)
             .exclude(sale__status='cancelled'))
    if filters['branch_id']:
        items = items.filter(sale__branch_id=filters['branch_id'])
    items = _search(items, filters['q'], '')
    return [_row(timezone.localtime(it.sale.created_at, tz).date(), it, it.quantity)
            for it in items.order_by('sale__created_at', 'sale_id', 'id')]


class _ReportAccess(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.can_view_reports


class SalesItemsReportView(_ReportAccess, TemplateView):
    template_name = 'sales/sales_items_report.html'
    paginate_by = 100
    report = {
        'title': 'Sales by Item',
        'icon': 'bi-list-ol',
        'subtitle': ('Every item sold in the period — date, order no., PI no., customer '
                     'and quantity. Cancelled sales are left out.'),
        'empty': 'No items sold in this period.',
        'url': 'sales:sales_items_report',
        'export_url': 'sales:sales_items_export',
    }

    def rows(self, f):
        return report_rows(f)

    def get_context_data(self, **kwargs):
        from urllib.parse import urlencode
        from django.core.paginator import Paginator
        ctx = super().get_context_data(**kwargs)
        f = report_filters(self.request)
        rows = self.rows(f)
        page = Paginator(rows, self.paginate_by).get_page(self.request.GET.get('page'))
        query = {'date_from': f['date_from'].isoformat(), 'date_to': f['date_to'].isoformat()}
        if f['branch_id']:
            query['branch'] = f['branch_id']
        if f['q']:
            query['q'] = f['q']
        ctx.update({
            'title': self.report['title'],
            'report': self.report,
            'rows': page.object_list,
            'page_obj': page,
            'line_count': len(rows),
            'total_qty': sum(r['qty'] for r in rows),
            'f': f,
            'branches': Branch.objects.order_by('name'),
            'querystring': urlencode(query),
        })
        return ctx


class SalesItemsReportExportView(_ReportAccess, View):
    """The same rows as an Excel sheet, in the office's layout."""
    title = 'Sales by Item'
    filename = 'sales_by_item'

    def rows(self, f):
        return report_rows(f)

    def get(self, request, *args, **kwargs):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, Side

        f = report_filters(request)
        rows = self.rows(f)

        wb = Workbook()
        ws = wb.active
        ws.title = self.title
        big = Font(size=14)
        ws['A1'], ws['B1'], ws['C1'] = 'PERIOD', f['date_from'].strftime('%d/%m/%Y'), f['date_to'].strftime('%d/%m/%Y')
        for cell in ('A1', 'B1', 'C1'):
            ws[cell].font = big

        thin = Side(style='thin', color='000000')
        box = Border(left=thin, right=thin, top=thin, bottom=thin)
        headers = ['DATE', 'BRANCH', 'ORDER NO', 'PI NO', 'CUSTOMER NAME', 'ITEM', 'QTY']
        for col, text in enumerate(headers, start=1):
            c = ws.cell(row=3, column=col, value=text)
            c.font = big
            c.border = box
        r = 3
        for row in rows:
            r += 1
            values = [row['date'], row['branch'], row['order_no'], row['pi_no'], row['customer'], row['item'], row['qty']]
            for col, v in enumerate(values, start=1):
                c = ws.cell(row=r, column=col, value=v)
                c.border = box
                if col == 1:
                    c.number_format = 'DD/MM/YYYY'
                    c.alignment = Alignment(horizontal='left')
        r += 1
        ws.cell(row=r, column=6, value='TOTAL').font = Font(bold=True)
        total = ws.cell(row=r, column=7, value=sum(x['qty'] for x in rows))
        total.font = Font(bold=True)

        for col, width in zip('ABCDEFG', (14, 20, 16, 14, 34, 40, 10)):
            ws.column_dimensions[col].width = width
        ws.freeze_panes = 'A4'

        name = '%s_%s_to_%s.xlsx' % (self.filename, f['date_from'].isoformat(), f['date_to'].isoformat())
        resp = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="%s"' % name
        wb.save(resp)
        return resp


class DeliveryItemsReportView(SalesItemsReportView):
    report = {
        'title': 'Delivery by Item',
        'icon': 'bi-truck',
        'subtitle': ('Every item delivered in the period — dated on the day it went out, '
                     'with the quantity that went out that day. A part order delivered '
                     'over several days shows on each of them.'),
        'empty': 'Nothing was delivered in this period.',
        'url': 'sales:delivery_items_report',
        'export_url': 'sales:delivery_items_export',
    }

    def rows(self, f):
        return delivery_rows(f)


class DeliveryItemsReportExportView(SalesItemsReportExportView):
    title = 'Delivery by Item'
    filename = 'delivery_by_item'

    def rows(self, f):
        return delivery_rows(f)
