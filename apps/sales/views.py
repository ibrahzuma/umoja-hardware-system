from django.shortcuts import render
from rest_framework import viewsets, permissions
from apps.users.permissions import IsSales, CanManageVehicles, CanApproveSales
from rest_framework.decorators import action
from django.db.models import Q
from rest_framework.response import Response
from .models import (Sale, SaleItem, Transaction, Customer, Vehicle, Quotation,
                     QuotationItem, SalesReturn, SalesReturnLine)
from .serializers import (SaleSerializer, SaleItemSerializer, TransactionSerializer,
                          CustomerSerializer, VehicleSerializer, QuotationSerializer,
                          QuotationItemSerializer, SalesReturnSerializer)

import io
import csv
from decimal import Decimal, ROUND_HALF_UP
from django.http import HttpResponse
from django.views.generic import TemplateView, DetailView
from django.contrib.auth.mixins import LoginRequiredMixin
from .views_report import CommissionReportView


def _uom(product):
    """The unit a document prints beside a quantity: the product's own
    measuring unit (Nos, Kgs, Pcs, Boxes, Tons, Bags, Rolls, Bundles, Tins), in capitals."""
    return (product.get_unit_display() if getattr(product, 'unit', '') else 'Pcs').upper()


def _company_ctx():
    """Company header data + currency + tax rate for PDF documents."""
    from apps.core.models import SystemSettings
    from apps.inventory.models import Branch
    from django.templatetags.static import static
    s = SystemSettings.objects.first()
    logo_url = s.logo.url if (s and s.logo) else static('img/logo.png')
    branch_names = list(Branch.objects.order_by('name').values_list('name', flat=True))[:10]
    company = {
        'name': getattr(s, 'company_name', 'Umoja Hardware') if s else 'Umoja Hardware',
        'address': getattr(s, 'address', '') if s else '',
        'phone': getattr(s, 'phone', '') if s else '',
        'email': getattr(s, 'email', '') if s else '',
        'website': getattr(s, 'website', '') if s else '',
        'tin': getattr(s, 'tin', '') if s else '',
        'vrn': getattr(s, 'vrn', '') if s else '',
        'logo_url': logo_url,
        'branches': ' | '.join(branch_names),
    }
    currency = (getattr(s, 'currency', 'TZS') if s else 'TZS') or 'TZS'
    tax_rate = (getattr(s, 'tax_rate', Decimal('18')) if s else Decimal('18'))
    return company, currency, tax_rate


def _money_breakdown(total, tax_rate):
    """Treat `total` as the VAT-inclusive final amount; back-calculate the
    pre-tax subtotal and VAT so the Total Amount never changes."""
    total = Decimal(str(total or 0))
    rate = Decimal(str(tax_rate or 0)) / Decimal('100')
    if rate > 0:
        subtotal_ex = (total / (1 + rate)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    else:
        subtotal_ex = total
    tax_amount = (total - subtotal_ex).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return subtotal_ex, tax_amount, total


def _person(user):
    if not user:
        return ''
    return user.get_full_name() or user.username


def _amount_in_words(amount, currency='TZS'):
    """Render a money amount as words, e.g. 'Three Hundred Fifty-Three
    Million Tanzanian Shillings Only'. Handles up to billions."""
    amount = Decimal(str(amount or 0))
    whole = int(amount.quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight',
            'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen',
            'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
    tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']

    def three(n):
        s = ''
        h, r = n // 100, n % 100
        if h:
            s += ones[h] + ' Hundred'
        if r:
            if s:
                s += ' '
            if r < 20:
                s += ones[r]
            else:
                s += tens[r // 10] + ('-' + ones[r % 10] if r % 10 else '')
        return s

    if whole == 0:
        words = 'Zero'
    else:
        parts, n = [], whole
        for val, name in [(10**9, 'Billion'), (10**6, 'Million'), (10**3, 'Thousand'), (1, '')]:
            if n >= val:
                seg = three(n // val)
                n = n % val
                parts.append(seg + (' ' + name if name else ''))
        words = ' '.join(p for p in parts if p).strip()

    cur = 'Tanzanian Shillings' if (currency or 'TZS').upper() == 'TZS' else currency
    result = '%s %s' % (words, cur)
    return result + ' Only'

class SaleViewSet(viewsets.ModelViewSet):
    queryset = Sale.objects.all().order_by('-created_at')
    serializer_class = SaleSerializer
    permission_classes = [permissions.DjangoModelPermissions]

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action in ('list', 'retrieve'):
            # Reading only: prefetch what the serializer (items, payments, and
            # `accounts` — the Sales Accounting entry) touches, so a list costs
            # a fixed handful of queries rather than several per sale. Not for
            # actions that write: a payment created on a prefetched sale would
            # leave its signals (CRM, Sales Accounting) reading stale payments.
            queryset = queryset.select_related(
                'user', 'approved_by', 'store_keeper', 'dispatch_manager', 'godown', 'vehicle',
            ).prefetch_related(
                'items__product', 'transactions__deposit_to',
                'ledger_entries__confirmed_account', 'ledger_entries__posted_by',
                'ledger_entries__vouchers')
        # Staff tied to one shop see that shop's sales only.
        from apps.users.permissions import home_branch
        home = home_branch(self.request.user)
        if home is not None:
            queryset = queryset.filter(branch=home)
        status = self.request.query_params.get('status')
        if status == 'credit':
            from django.db.models import Sum, F, DecimalField
            from django.db.models.functions import Coalesce
            queryset = queryset.annotate(
                total_paid=Coalesce(
                    Sum('transactions__amount'), 0,
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                )
            ).filter(total_paid__lt=F('total_amount'))
        elif status and self.action == 'list':
            # ?status=pending or ?status=approved,partial — so a screen that
            # shows one tab need not download every sale ever made (on a
            # phone that download used to break off and the page hung).
            wanted = [s.strip() for s in status.split(',') if s.strip()]
            if wanted:
                queryset = queryset.filter(status__in=wanted)
        since = self.request.query_params.get('since')
        if since and self.action == 'list':
            # ?since=YYYY-MM-DD: sales dispatched on or after that day — or,
            # for one with no dispatch date recorded, made on or after it.
            from datetime import datetime
            from django.db.models import Q
            try:
                day = datetime.strptime(since, '%Y-%m-%d').date()
            except ValueError:
                day = None
            if day is not None:
                queryset = queryset.filter(Q(dispatched_at__date__gte=day)
                                           | Q(dispatched_at__isnull=True, created_at__date__gte=day))
        return queryset

    def perform_create(self, serializer):
        sale = serializer.save(user=self.request.user)
        # Text the approvers (SMS Notifications page). Queued here rather than in
        # a post_save signal because the total is only known once the items are
        # in; it is sent after commit, off the request, and never fails the sale.
        if sale.status == 'pending':
            from apps.core.sms import queue_pending_sale_alert
            queue_pending_sale_alert(sale.pk)

    def perform_destroy(self, instance):
        # Put back whatever actually left the shelf. A fully dispatched sale has
        # delivered_quantity == quantity on every line; a partly delivered one
        # only sent some, so we restore the delivered amount, not the ordered.
        if instance.status in ('dispatched', 'partial'):
            # Back into the godown it left from.
            from apps.inventory.stock import add_stock
            for item in instance.items.select_related('product'):
                if item.product.product_type == 'service':
                    continue
                qty = item.delivered_quantity or 0
                if qty:
                    add_stock(item.product, qty, branch=instance.branch, godown=instance.godown)

        instance.delete()
    @action(detail=True, methods=['POST'], permission_classes=[permissions.IsAuthenticated, CanApproveSales])
    def approve(self, request, pk=None):
        from rest_framework.response import Response
        from rest_framework import status
        sale = self.get_object()
        if sale.status != 'pending':
            return Response({"error": "Only pending orders can be approved"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Dispatch Manager is no longer manually assigned.
        # It is open to all Store Managers.
        
        from django.utils import timezone
        sale.status = 'approved'
        sale.approved_by = request.user
        sale.approved_at = timezone.now()
        sale.dispatch_manager = None # Ensure it is null so any manager can pick it up (or logic elsewhere handles it)
        sale.save()
        
        return Response({
            "message": f"Order #{sale.invoice_number} approved and sent to Dispatch.", 
            "status": sale.status
        })

    @action(detail=True, methods=['POST'], permission_classes=[permissions.IsAuthenticated, CanApproveSales])
    def decline(self, request, pk=None):
        sale = self.get_object()
        if sale.status != 'pending':
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": "Only pending orders can be declined"}, status=status.HTTP_400_BAD_REQUEST)
        
        sale.status = 'cancelled'
        sale.save()
        
        from rest_framework.response import Response
        return Response({"message": "Order declined successfully", "status": sale.status})

    @action(detail=True, methods=['POST'], permission_classes=[permissions.IsAuthenticated])
    def dispatch_order(self, request, pk=None):
        u = request.user
        if not (u.is_superuser or u.is_manager or u.is_admin_role or u.is_store_keeper):
             from rest_framework.response import Response
             from rest_framework import status
             return Response({"error": "You do not have permission to dispatch orders"}, status=status.HTTP_403_FORBIDDEN)

        sale = self.get_object()
        if sale.status not in ('approved', 'partial'):
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": "Only approved orders can be dispatched"}, status=status.HTTP_400_BAD_REQUEST)

        store_keeper_id = request.data.get('store_keeper')
        vehicle_id = request.data.get('vehicle_id')
        lorry_info = request.data.get('lorry_info')
        
        if not store_keeper_id:
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": "Store keeper is required"}, status=status.HTTP_400_BAD_REQUEST)

        if not vehicle_id and not lorry_info:
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": "Vehicle or Lorry Info is required"}, status=status.HTTP_400_BAD_REQUEST)
        
        from django.contrib.auth import get_user_model
        User = get_user_model()
        try:
            store_keeper = User.objects.get(id=store_keeper_id)
        except User.DoesNotExist:
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": "Invalid store keeper"}, status=status.HTTP_400_BAD_REQUEST)

        # A delivery may be partial: the caller can send `deliveries` as a list
        # of {item, quantity} saying how many of each line go out this round.
        # A line left out, or the whole list omitted, delivers everything still
        # outstanding on it — so an ordinary "dispatch all" sends no list and
        # behaves exactly as before. Quantities are clamped to what is left.
        raw = request.data.get('deliveries') or []
        requested = {}
        for d in raw:
            try:
                requested[int(d.get('item'))] = max(0, int(d.get('quantity')))
            except (TypeError, ValueError):
                continue

        items = list(sale.items.select_related('product'))
        deliver_now = {}      # SaleItem -> quantity to send this round
        for item in items:
            outstanding = item.outstanding_quantity
            want = requested.get(item.id, outstanding) if requested else outstanding
            deliver_now[item] = max(0, min(want, outstanding))

        if sum(deliver_now.values()) <= 0:
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": "Nothing to deliver — enter a quantity for at least one item."},
                            status=status.HTTP_400_BAD_REQUEST)

        # Dispatch date (checked before any stock moves, so a refused
        # back-date leaves the shelves alone): today unless someone with back-date rights (admin, or
        # a user an admin has ticked) says otherwise. Staff without the tick
        # cannot slip a dispatch into an earlier day.
        from django.utils import timezone as _tz
        from datetime import date as _date, datetime as _datetime
        from apps.users.permissions import may_backdate
        raw_date = request.data.get('dispatched_at')
        dispatched_at = _tz.now()
        if raw_date:
            if not may_backdate(request.user):
                from rest_framework.response import Response
                from rest_framework import status
                return Response({'error': ('You are not allowed to back-date a dispatch. '
                                           'Ask an admin to tick your "may back-date" flag.')},
                                status=status.HTTP_403_FORBIDDEN)
            try:
                parsed = _datetime.fromisoformat(str(raw_date).replace('Z', '+00:00'))
                if _tz.is_naive(parsed):
                    parsed = _tz.make_aware(parsed, _tz.get_current_timezone())
                dispatched_at = parsed
            except ValueError:
                try:
                    day = _date.fromisoformat(str(raw_date)[:10])
                    dispatched_at = _tz.make_aware(
                        _datetime.combine(day, _datetime.min.time()),
                        _tz.get_current_timezone())
                except ValueError:
                    from rest_framework.response import Response
                    from rest_framework import status
                    return Response({'error': 'That dispatch date is not a valid date.'},
                                    status=status.HTTP_400_BAD_REQUEST)
        # 1. Deduct Stock for what is leaving this round. Services are not on any
        #    shelf, so they are skipped — otherwise a sale with a fitting charge
        #    on it could never leave. Checked in full before anything moves, so a
        #    refused dispatch leaves every stock row as it was. During the trial
        #    run (allow_negative_stock) a short line is dispatched anyway and the
        #    stock goes below zero, to be put right when the count is taken.
        #    The goods leave the sale's godown (else the branch's default).
        from apps.inventory.models import Stock
        from apps.inventory.stock import resolve_godown
        from apps.core.models import SystemSettings
        from django.db import transaction as db_transaction
        allow_negative = SystemSettings.negative_stock_allowed()
        godown = resolve_godown(sale.branch_id, sale.godown_id)
        errors = []
        with db_transaction.atomic():
            for item in items:
                qty = deliver_now[item]
                if qty <= 0 or item.product.product_type == 'service':
                    continue
                stock = (Stock.objects.select_for_update()
                         .filter(product=item.product, godown=godown).first())
                if stock is None:
                    if not allow_negative:
                        errors.append(f"No stock of {item.product.name} at {godown.name}")
                        continue
                    stock = Stock(product=item.product, godown=godown, branch_id=godown.branch_id, quantity=0)
                if stock.quantity < qty and not allow_negative:
                    errors.append(f"Insufficient stock for {item.product.name} at {godown.name}")
                    continue
                stock.quantity -= qty
                stock.save()
            if errors:
                db_transaction.set_rollback(True)

        if errors:
            from rest_framework.response import Response
            from rest_framework import status
            return Response({"error": errors}, status=status.HTTP_400_BAD_REQUEST)

        # Record what went out, then decide if the order is complete.
        # Each round is kept with its own date, for the Delivery report.
        from .models import SaleItemDelivery
        for item in items:
            qty = deliver_now[item]
            if qty:
                item.delivered_quantity = (item.delivered_quantity or 0) + qty
                item.save(update_fields=['delivered_quantity'])
                SaleItemDelivery.objects.create(
                    item=item, quantity=qty, delivered_at=dispatched_at,
                    store_keeper=store_keeper, recorded_by=request.user)
        fully_delivered = all(i.outstanding_quantity == 0 for i in items)

        # 2. Update Sale Status
        sale.status = 'dispatched' if fully_delivered else 'partial'
        sale.store_keeper = store_keeper
        # Keep the earliest dispatch time for a partial order (the first time
        # anything from this sale left the shelf); overwrite only on back-dating.
        if sale.dispatched_at is None or raw_date:
            sale.dispatched_at = dispatched_at
        if vehicle_id:
            sale.vehicle_id = vehicle_id
            v = Vehicle.objects.get(id=vehicle_id)
            v.status = 'busy'
            v.save()
            
            if not lorry_info:
                 sale.lorry_info = f"{v.registration_number} ({v.driver_name})"
            else:
                 sale.lorry_info = lorry_info
        else:
            sale.lorry_info = lorry_info
        sale.save()

        from rest_framework.response import Response
        if fully_delivered:
            message = "Order dispatched in full and stock deducted."
        else:
            left = sum(i.outstanding_quantity for i in items)
            message = (f"Part of the order was delivered and stock deducted; "
                       f"{left} item(s) are still to collect. Dispatch again when "
                       f"the rest goes out.")
        return Response({
            "message": message,
            "status": sale.status,
            "fully_delivered": fully_delivered,
            "invoice_url": f"/api/sales/{sale.id}/receipt/",
            "delivery_note_url": f"/api/sales/{sale.id}/delivery_note/"
        })

    @action(detail=True, methods=['POST'], permission_classes=[permissions.IsAuthenticated])
    def set_payment(self, request, pk=None):
        """Convert a saved sale between paid (cash/bank/mobile) and credit.

        A sale is cash or credit by whether it carries payments, not a flag, so
        converting means adding or removing them:
          * ``mode='credit'`` reverses the sale's till payments, leaving the
            whole amount outstanding.
          * ``mode='paid'`` (or ``cash``/``bank``/``mobile``) records one
            payment for the outstanding balance into the chosen cash book or
            bank (``account``).
        The CRM register and Sales Accounting follow through the Transaction
        signals. A sale Accounts have already **posted** is frozen in the books
        — reverse it in Sales Accounting rather than changing it here.
        """
        from rest_framework.response import Response
        from rest_framework import status as http
        u = request.user
        if not (u.is_superuser or u.is_admin_role or u.is_manager
                or u.is_sales_manager or u.is_accountant or u.is_cashier):
            return Response({"error": "You cannot change how a sale was paid."},
                            status=http.HTTP_403_FORBIDDEN)

        sale = self.get_object()

        from apps.finance.sales_ledger import SalesLedgerEntry
        if (sale.invoice_number and SalesLedgerEntry.objects
                .filter(invoice_number=sale.invoice_number, status='posted').exists()):
            return Response(
                {"error": "Accounts have already posted this sale to the books. "
                          "Reverse it in Sales Accounting before changing it here."},
                status=http.HTTP_400_BAD_REQUEST)

        # A customer may be assigned while editing — a credit sale is owed by
        # someone, so the seller can pin a reference-only walk-in to a real
        # customer on file here. Picking one links it and copies its name.
        cust_id = request.data.get('customer')
        if cust_id not in (None, ''):
            customer = Customer.objects.filter(pk=cust_id).first()
            if customer is None:
                return Response({"error": "That customer was not found."},
                                status=http.HTTP_400_BAD_REQUEST)
            sale.customer = customer
            sale.customer_name = customer.name
            sale.save(update_fields=['customer', 'customer_name'])

        mode = (request.data.get('mode') or '').strip().lower()

        if mode == 'credit':
            # Walk-in is for cash only: somebody must be on the books for it.
            if sale.customer_id is None:
                return Response(
                    {"error": "A walk-in customer is for cash sales only. Pick the registered "
                              "customer who owes it before moving the sale to credit."},
                    status=http.HTTP_400_BAD_REQUEST)
            removed = sale.transactions.filter(transaction_type='income').count()
            sale.transactions.filter(transaction_type='income').delete()
            return Response({
                "message": f"Sale #{sale.invoice_number} moved to credit.",
                "payment_status": "Credit", "removed": removed,
            })

        if mode in ('paid', 'cash', 'bank', 'mobile'):
            from .serializers import money_account
            paid = sum(t.amount for t in sale.transactions.all())
            balance = (sale.total_amount or Decimal('0')) - paid
            if balance <= 0:
                return Response({"message": "This sale is already paid in full.",
                                 "payment_status": "Paid"})
            method = 'cash' if mode in ('paid', 'cash') else mode
            account = money_account(request.data.get('account'), 'account')
            Transaction.objects.create(
                sale=sale, amount=balance, payment_method=method,
                deposit_to=account, transaction_type='income',
                reference=str(request.data.get('reference') or '')[:100],
            )
            return Response({
                "message": f"Sale #{sale.invoice_number} marked paid "
                           f"({dict(Transaction.PAYMENT_METHODS).get(method, method)}).",
                "payment_status": "Paid",
            })

        return Response({"error": "mode must be 'credit' or 'paid'."},
                        status=http.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['POST'], permission_classes=[permissions.IsAuthenticated])
    def amend(self, request, pk=None):
        """Change the goods and quantities on an order the customer wants
        altered, then send it for approval.

        Only a **pending** or **approved** order can be amended — a dispatched
        one has already left the shelf. Amending an approved order sends it
        back to **pending**, so an admin re-approves it in Order Management
        before it can be dispatched again. The new lines are stock-checked the
        same way a new sale is (this order's own old lines excluded), so a rep
        cannot promise goods the branch does not have.
        """
        from rest_framework.response import Response
        from rest_framework import status as http
        from django.db import transaction as db_transaction
        from apps.inventory.models import Product
        from .stock_guard import check_lines

        u = request.user
        # The people who raise and approve sales may amend one; the cash desk
        # and back office may not reshape an order.
        if not (u.is_superuser or u.is_admin_role or u.is_manager
                or u.is_sales_manager or u.is_sales_rep):
            return Response({"error": "You cannot edit the goods on an order."},
                            status=http.HTTP_403_FORBIDDEN)

        sale = self.get_object()

        if sale.status not in ('pending', 'approved'):
            return Response(
                {"error": f"Only a pending or approved order can be edited; "
                          f"this one is {sale.get_status_display().lower()}."},
                status=http.HTTP_400_BAD_REQUEST)

        from apps.finance.sales_ledger import SalesLedgerEntry
        if (sale.invoice_number and SalesLedgerEntry.objects
                .filter(invoice_number=sale.invoice_number, status='posted').exists()):
            return Response(
                {"error": "Accounts have already posted this sale to the books. "
                          "Reverse it in Sales Accounting before editing it."},
                status=http.HTTP_400_BAD_REQUEST)

        items = request.data.get('items') or []
        if not items:
            return Response({"error": "An order needs at least one line."},
                            status=http.HTTP_400_BAD_REQUEST)

        # Prices: never below nothing (the same rule the serializer enforces).
        for line in items:
            if line.get('price_at_sale') not in (None, ''):
                try:
                    if float(line['price_at_sale']) < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    return Response({"error": "A price cannot be negative."},
                                    status=http.HTTP_400_BAD_REQUEST)

        # Stock: can the branch fill the new lines? This order's current lines
        # are excluded so swapping them out does not count against the new ones.
        problems = check_lines(
            sale.branch_id,
            [(i.get('product'), i.get('quantity')) for i in items],
            exclude_sale_id=sale.pk, godown=sale.godown,
        )
        if problems:
            return Response({"error": problems}, status=http.HTTP_400_BAD_REQUEST)

        with db_transaction.atomic():
            sale.items.all().delete()
            total = Decimal('0.00')
            for i in items:
                product = Product.objects.get(id=i['product'])
                qty = int(i['quantity'])
                price = Decimal(str(i.get('price_at_sale', product.price)))
                subtotal = price * qty
                SaleItem.objects.create(sale=sale, product=product, quantity=qty,
                                        price_at_sale=price, subtotal=subtotal)
                total += subtotal

            discount = request.data.get('discount', sale.discount)
            discount = Decimal(str(discount or '0.00'))
            if discount < 0:
                discount = Decimal('0.00')
            if discount > total:
                discount = total
            sale.discount = discount
            sale.total_amount = total - discount

            went_back = sale.status == 'approved'
            if went_back:
                # Back to the approval queue — the change needs an admin's nod.
                sale.status = 'pending'
                sale.approved_by = None
                sale.approved_at = None
            sale.save()

        msg = (f"Order #{sale.invoice_number} updated and sent back for approval."
               if went_back else
               f"Order #{sale.invoice_number} updated.")
        return Response({"message": msg, "status": sale.status,
                         "total_amount": str(sale.total_amount)})

    @action(detail=True, methods=['POST'], permission_classes=[permissions.IsAuthenticated])
    def edit_details(self, request, pk=None):
        """Admin-only correction of a sale's header: customer and the reference
        numbers people search by (PI No., LP No., Order No.), plus the total
        amount recorded at the till (`amount_paid`).

        Covers typos and after-the-fact tidying. Items/prices still change
        through ``amend``, and payment status still flips through
        ``set_payment`` — this is only for the fields *around* the goods.

        A sale Accounts have already posted is frozen: reverse the voucher in
        Sales Accounting first.
        """
        from rest_framework.response import Response
        from rest_framework import status as http
        from django.db import transaction as db_transaction

        u = request.user
        if not (u.is_superuser or u.is_admin_role):
            return Response({"error": "Only an admin can edit a receipt's details."},
                            status=http.HTTP_403_FORBIDDEN)

        sale = self.get_object()

        from apps.finance.sales_ledger import SalesLedgerEntry
        if (sale.invoice_number and SalesLedgerEntry.objects
                .filter(invoice_number=sale.invoice_number, status='posted').exists()):
            return Response(
                {"error": "Accounts have already posted this sale to the books. "
                          "Reverse it in Sales Accounting before editing it."},
                status=http.HTTP_400_BAD_REQUEST)

        data = request.data or {}
        updates = {}

        # Customer: pick one on file (id), or type a walk-in name.
        if 'customer' in data:
            cust_id = data.get('customer')
            if cust_id in (None, '', 'null'):
                sale.customer = None
                updates['customer'] = None
            else:
                customer = Customer.objects.filter(pk=cust_id).first()
                if customer is None:
                    return Response({"error": "That customer was not found."},
                                    status=http.HTTP_400_BAD_REQUEST)
                sale.customer = customer
                sale.customer_name = customer.name
                updates['customer'] = customer.pk
                updates['customer_name'] = customer.name
        if 'customer_name' in data:
            name = (data.get('customer_name') or '').strip()
            if not name:
                return Response({"error": "A customer name is required."},
                                status=http.HTTP_400_BAD_REQUEST)
            sale.customer_name = name
            updates['customer_name'] = name

        # Reference numbers. PI No. is kept unique across sales (it is a key
        # supplier bill people search by) — a repeat on another sale is a typing
        # mistake and must be rejected.
        for field in ('pi_number', 'lp_number', 'order_number'):
            if field in data:
                val = (data.get(field) or '').strip()
                if field == 'pi_number' and not val:
                    return Response({"error": "PI No. is required."},
                                    status=http.HTTP_400_BAD_REQUEST)
                if field == 'pi_number' and val:
                    clash = (Sale.objects.filter(pi_number__iexact=val)
                             .exclude(pk=sale.pk).first())
                    if clash is not None:
                        return Response(
                            {"error": f'PI No. "{val}" is already on invoice '
                                      f'{clash.invoice_number}.'},
                            status=http.HTTP_400_BAD_REQUEST)
                setattr(sale, field, val)
                updates[field] = val

        # Amount recorded at the till. Keeping the sale total alone — that
        # follows the items — this only moves the till transactions to add up
        # to the figure the admin has set, scaling the existing rows' amounts
        # so the split (cash vs bank, which account) is preserved. A credit
        # sale with no transactions is given one if the admin asks for
        # paid > 0: cash into the branch cash book, which is as close to "the
        # one the shop handles" as the admin can be inferred to mean.
        if 'amount_paid' in data:
            from decimal import Decimal, ROUND_HALF_UP
            try:
                new_paid = Decimal(str(data.get('amount_paid') or '0'))
            except Exception:
                return Response({"error": "Amount paid is not a number."},
                                status=http.HTTP_400_BAD_REQUEST)
            if new_paid < 0:
                return Response({"error": "Amount paid cannot be negative."},
                                status=http.HTTP_400_BAD_REQUEST)
            if new_paid > (sale.total_amount or Decimal('0')):
                return Response(
                    {"error": "Amount paid cannot exceed the sale total "
                              f"(TZS {sale.total_amount:,.0f})."},
                    status=http.HTTP_400_BAD_REQUEST)

            txns = list(sale.transactions.filter(transaction_type='income'))
            current = sum((t.amount for t in txns), Decimal('0'))
            with db_transaction.atomic():
                if not txns:
                    if new_paid > 0:
                        from .serializers import money_account
                        account = money_account(data.get('account'), 'account')
                        Transaction.objects.create(
                            sale=sale, amount=new_paid, payment_method='cash',
                            deposit_to=account, transaction_type='income',
                        )
                elif current == 0:
                    # Rows exist but sum to zero; put the whole new amount on the first.
                    txns[0].amount = new_paid
                    txns[0].save(update_fields=['amount'])
                    for extra in txns[1:]:
                        extra.delete()
                else:
                    # Scale each row so the sum lands on new_paid exactly.
                    scaled = []
                    running = Decimal('0')
                    for i, t in enumerate(txns):
                        if i == len(txns) - 1:
                            amt = new_paid - running
                        else:
                            amt = (t.amount * new_paid / current).quantize(
                                Decimal('0.01'), rounding=ROUND_HALF_UP)
                            running += amt
                        scaled.append((t, amt))
                    for t, amt in scaled:
                        if amt == 0:
                            t.delete()
                        else:
                            t.amount = amt
                            t.save(update_fields=['amount'])
            updates['amount_paid'] = str(new_paid)

        if not updates:
            return Response({"error": "Nothing to change."},
                            status=http.HTTP_400_BAD_REQUEST)

        # All updates applied above either via setattr or helpers; persist what
        # setattr changed (customer, names, references).
        sale.save()
        return Response({
            "message": f"Receipt {sale.invoice_number} updated.",
            "updates": updates,
        })

    @action(detail=True, methods=['GET'])
    def receipt(self, request, pk=None):
        sale = self.get_object()
        from .utils import render_to_pdf
        company, currency, tax_rate = _company_ctx()
        items = [{
            'code': getattr(it.product, 'sku', '') or '',
            'description': it.product.name,
            'qty': it.quantity,
            'uom': _uom(it.product),
            'price': it.price_at_sale,
            'total': it.subtotal,
        } for it in sale.items.all()]
        subtotal_ex, tax_amount, total = _money_breakdown(sale.total_amount, tax_rate)
        discount = float(sale.discount or 0)
        gross_subtotal = float((sale.total_amount or 0) + (sale.discount or 0))
        ctx = {
            'doc': {
                'type': 'TAX INVOICE', 'number_label': 'Invoice No.',
                'number': sale.invoice_number, 'date': sale.created_at,
                'lp_number': sale.lp_number, 'pi_number': sale.pi_number,
                'order_number': sale.order_number,
                'valid_until': None, 'page': '1/1',
                'branch': sale.branch.name if sale.branch else '',
                'contact': _person(sale.user),
                'authorized_by': _person(sale.approved_by),
                'status': sale.status, 'payment_term': 'Cash Basis',
                'delivery_label': '', 'authorised_block': True,
                'auth_note': 'To be printed, signed and stamped before issuing to the customer.',
            },
            'company': company,
            'customer': {
                'name': sale.customer.name if sale.customer else sale.customer_name,
                'phone': sale.customer.phone if sale.customer else '',
                'address': sale.customer.address if sale.customer else '',
                'tin': sale.customer.tin if sale.customer else '',
                'vrn': sale.customer.vrn if sale.customer else '',
            },
            'items': items, 'currency': currency,
            'subtotal_ex': subtotal_ex, 'tax_rate': tax_rate,
            'tax_amount': tax_amount, 'total': total,
            'discount': discount, 'gross_subtotal': gross_subtotal,
            'amount_words': _amount_in_words(total, currency),
        }
        return render_to_pdf('sales/pdf_document.html', ctx)

    @action(detail=True, methods=['GET'])
    def delivery_note(self, request, pk=None):
        sale = self.get_object()
        from .utils import render_to_pdf
        from django.utils import timezone
        company, currency, tax_rate = _company_ctx()
        items = [{
            'code': getattr(it.product, 'sku', '') or '',
            'description': it.product.name,
            'qty': it.quantity,
            'delivered': it.delivered_quantity or 0,
            'remaining': it.outstanding_quantity,
            'uom': _uom(it.product),
        } for it in sale.items.all()]
        any_remaining = any(it['remaining'] > 0 for it in items)
        from .models import load_of, SaleItemDelivery
        total_weight, unweighed = load_of(sale.items.all())
        # The day the goods went out, never the day the note is printed: the
        # latest dispatch round (a part order's note covers everything sent so
        # far), else the sale's dispatch date; only an undispatched sale, whose
        # note is a preview, falls back to today.
        last_round = (SaleItemDelivery.objects.filter(item__sale=sale)
                      .order_by('-delivered_at').values_list('delivered_at', flat=True).first())
        dispatch_date = timezone.localtime(last_round or sale.dispatched_at or timezone.now())
        ctx = {
            'doc': {
                'type': 'DELIVERY NOTE', 'number_label': 'Delivery No.',
                'number': sale.invoice_number, 'invoice_ref': sale.invoice_number,
                'lp_number': sale.lp_number, 'pi_number': sale.pi_number,
                'order_number': sale.order_number,
                'date': dispatch_date, 'page': '1/1',
                'branch': sale.branch.name if sale.branch else '',
                'contact': _person(sale.user), 'status': sale.status,
                'recipient_label': 'Ship To',
                'lorry_info': sale.lorry_info,
                'store_keeper': _person(sale.store_keeper),
                'total_weight': total_weight,
                'unweighed': unweighed,
                'any_remaining': any_remaining,
            },
            'company': company,
            'customer': {
                'name': sale.customer.name if sale.customer else sale.customer_name,
                'phone': sale.customer.phone if sale.customer else '',
                'address': sale.customer.address if sale.customer else '',
                'tin': sale.customer.tin if sale.customer else '',
                'vrn': sale.customer.vrn if sale.customer else '',
            },
            'items': items, 'currency': currency,
        }
        return render_to_pdf('sales/pdf_delivery_note.html', ctx)

class POSView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/pos.html'

    def get_context_data(self, **kwargs):
        from apps.core.models import SystemSettings
        from apps.users.permissions import home_branch
        context = super().get_context_data(**kwargs)
        context['allow_negative_stock'] = SystemSettings.negative_stock_allowed()
        from apps.users.permissions import home_godown
        home = home_branch(self.request.user)
        context['home_branch_id'] = home.pk if home is not None else ''
        tied = home_godown(self.request.user)
        context['home_godown_id'] = tied.pk if tied is not None else ''
        return context

class SaleListView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/sale_list.html'

class CreditSaleListView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/credit_sales.html'

class PaymentsReportView(LoginRequiredMixin, TemplateView):
    """Collections report: all sale payments grouped by method (cash, bank,
    mobile, credit) over a date range, with totals and a transaction list.
    Used by the Sales & Credit Manager to track money coming in."""
    template_name = 'sales/payments_report.html'

    def get_context_data(self, **kwargs):
        from django.db.models import Sum, Count
        from django.utils import timezone
        ctx = super().get_context_data(**kwargs)
        params = self.request.GET
        today = timezone.now().date()
        date_from = (params.get('date_from') or '').strip() or today.replace(day=1).isoformat()
        date_to = (params.get('date_to') or '').strip() or today.isoformat()

        qs = Transaction.objects.filter(
            transaction_type='income',
            created_at__date__gte=date_from,
            created_at__date__lte=date_to,
        )

        METHODS = [('cash', 'Cash'), ('bank', 'Bank Transfer'),
                   ('mobile', 'Mobile Money'), ('credit', 'Credit')]
        buckets = {k: {'key': k, 'label': lbl, 'total': 0.0, 'count': 0} for k, lbl in METHODS}
        for r in qs.values('payment_method').annotate(total=Sum('amount'), count=Count('id')):
            key = r['payment_method']
            b = buckets.get(key) or {'key': key, 'label': (key or 'Other').title(), 'total': 0.0, 'count': 0}
            b['total'] = float(r['total'] or 0)
            b['count'] = r['count']
            buckets[key] = b

        methods = list(buckets.values())
        ctx['methods'] = methods
        ctx['total_all'] = sum(m['total'] for m in methods)
        ctx['count_all'] = sum(m['count'] for m in methods)
        ctx['transactions'] = (qs.select_related('sale', 'sale__customer')
                               .order_by('-created_at')[:200])
        ctx['date_from'] = date_from
        ctx['date_to'] = date_to
        return ctx

class RecentSaleListView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/recent_sales.html'

class CustomerListView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/customer_list.html'

class CustomerCreateView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/customer_create.html'

class CustomerImportView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/customer_import.html'

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin

class OrderManagementView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'sales/order_management.html'

    def test_func(self):
        u = self.request.user
        # Approvers: admins, general managers, and the Sales & Credit Manager.
        return u.is_superuser or u.is_admin_role or u.is_manager or u.is_sales_manager

class DispatchDashboardView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'sales/dispatch_dashboard.html'

    def test_func(self):
        u = self.request.user
        # The dispatch board is for whoever loads the goods out: admins,
        # managers, and the store keeper who physically dispatches.
        return u.is_superuser or u.is_manager or u.is_admin_role or u.is_store_keeper

class SaleItemViewSet(viewsets.ModelViewSet):
    queryset = SaleItem.objects.all()
    serializer_class = SaleItemSerializer
    permission_classes = [permissions.DjangoModelPermissions]

class VehicleViewSet(viewsets.ModelViewSet):
    queryset = Vehicle.objects.all().order_by('registration_number')
    serializer_class = VehicleSerializer
    permission_classes = [permissions.IsAuthenticated, CanManageVehicles]

    @action(detail=True, methods=['post'])
    def return_vehicle(self, request, pk=None):
        from rest_framework.response import Response
        vehicle = self.get_object()
        vehicle.status = 'active'
        vehicle.save()
        return Response({'status': 'active', 'message': 'Vehicle marked as available'})

class VehicleManagementView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'sales/vehicle_list.html'

    def test_func(self):
        return self.request.user.is_superuser or self.request.user.is_manager or self.request.user.is_admin_role


class TransactionViewSet(viewsets.ModelViewSet):
    queryset = Transaction.objects.all()
    serializer_class = TransactionSerializer
    permission_classes = [permissions.DjangoModelPermissions]

    def get_queryset(self):
        from apps.users.permissions import home_branch
        queryset = super().get_queryset()
        home = home_branch(self.request.user)
        return queryset.filter(sale__branch=home) if home is not None else queryset

    @action(detail=False, methods=['GET'], permission_classes=[permissions.IsAuthenticated])
    def money_accounts(self, request):
        """The cash books and bank accounts a payment can be received into —
        what the seller picks from as "Received into". Names only, no balances."""
        from apps.finance.models import LedgerAccount
        from apps.finance.vouchers import open_the_books, ensure_branch_cash_books
        from apps.users.permissions import home_branch
        open_the_books()
        ensure_branch_cash_books()
        rows = (LedgerAccount.objects
                .filter(kind__in=LedgerAccount.MONEY_KINDS, is_group=False, is_active=True)
                .order_by('kind', 'name', 'id'))
        # A user tied to one shop is offered that shop's own cash book and the
        # company-wide ones (banks, Petty Cash), never another shop's. A user
        # who works across all shops — an overseeing role, or anyone assigned to
        # all branches by leaving their shop blank — sees every cash book and
        # bank. The POS still preselects the cash book of the shop in hand.
        home = home_branch(request.user)
        if home is not None:
            rows = rows.filter(Q(branch__isnull=True) | Q(branch_id=home.pk))
        return Response(list(rows.values('id', 'code', 'name', 'kind', 'branch')))


class CustomerViewSet(viewsets.ModelViewSet):
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    permission_classes = [permissions.DjangoModelPermissions]

    def list(self, request, *args, **kwargs):
        # A customer keyed into the chart of accounts (by hand or bulk import)
        # must be on this list too: let the books grow the sales.Customer for
        # any customer ledger that has none yet. Cheap when nothing is missing.
        try:
            from apps.finance.vouchers import open_the_books
            open_the_books()
        except Exception:
            import logging
            logging.getLogger(__name__).exception('Could not sync customers from the chart')
        return super().list(request, *args, **kwargs)

    @action(detail=True, methods=['GET'], permission_classes=[permissions.IsAuthenticated])
    def account(self, request, pk=None):
        """Running account for this customer: credit they have with us (from
        overpayments on earlier sales) and balance they still owe.

        Derived from `Sale`s + their `Transaction`s so there is nothing to
        keep in sync — same approach the receipt uses. Cancelled sales are
        left out; a sale on credit counts towards what's owed just the same
        as an underpaid cash sale. Services and goods are not distinguished.
        """
        customer = self.get_object()
        sales = Sale.objects.filter(customer=customer).exclude(status='cancelled')
        totals = Decimal('0')
        paid = Decimal('0')
        for sale in sales:
            totals += sale.total_amount or Decimal('0')
            for t in sale.transactions.all():
                if t.transaction_type == 'income':
                    paid += t.amount or Decimal('0')
                else:
                    paid -= t.amount or Decimal('0')
        net = paid - totals
        credit = net if net > 0 else Decimal('0')
        owed = -net if net < 0 else Decimal('0')
        return Response({
            'customer_id': customer.id,
            'customer_name': customer.name,
            'credit': str(credit),   # amount the customer has with us
            'owed': str(owed),       # amount the customer still owes us
            'net': str(net),         # credit − owed, signed
            'sale_count': sales.count(),
        })

    @action(detail=False, methods=['POST'], url_path='import')
    def import_customers(self, request):
        from rest_framework import status
        file = request.FILES.get('file')
        if not file:
            return Response({"error": "No file uploaded"}, status=status.HTTP_400_BAD_REQUEST)

        from .customer_import import import_customers
        created, updated, errors = import_customers(file)
        imported_count = created + updated

        return Response({
            "message": (f"Imported {imported_count} customers "
                        f"({created} new, {updated} updated)"),
            "created": created, "updated": updated,
            "errors": errors
        }, status=status.HTTP_201_CREATED if not errors else status.HTTP_207_MULTI_STATUS)

class QuotationViewSet(viewsets.ModelViewSet):
    queryset = Quotation.objects.all().order_by('-created_at')
    serializer_class = QuotationSerializer
    permission_classes = [permissions.IsAuthenticated, IsSales]

    def get_queryset(self):
        from apps.users.permissions import home_branch
        queryset = super().get_queryset()
        home = home_branch(self.request.user)
        return queryset.filter(branch=home) if home is not None else queryset

    def perform_create(self, serializer):
        # Assign current user and ensure Branch is set (defaulting to first or user's branch logic)
        branch = self.request.user.branch
        if not branch:
             from apps.inventory.models import Branch
             branch = Branch.objects.first()
        serializer.save(created_by=self.request.user, branch=branch)

    @action(detail=True, methods=['GET'])
    def pdf(self, request, pk=None):
        quote = self.get_object()
        from .utils import render_to_pdf
        company, currency, tax_rate = _company_ctx()
        items = [{
            'code': getattr(it.product, 'sku', '') or '',
            'description': it.product.name,
            'qty': it.quantity,
            'uom': _uom(it.product),
            'price': it.unit_price,
            'total': it.total_price,
        } for it in quote.items.all()]
        subtotal_ex, tax_amount, total = _money_breakdown(quote.total_amount, tax_rate)
        ctx = {
            'doc': {
                'type': 'QUOTATION', 'number_label': 'Quotation No.',
                'number': 'QT-%s' % quote.id, 'date': quote.created_at,
                'valid_until': quote.valid_until, 'page': '1/1',
                'branch': quote.branch.name if quote.branch else '',
                'contact': _person(quote.created_by),
                'authorized_by': _person(quote.created_by),
                'status': None, 'payment_term': 'Valid as quoted',
                'delivery_label': '', 'authorised_block': False,
            },
            'company': company,
            'customer': {
                'name': quote.customer.name if quote.customer else quote.customer_name,
                'phone': quote.customer.phone if quote.customer else '',
                'address': quote.customer.address if quote.customer else '',
                'tin': quote.customer.tin if quote.customer else '',
                'vrn': quote.customer.vrn if quote.customer else '',
            },
            'items': items, 'currency': currency,
            'subtotal_ex': subtotal_ex, 'tax_rate': tax_rate,
            'tax_amount': tax_amount, 'total': total,
            'amount_words': _amount_in_words(total, currency),
        }
        return render_to_pdf('sales/pdf_document.html', ctx)

class QuotationListView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/quotation_list.html'

class QuotationCreateView(LoginRequiredMixin, TemplateView):
    template_name = 'sales/quotation_create.html'



class SalesReturnViewSet(viewsets.ModelViewSet):
    """Sales returns: file one, read the register, drill into one.

    `create` is the real action — the serializer is read-only, so the body
    carries the ingredients (`sale`, `lines`, refund method / account /
    godown, reason) and `returns.post_return` does the rest in one
    transaction (stock back in, Journal voucher posted, SalesReturn saved).
    An existing return is never edited — mistakes are reversed via the
    posted Journal voucher and a fresh return is filed."""
    serializer_class = SalesReturnSerializer
    queryset = (SalesReturn.objects
                .select_related('sale', 'refund_account', 'godown', 'voucher', 'created_by')
                .prefetch_related('lines__sale_item__product'))
    http_method_names = ['get', 'post', 'head', 'options']

    def get_permissions(self):
        from apps.users.permissions import CanHandleSalesReturn
        if self.request.method in permissions.SAFE_METHODS:
            return [permissions.IsAuthenticated()]
        return [permissions.IsAuthenticated(), CanHandleSalesReturn()]

    def get_queryset(self):
        qs = super().get_queryset()
        sale = self.request.query_params.get('sale')
        if sale:
            qs = qs.filter(sale_id=sale)
        return qs

    def create(self, request, *args, **kwargs):
        from .returns import post_return
        from rest_framework.exceptions import ValidationError
        data = request.data or {}
        sale_id = data.get('sale')
        if not sale_id:
            return Response({'detail': 'Say which sale this return is against.'}, status=400)

        from .serializers import money_account
        refund_method = (data.get('refund_method') or '').strip()
        refund_account = None
        if refund_method and refund_method != 'credit':
            raw_account = data.get('refund_account')
            if raw_account in (None, ''):
                return Response({'detail': 'Pick the cash book or bank the refund came out of.'},
                                status=400)
            try:
                refund_account = money_account(raw_account, field='refund_account')
            except ValidationError as exc:
                return Response({'detail': 'Pick a valid cash book or bank.'}, status=400)

        from apps.inventory.models import Godown
        godown = None
        raw_godown = data.get('godown')
        if raw_godown not in (None, ''):
            godown = Godown.objects.filter(pk=raw_godown).first()
            if godown is None:
                return Response({'detail': 'That godown does not exist.'}, status=400)

        raw_date = (data.get('return_date') or '').strip()
        return_date = None
        if raw_date:
            from datetime import date as _date
            try:
                return_date = _date.fromisoformat(raw_date[:10])
            except ValueError:
                return Response({'detail': 'Return date must be YYYY-MM-DD.'}, status=400)

        try:
            sr = post_return(
                sale=sale_id,
                lines=data.get('lines') or [],
                refund_method=refund_method,
                refund_account=refund_account,
                godown=godown,
                reason=(data.get('reason') or ''),
                user=request.user,
                return_date=return_date,
                request=request,
            )
        except ValidationError as exc:
            detail = exc.detail.get('detail', exc.detail) if isinstance(exc.detail, dict) else exc.detail
            if isinstance(detail, (list, tuple)):
                detail = ' '.join(str(d) for d in detail)
            return Response({'detail': str(detail)}, status=400)
        return Response(self.get_serializer(sr).data, status=201)

    @action(detail=False, methods=['get'], url_path='lookup')
    def lookup_sale(self, request):
        """Find a sale by invoice number and return its lines in the shape the
        new-return form needs: product, sold qty, dispatched qty, already-
        returned qty, and what's still open to return."""
        from .returns import returnable_quantity, returned_quantity
        invoice = (request.query_params.get('invoice') or '').strip()
        if not invoice:
            return Response({'detail': 'Give an invoice number.'}, status=400)
        sale = (Sale.objects
                .select_related('customer', 'godown', 'branch')
                .prefetch_related('items__product')
                .filter(invoice_number__iexact=invoice).first())
        if sale is None:
            return Response({'detail': f'No sale with invoice {invoice}.'}, status=404)
        lines = []
        for it in sale.items.all():
            already = returned_quantity(it)
            open_qty = returnable_quantity(it)
            lines.append({
                'id': it.id,
                'product_name': it.product.name,
                'product_unit': it.product.get_unit_display(),
                'sold_quantity': it.quantity,
                'delivered_quantity': it.delivered_quantity,
                'already_returned': already,
                'returnable_quantity': open_qty,
                'unit_price': str(it.price_at_sale),
            })
        return Response({
            'id': sale.id,
            'invoice_number': sale.invoice_number,
            'customer_name': sale.customer_name,
            'customer_id': sale.customer_id,
            'status': sale.status,
            'branch_id': sale.branch_id,
            'godown_id': sale.godown_id,
            'godown_name': sale.godown.name if sale.godown else '',
            'total_amount': str(sale.total_amount),
            'items': lines,
        })


class SalesReturnListView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'sales/sales_return_list.html'
    def test_func(self):
        from apps.users.permissions import CanHandleSalesReturn
        return CanHandleSalesReturn().has_permission(self.request, self)


class SalesReturnCreateView(LoginRequiredMixin, UserPassesTestMixin, TemplateView):
    template_name = 'sales/sales_return_form.html'
    def test_func(self):
        from apps.users.permissions import CanHandleSalesReturn
        return CanHandleSalesReturn().has_permission(self.request, self)


class SalesReturnDetailView(LoginRequiredMixin, UserPassesTestMixin, DetailView):
    model = SalesReturn
    template_name = 'sales/sales_return_detail.html'
    context_object_name = 'sr'
    def test_func(self):
        from apps.users.permissions import CanHandleSalesReturn
        return CanHandleSalesReturn().has_permission(self.request, self)


from django.contrib.auth.decorators import login_required

@login_required
def download_customer_template(request):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="customer_import_template.csv"'

    from .customer_import import EXAMPLE, HEADERS
    response.write('\ufeff')  # BOM, so Excel opens it as UTF-8
    writer = csv.writer(response)
    writer.writerow(HEADERS)
    writer.writerow(EXAMPLE)
    return response


