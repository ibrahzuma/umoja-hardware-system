"""Sales by Item — one row per item sold in a period.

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

from .models import SaleItem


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


def report_rows(filters):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(filters['date_from'], time.min), tz)
    end = timezone.make_aware(datetime.combine(filters['date_to'], time.max), tz)
    items = (SaleItem.objects
             .select_related('sale', 'sale__customer', 'sale__branch', 'product')
             .filter(sale__created_at__gte=start, sale__created_at__lte=end)
             .exclude(sale__status='cancelled'))
    if filters['branch_id']:
        items = items.filter(sale__branch_id=filters['branch_id'])
    q = filters['q']
    if q:
        from django.db.models import Q
        items = items.filter(
            Q(product__name__icontains=q) | Q(product__sku__icontains=q)
            | Q(sale__order_number__icontains=q) | Q(sale__pi_number__icontains=q)
            | Q(sale__invoice_number__icontains=q)
            | Q(sale__customer__name__icontains=q) | Q(sale__customer_name__icontains=q))
    rows = []
    for it in items.order_by('sale__created_at', 'sale_id', 'id'):
        sale = it.sale
        rows.append({
            'date': timezone.localtime(sale.created_at, tz).date(),
            'branch': sale.branch.name if sale.branch_id else '',
            'order_no': sale.order_number or '',
            'pi_no': sale.pi_number or '',
            'invoice': sale.invoice_number,
            'customer': (sale.customer.name if sale.customer_id
                         else (sale.customer_name or 'Walk-in Customer')),
            'item': it.product.name,
            'unit': it.product.get_unit_display() if hasattr(it.product, 'get_unit_display') else '',
            'qty': it.quantity,
        })
    return rows


class _ReportAccess(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.can_view_reports


class SalesItemsReportView(_ReportAccess, TemplateView):
    template_name = 'sales/sales_items_report.html'
    paginate_by = 100

    def get_context_data(self, **kwargs):
        from urllib.parse import urlencode
        from django.core.paginator import Paginator
        ctx = super().get_context_data(**kwargs)
        f = report_filters(self.request)
        rows = report_rows(f)
        page = Paginator(rows, self.paginate_by).get_page(self.request.GET.get('page'))
        query = {'date_from': f['date_from'].isoformat(), 'date_to': f['date_to'].isoformat()}
        if f['branch_id']:
            query['branch'] = f['branch_id']
        if f['q']:
            query['q'] = f['q']
        ctx.update({
            'title': 'Sales by Item',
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

    def get(self, request, *args, **kwargs):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, Side

        f = report_filters(request)
        rows = report_rows(f)

        wb = Workbook()
        ws = wb.active
        ws.title = 'Sales by Item'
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

        name = 'sales_by_item_%s_to_%s.xlsx' % (f['date_from'].isoformat(), f['date_to'].isoformat())
        resp = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = 'attachment; filename="%s"' % name
        wb.save(resp)
        return resp
