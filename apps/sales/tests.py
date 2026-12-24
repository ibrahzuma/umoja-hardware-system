"""POS customer capture, and newest-first ordering of the dated lists."""

from decimal import Decimal

from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase

from apps.inventory.models import Branch, Category, Product, PurchaseOrder, Supplier
from apps.sales.models import Customer, Quotation, Sale, Transaction
from apps.users.models import User


# PI No. is required on every sale keyed in the browser, and unique.
_pi_seq = __import__('itertools').count(1)


def next_pi():
    return f'PI-T{next(_pi_seq)}'


class PosCustomerCaptureTest(TestCase):
    """At the till the cashier types a name: an existing customer is matched,
    a new one is registered. Both need the API to cooperate."""

    @classmethod
    def setUpTestData(cls):
        # Real permissions come from the seeded groups, not the role field.
        call_command('create_roles', verbosity=0)

    def setUp(self):
        self.branch = Branch.objects.create(name='Main Branch')
        self.rep = User.objects.create_user(username='till_rep', password='pw', role='sales_rep')
        self.rep.groups.add(Group.objects.get(name='Sales Representative'))
        self.client.force_login(self.rep)

    def test_sales_rep_can_see_the_customers_to_pick_from(self):
        Customer.objects.create(name='Kibo Traders', phone='0700000001')
        response = self.client.get('/api/customers/')
        self.assertEqual(response.status_code, 200)
        names = [c['name'] for c in response.json()]
        self.assertIn('Kibo Traders', names)

    def test_sales_rep_can_register_a_new_customer_from_the_till(self):
        """The POS posts here when the typed name is not already on the system.
        A 403 would strand the cashier mid-sale."""
        response = self.client.post(
            '/api/customers/', {'name': 'Mbeya Hardware', 'phone': '0755123456'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201, response.content[:200])
        self.assertTrue(Customer.objects.filter(name='Mbeya Hardware').exists())

    def test_customers_come_back_in_alphabetical_order(self):
        """The till picks from this list by name, so it is ordered by name."""
        for name in ('Zanzibar Stores', 'Arusha Depot', 'Mwanza Const'):
            Customer.objects.create(name=name)
        names = [c['name'] for c in self.client.get('/api/customers/').json()]
        self.assertEqual(names, sorted(names))


class NewestFirstOrderingTest(TestCase):
    """Dated records read newest at the top, wherever they are listed."""

    def setUp(self):
        self.branch = Branch.objects.create(name='Main Branch')
        self.category = Category.objects.create(name='Construction')
        self.supplier = Supplier.objects.create(name='Kibo Suppliers')
        self.product = Product.objects.create(
            name='Cement', category=self.category, price=18000, cost=15000)
        self.admin = User.objects.create_superuser(
            username='order_admin', password='pw', email='a@example.com')
        self.client.force_login(self.admin)

    def test_sales_are_listed_newest_first(self):
        for i in range(3):
            Sale.objects.create(invoice_number=f'INV-{i}', branch=self.branch,
                                total_amount=Decimal('1000'))
        invoices = [s['invoice_number'] for s in self.client.get('/api/sales/').json()]
        self.assertEqual(invoices, ['INV-2', 'INV-1', 'INV-0'])

    def test_purchase_orders_are_listed_newest_first(self):
        made = [PurchaseOrder.objects.create(supplier=self.supplier, branch=self.branch)
                for _ in range(3)]
        ids = [po['id'] for po in self.client.get('/api/purchase-orders/').json()]
        self.assertEqual(ids, [po.id for po in reversed(made)])

    def test_quotations_are_listed_newest_first(self):
        made = [Quotation.objects.create(branch=self.branch, customer_name=f'C{i}')
                for i in range(3)]
        ids = [q['id'] for q in self.client.get('/api/quotations/').json()]
        self.assertEqual(ids, [q.id for q in reversed(made)])

    def test_payments_are_listed_newest_first(self):
        sale = Sale.objects.create(invoice_number='INV-PAY', branch=self.branch,
                                   total_amount=Decimal('3000'))
        made = [Transaction.objects.create(sale=sale, amount=Decimal('1000')) for _ in range(3)]
        ids = [t['id'] for t in self.client.get('/api/transactions/').json()]
        self.assertEqual(ids, [t.id for t in reversed(made)])

    def test_default_ordering_is_declared_on_the_models(self):
        """Ordering lives on the model so every listing inherits it — templates,
        API and reports alike — rather than each view remembering."""
        self.assertEqual(list(Sale._meta.ordering), ['-created_at', '-id'])
        self.assertEqual(list(PurchaseOrder._meta.ordering), ['-created_at', '-id'])
        self.assertEqual(list(Transaction._meta.ordering), ['-created_at', '-id'])
        self.assertEqual(list(Quotation._meta.ordering), ['-created_at', '-id'])
        # Master data stays alphabetical: it is searched by name, not read as a timeline.
        self.assertEqual(list(Customer._meta.ordering), ['name'])
        self.assertEqual(list(Supplier._meta.ordering), ['name'])


class TillChangesTest(TestCase):
    """The trial-run stock switch, a price changed at the till, and the cash
    book or bank a payment is received into."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.core.models import SystemSettings
        from apps.finance.models import LedgerAccount
        from apps.inventory.models import Stock
        self.settings, _ = SystemSettings.objects.get_or_create(id=1)
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        self.nails = Product.objects.create(name='NAILS', category=cat, cost=1000, price=2000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=5)
        Stock.objects.create(product=self.nails, branch=self.branch, quantity=0)
        self.drawer = LedgerAccount.objects.create(kind='cash', name='Shop Drawer')
        self.revenue = LedgerAccount.objects.create(kind='income', name='Odd Income')
        self.rep = User.objects.create_user(username='till_rep', password='pw', role='sales_rep')
        self.rep.groups.add(Group.objects.get(name='Sales Representative'))
        self.admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        self.client.force_login(self.rep)

    def trial(self, on):
        self.settings.allow_negative_stock = on
        self.settings.save()

    def sell(self, lines, **payment):
        # A sale left unpaid is on credit, which needs a registered customer
        # (walk-in is cash only); a paid one stays a walk-in.
        customer = None if payment else Customer.objects.get_or_create(name='Till Credit Co')[0].id
        body = {'branch': self.branch.id, 'customer_name': 'Walk-in Customer',
                'customer': customer, 'salesperson_name': 'Till Rep', 'pi_number': next_pi(),
                'items': [{'product': p.id, 'quantity': q, **({'price_at_sale': pr} if pr is not None else {})}
                          for p, q, pr in lines]}
        if payment:
            body['payment_details'] = payment
        return self.client.post('/api/sales/', body, content_type='application/json')

    # --- 1. trial run --------------------------------------------------------
    def test_out_of_stock_is_refused_outside_the_trial_run(self):
        self.trial(False)
        self.assertEqual(self.sell([(self.nails, 3, None)]).status_code, 400)

    def test_the_trial_run_sells_out_of_stock_items(self):
        self.trial(True)
        res = self.sell([(self.nails, 3, None), (self.cement, 9, None)])
        self.assertEqual(res.status_code, 201, res.content)

    def test_dispatch_in_the_trial_run_takes_stock_below_zero(self):
        from apps.inventory.models import Stock
        self.trial(True)
        sale = Sale.objects.get(id=self.sell([(self.cement, 8, None)]).json()['id'])
        sale.status = 'approved'
        sale.save()
        self.client.force_login(self.admin)
        res = self.client.post(f'/api/sales/{sale.id}/dispatch_order/',
                               {'store_keeper': self.admin.id, 'lorry_info': 'T 123 ABC'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(Stock.objects.get(product=self.cement, branch=self.branch).quantity, -3)

    def test_a_refused_dispatch_moves_no_stock(self):
        from apps.inventory.models import Stock
        sale = Sale.objects.create(invoice_number='D-1', branch=self.branch, total_amount=1, status='approved')
        from apps.sales.models import SaleItem
        SaleItem.objects.create(sale=sale, product=self.cement, quantity=2, price_at_sale=1, subtotal=2)
        SaleItem.objects.create(sale=sale, product=self.nails, quantity=4, price_at_sale=1, subtotal=4)
        self.trial(False)
        self.client.force_login(self.admin)
        res = self.client.post(f'/api/sales/{sale.id}/dispatch_order/',
                               {'store_keeper': self.admin.id, 'lorry_info': 'T 123 ABC'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 400)
        # The cement line was fine, but nothing leaves on a refused dispatch.
        self.assertEqual(Stock.objects.get(product=self.cement, branch=self.branch).quantity, 5)

    def test_only_an_admin_flips_the_switch(self):
        self.trial(False)
        manager = User.objects.create_user(username='mgr', password='pw', role='manager')
        self.client.force_login(manager)
        self.client.post('/settings/', {'company_name': 'Umoja', 'tax_rate': '18',
                                        'allow_negative_stock': 'on'})
        self.settings.refresh_from_db()
        self.assertFalse(self.settings.allow_negative_stock)
        self.client.force_login(self.admin)
        self.client.post('/settings/', {'company_name': 'Umoja', 'tax_rate': '18',
                                        'allow_negative_stock': 'on'})
        self.settings.refresh_from_db()
        self.assertTrue(self.settings.allow_negative_stock)

    # --- 2. price ------------------------------------------------------------
    def test_the_seller_can_change_the_price(self):
        res = self.sell([(self.cement, 2, 18500)])
        self.assertEqual(res.status_code, 201, res.content)
        sale = Sale.objects.get(id=res.json()['id'])
        self.assertEqual(sale.items.get().price_at_sale, Decimal('18500'))
        self.assertEqual(sale.total_amount, Decimal('37000'))

    def test_a_negative_price_is_refused(self):
        self.assertEqual(self.sell([(self.cement, 1, -5)]).status_code, 400)

    # --- 4. received into ----------------------------------------------------
    def test_the_payment_records_where_the_money_went(self):
        res = self.sell([(self.cement, 1, None)], method='cash', amount=20000, account=self.drawer.id)
        self.assertEqual(res.status_code, 201, res.content)
        txn = Transaction.objects.get(sale_id=res.json()['id'])
        self.assertEqual(txn.deposit_to, self.drawer)

    def test_money_cannot_be_received_into_an_income_ledger(self):
        res = self.sell([(self.cement, 1, None)], method='cash', amount=20000, account=self.revenue.id)
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Sale.objects.exists())

    def test_the_seller_sees_the_cash_books_and_banks(self):
        rows = self.client.get('/api/transactions/money_accounts/').json()
        names = {r['name'] for r in rows}
        self.assertIn('Shop Drawer', names)
        self.assertNotIn('Odd Income', names)
        self.assertTrue(all(r['kind'] in ('cash', 'bank') for r in rows))

    def test_the_pos_page_renders(self):
        res = self.client.get('/sales/pos/')
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'id="itemPicker"')
        self.assertContains(res, 'id="receivedInto"')
        self.assertContains(res, 'id="walkinName"')


class WalkinNameIsReferenceOnlyTest(TestCase):
    """A name typed for a walk-in at the till is a reference on the sale only. It
    is NOT turned into a sales.Customer and so never reaches the chart of
    accounts. Only a customer the seller actually picks is linked and on file."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=50)
        self.rep = User.objects.create_user(username='till_rep', password='pw', role='sales_rep')
        self.rep.groups.add(Group.objects.get(name='Sales Representative'))
        self.client.force_login(self.rep)

    def sell(self, **extra):
        # Walk-in is for cash sales only, so these sales are paid in full.
        body = {'branch': self.branch.id, 'salesperson_name': 'Till Rep', 'pi_number': next_pi(),
                'items': [{'product': self.cement.id, 'quantity': 1}],
                'payment_details': {'amount': '20000', 'method': 'cash'}, **extra}
        return self.client.post('/api/sales/', body, content_type='application/json')

    def test_a_typed_walkin_name_stays_a_reference(self):
        from apps.finance.models import LedgerAccount
        before = Customer.objects.count()
        res = self.sell(customer_name='Juma Mason')
        self.assertEqual(res.status_code, 201, res.content)
        sale = Sale.objects.get(id=res.json()['id'])
        self.assertEqual(sale.customer_name, 'Juma Mason')          # kept on the sale
        self.assertIsNone(sale.customer)                            # but not a Customer
        self.assertEqual(Customer.objects.count(), before)         # nobody created
        self.assertFalse(LedgerAccount.objects.filter(             # not on the chart of accounts
            kind='customer', name__iexact='Juma Mason').exists())

    def test_an_anonymous_walkin_creates_nobody(self):
        before = Customer.objects.count()
        res = self.sell(customer_name='Walk-in Customer')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Customer.objects.count(), before)
        self.assertIsNone(Sale.objects.get(id=res.json()['id']).customer)

    def test_a_typed_name_is_not_linked_even_if_it_matches_a_customer(self):
        # Reference only: a typed name never auto-links. To bill a known
        # customer the seller picks them (see the next test).
        Customer.objects.create(name='Existing Co')
        res = self.sell(customer_name='existing co')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Customer.objects.filter(name__iexact='existing co').count(), 1)
        self.assertIsNone(Sale.objects.get(id=res.json()['id']).customer)

    def test_a_picked_customer_is_linked_to_the_sale(self):
        picked = Customer.objects.create(name='Picked Ltd')
        res = self.sell(customer=picked.id, customer_name='Picked Ltd')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Sale.objects.get(id=res.json()['id']).customer, picked)


class ConvertPaymentTest(TestCase):
    """A saved sale can be moved between paid (cash/bank) and credit from the
    sales list, by adding or removing its payments."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=50)
        self.mgr = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)
        self.client.force_login(self.mgr)

    def _make_sale(self, paid=False, walk_in=False):
        # Moving between paid and credit needs somebody on the books; a walk-in
        # (cash only) is made paid.
        customer = None if walk_in else Customer.objects.get_or_create(name='Convert Co')[0]
        body = {'branch': self.branch.id, 'customer': customer and customer.id,
                'customer_name': customer.name if customer else 'Walk-in Customer',
                'salesperson_name': 'Till Rep', 'pi_number': next_pi(),
                'items': [{'product': self.cement.id, 'quantity': 1}]}
        if paid:
            body['payment_details'] = {'amount': '20000', 'method': 'cash'}
        res = self.client.post('/api/sales/', body, content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        return Sale.objects.get(id=res.json()['id'])

    def test_cash_sale_can_be_moved_to_credit(self):
        sale = self._make_sale(paid=True)
        self.assertTrue(sale.transactions.exists())
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'credit'}, content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(sale.transactions.exists())           # money reversed

    def test_a_walk_in_sale_cannot_be_moved_to_credit(self):
        sale = self._make_sale(paid=True, walk_in=True)
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'credit'}, content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.assertTrue(sale.transactions.exists())             # still paid

    def test_credit_sale_can_be_marked_paid(self):
        sale = self._make_sale(paid=False)
        self.assertEqual(sale.transactions.count(), 0)
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'paid', 'method': 'cash'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        paid = sum(t.amount for t in sale.transactions.all())
        self.assertEqual(paid, sale.total_amount)              # balance recorded

    def test_marking_an_already_paid_sale_paid_adds_nothing(self):
        sale = self._make_sale(paid=True)
        before = sale.transactions.count()
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'paid', 'method': 'cash'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(sale.transactions.count(), before)

    def test_converting_to_credit_can_assign_a_customer(self):
        sale = self._make_sale(paid=True, walk_in=True)
        self.assertIsNone(sale.customer)                       # a walk-in reference
        debtor = Customer.objects.create(name='Abdul Hardware')
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'credit', 'customer': debtor.id},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.customer, debtor)                # pinned to a real debtor
        self.assertEqual(sale.customer_name, 'Abdul Hardware')
        self.assertFalse(sale.transactions.exists())

    def test_an_unknown_customer_is_refused(self):
        sale = self._make_sale(paid=True)
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'credit', 'customer': 999999},
                               content_type='application/json')
        self.assertEqual(res.status_code, 400, res.content)

    def test_a_sales_rep_cannot_convert(self):
        sale = self._make_sale(paid=True)
        rep = User.objects.create_user(username='rep2', password='pw', role='sales_rep')
        rep.groups.add(Group.objects.get(name='Sales Representative'))
        self.client.force_login(rep)
        res = self.client.post(f'/api/sales/{sale.id}/set_payment/',
                               {'mode': 'credit'}, content_type='application/json')
        self.assertEqual(res.status_code, 403, res.content)


class DeliveryNoteShowsReferenceNumbersTest(TestCase):
    """The delivery note prints LP No., PI No. and Order No. when the sale
    carries them — the same references the invoice shows."""

    def test_the_numbers_render_when_present(self):
        from django.template.loader import render_to_string
        from django.utils import timezone
        html = render_to_string('sales/pdf_delivery_note.html', {
            'doc': {'type': 'DELIVERY NOTE', 'number_label': 'Delivery No.',
                    'number': 'INV1', 'invoice_ref': 'INV1',
                    'lp_number': 'LP-7', 'pi_number': 'PI-9', 'order_number': 'ORD-3',
                    'date': timezone.now(), 'page': '1/1'},
            'company': {}, 'customer': {}, 'items': [], 'currency': 'TZS',
        })
        for label, value in [('LP No.', 'LP-7'), ('PI No.', 'PI-9'), ('Order No.', 'ORD-3')]:
            self.assertIn(label, html)
            self.assertIn(value, html)

    def test_the_rows_are_hidden_when_blank(self):
        from django.template.loader import render_to_string
        from django.utils import timezone
        html = render_to_string('sales/pdf_delivery_note.html', {
            'doc': {'type': 'DELIVERY NOTE', 'number_label': 'Delivery No.',
                    'number': 'INV1', 'date': timezone.now(), 'page': '1/1'},
            'company': {}, 'customer': {}, 'items': [], 'currency': 'TZS',
        })
        self.assertNotIn('LP No.', html)
        self.assertNotIn('PI No.', html)


class AmendOrderTest(TestCase):
    """A sales rep edits the goods/quantities on a pending or approved order;
    an edit to an approved order sends it back to pending for admin approval."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        self.nails = Product.objects.create(name='NAILS', category=cat, cost=1000, price=2000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=50)
        Stock.objects.create(product=self.nails, branch=self.branch, quantity=50)
        self.rep = User.objects.create_user(username='till_rep', password='pw', role='sales_rep')
        self.rep.groups.add(Group.objects.get(name='Sales Representative'))
        self.client.force_login(self.rep)

    def _sale(self, status='pending', approver=None):
        from apps.sales.models import SaleItem
        sale = Sale.objects.create(branch=self.branch, customer_name='Walk-in Customer',
                                   invoice_number=f'AMEND{status}', status=status,
                                   approved_by=approver, total_amount=40000)
        SaleItem.objects.create(sale=sale, product=self.cement, quantity=2,
                                price_at_sale=20000, subtotal=40000)
        return sale

    def _amend(self, sale, items):
        return self.client.post(f'/api/sales/{sale.id}/amend/',
                                {'items': items}, content_type='application/json')

    def test_rep_changes_goods_on_a_pending_order(self):
        sale = self._sale('pending')
        res = self._amend(sale, [{'product': self.nails.id, 'quantity': 3}])
        self.assertEqual(res.status_code, 200, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'pending')
        self.assertEqual(sale.items.count(), 1)
        line = sale.items.first()
        self.assertEqual(line.product, self.nails)
        self.assertEqual(line.quantity, 3)
        self.assertEqual(sale.total_amount, 6000)       # 3 x 2000

    def test_editing_an_approved_order_sends_it_back_for_approval(self):
        admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        sale = self._sale('approved', approver=admin)
        res = self._amend(sale, [{'product': self.cement.id, 'quantity': 1}])
        self.assertEqual(res.status_code, 200, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'pending')        # back to the queue
        self.assertIsNone(sale.approved_by)

    def test_a_dispatched_order_cannot_be_edited(self):
        sale = self._sale('dispatched')
        res = self._amend(sale, [{'product': self.nails.id, 'quantity': 1}])
        self.assertEqual(res.status_code, 400, res.content)

    def test_goods_the_branch_cannot_fill_are_refused(self):
        sale = self._sale('pending')
        res = self._amend(sale, [{'product': self.cement.id, 'quantity': 999}])
        self.assertEqual(res.status_code, 400, res.content)

    def test_an_empty_order_is_refused(self):
        sale = self._sale('pending')
        res = self._amend(sale, [])
        self.assertEqual(res.status_code, 400, res.content)

    def test_a_cashier_cannot_edit_goods(self):
        sale = self._sale('pending')
        cashier = User.objects.create_user(username='till', password='pw', role='cashier')
        cashier.groups.add(Group.objects.get(name='Cashier'))
        self.client.force_login(cashier)
        res = self._amend(sale, [{'product': self.nails.id, 'quantity': 1}])
        self.assertEqual(res.status_code, 403, res.content)


class StoreKeeperDispatchTest(TestCase):
    """A store keeper can open the dispatch board and dispatch an approved
    order — the loading-out job is theirs."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=50)
        self.keeper = User.objects.create_user(username='keeper', password='pw', role='store_keeper')
        self.keeper.groups.add(Group.objects.get(name='Store Keeper'))

    def _approved_sale(self):
        sale = Sale.objects.create(branch=self.branch, customer_name='Walk-in Customer',
                                   invoice_number='DISP1', status='approved', total_amount=20000)
        from apps.sales.models import SaleItem
        SaleItem.objects.create(sale=sale, product=self.cement, quantity=1,
                                price_at_sale=20000, subtotal=20000)
        return sale

    def test_store_keeper_sees_the_dispatch_board(self):
        self.client.force_login(self.keeper)
        res = self.client.get('/sales/dispatch/')
        self.assertEqual(res.status_code, 200)

    def test_store_keeper_can_dispatch_an_approved_order(self):
        sale = self._approved_sale()
        self.client.force_login(self.keeper)
        res = self.client.post(f'/api/sales/{sale.id}/dispatch_order/',
                               {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 123 ABC'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'dispatched')

    def test_a_sales_rep_still_cannot_dispatch(self):
        sale = self._approved_sale()
        rep = User.objects.create_user(username='rep3', password='pw', role='sales_rep')
        rep.groups.add(Group.objects.get(name='Sales Representative'))
        self.client.force_login(rep)
        res = self.client.post(f'/api/sales/{sale.id}/dispatch_order/',
                               {'store_keeper': rep.id, 'lorry_info': 'TZ 123 ABC'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 403, res.content)


class PartialDeliveryTest(TestCase):
    """A sale may be delivered in rounds: send a few items now, the rest later.
    Stock leaves only for what goes out, the order stays open as 'partial', and
    it is fully 'dispatched' only once every line is complete."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='METAL')
        self.rod = Product.objects.create(name='NONDO 16MM', category=cat, cost=40000, price=50000)
        self.wire = Product.objects.create(name='H/S 2X2', category=cat, cost=10000, price=12000)
        self.rod_stock = Stock.objects.create(product=self.rod, branch=self.branch, quantity=100)
        self.wire_stock = Stock.objects.create(product=self.wire, branch=self.branch, quantity=100)
        self.keeper = User.objects.create_user(username='keeper', password='pw', role='store_keeper')
        self.keeper.groups.add(Group.objects.get(name='Store Keeper'))
        self.client.force_login(self.keeper)

    def _sale(self):
        from apps.sales.models import SaleItem
        sale = Sale.objects.create(branch=self.branch, customer_name='KOJAS BUILDERS',
                                   invoice_number='PD1', status='approved', total_amount=620000)
        self.rod_item = SaleItem.objects.create(sale=sale, product=self.rod, quantity=10,
                                                price_at_sale=50000, subtotal=500000)
        self.wire_item = SaleItem.objects.create(sale=sale, product=self.wire, quantity=10,
                                                 price_at_sale=12000, subtotal=120000)
        return sale

    def test_partial_dispatch_marks_order_partial_and_deducts_only_delivered(self):
        sale = self._sale()
        res = self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1',
             'deliveries': [{'item': self.rod_item.id, 'quantity': 4},
                            {'item': self.wire_item.id, 'quantity': 10}]},
            content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'partial')
        self.assertFalse(res.json()['fully_delivered'])
        self.rod_item.refresh_from_db(); self.wire_item.refresh_from_db()
        self.assertEqual(self.rod_item.delivered_quantity, 4)
        self.assertEqual(self.wire_item.delivered_quantity, 10)
        # Only the delivered quantities left the shelf.
        self.rod_stock.refresh_from_db(); self.wire_stock.refresh_from_db()
        self.assertEqual(self.rod_stock.quantity, 96)
        self.assertEqual(self.wire_stock.quantity, 90)

    def test_second_round_completes_the_order(self):
        sale = self._sale()
        self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1',
             'deliveries': [{'item': self.rod_item.id, 'quantity': 4},
                            {'item': self.wire_item.id, 'quantity': 10}]},
            content_type='application/json')
        # Deliver the remaining 6 rods; wire is already complete.
        res = self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1',
             'deliveries': [{'item': self.rod_item.id, 'quantity': 6}]},
            content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.json()['fully_delivered'])
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'dispatched')
        self.rod_stock.refresh_from_db()
        self.assertEqual(self.rod_stock.quantity, 90)

    def test_dispatch_with_no_deliveries_sends_everything(self):
        sale = self._sale()
        res = self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1'},
            content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'dispatched')
        self.rod_stock.refresh_from_db(); self.wire_stock.refresh_from_db()
        self.assertEqual(self.rod_stock.quantity, 90)
        self.assertEqual(self.wire_stock.quantity, 90)

    def test_dispatching_zero_is_refused(self):
        sale = self._sale()
        res = self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1',
             'deliveries': [{'item': self.rod_item.id, 'quantity': 0},
                            {'item': self.wire_item.id, 'quantity': 0}]},
            content_type='application/json')
        self.assertEqual(res.status_code, 400, res.content)
        sale.refresh_from_db()
        self.assertEqual(sale.status, 'approved')

    def test_a_partly_delivered_sale_only_commits_its_remainder(self):
        from apps.sales.stock_guard import available
        sale = self._sale()
        self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1',
             'deliveries': [{'item': self.rod_item.id, 'quantity': 4}]},
            content_type='application/json')
        # 100 on hand - 4 already delivered (gone) = 96 on shelf; 6 rods still
        # committed to this partial sale => 90 available to a new sale.
        free = available(self.branch.id, [self.rod.id])
        self.assertEqual(free[self.rod.id], 90)

    def test_deleting_a_partial_sale_restores_only_what_was_delivered(self):
        sale = self._sale()
        self.client.post(
            f'/api/sales/{sale.id}/dispatch_order/',
            {'store_keeper': self.keeper.id, 'lorry_info': 'TZ 1',
             'deliveries': [{'item': self.rod_item.id, 'quantity': 4}]},
            content_type='application/json')
        admin = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)
        self.client.force_login(admin)
        res = self.client.delete(f'/api/sales/{sale.id}/')
        self.assertIn(res.status_code, (200, 204), res.content)
        self.rod_stock.refresh_from_db()
        # 96 left on shelf after the 4 went out; deleting restores those 4 → 100.
        self.assertEqual(self.rod_stock.quantity, 100)


class SaleListPrintSlipDataTest(TestCase):
    """The Sales History row carries the PI No. and the cash/bank book the
    money went into, so the rep can print a slip of just that."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=50)
        self.user = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)
        self.client.force_login(self.user)

    def _make_sale(self, paid=False, pi=''):
        customer = None if paid else Customer.objects.get_or_create(name='Slip Co')[0].id
        body = {'branch': self.branch.id, 'customer_name': 'Walk-in Customer', 'customer': customer,
                'salesperson_name': 'Till Rep', 'pi_number': pi or next_pi(),
                'items': [{'product': self.cement.id, 'quantity': 1}]}
        if paid:
            body['payment_details'] = {'amount': '20000', 'method': 'cash'}
        res = self.client.post('/api/sales/', body, content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()['id']

    def test_api_carries_pi_number_and_money_accounts_for_a_paid_sale(self):
        sid = self._make_sale(paid=True, pi='PI-77')
        row = self.client.get(f'/api/sales/{sid}/').json()
        self.assertEqual(row['pi_number'], 'PI-77')
        self.assertEqual(len(row['money_accounts']), 1)
        self.assertEqual(row['money_accounts'][0]['method'], 'Cash')
        self.assertEqual(row['money_accounts'][0]['amount'], '20000.00')

    def test_a_credit_sale_has_no_money_accounts(self):
        sid = self._make_sale(paid=False, pi='PI-78')
        row = self.client.get(f'/api/sales/{sid}/').json()
        self.assertEqual(row['pi_number'], 'PI-78')
        self.assertEqual(row['money_accounts'], [])


CRLF, BOM = chr(13) + chr(10), chr(0xFEFF)


def _csv(*lines, bom=False):
    from django.core.files.uploadedfile import SimpleUploadedFile
    text = (BOM if bom else '') + CRLF.join(lines) + CRLF
    return SimpleUploadedFile('customers.csv', text.encode('utf-8'))


class CustomerTemplateAndImportTest(TestCase):
    """Sales > Customers > Import: the template downloads, and an import lands
    each customer in the ERP and in the chart of accounts, never twice."""

    def setUp(self):
        self.user = User.objects.create_superuser(username='boss', password='pw', email='')
        self.client.force_login(self.user)

    def upload(self, file):
        return self.client.post('/api/customers/import/', {'file': file})

    def test_the_template_downloads(self):
        res = self.client.get('/sales/customers/template/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('text/csv', res['Content-Type'])
        self.assertIn('Name,Phone,Email,Address,TIN,VRN,Code,Opening Balance',
                      res.content.decode('utf-8-sig'))

    def test_an_excel_saved_csv_with_a_bom_imports(self):
        res = self.upload(_csv('Name,Phone,Email,Address,TIN,VRN',
                               'AMANI TRADERS,0712000000,,Mwanza,111-222-333,', bom=True))
        self.assertEqual(res.status_code, 201, res.content)
        customer = Customer.objects.get(name='AMANI TRADERS')
        self.assertEqual((customer.phone, customer.tin), ('0712000000', '111-222-333'))

    def test_no_file_is_a_400_not_a_crash(self):
        self.assertEqual(self.client.post('/api/customers/import/', {}).status_code, 400)

    def test_an_import_lands_in_the_chart_of_accounts_without_duplicates(self):
        from apps.finance.models import LedgerAccount
        from apps.finance.vouchers import control_account
        ar = control_account('customer')
        # A customer already keyed into the chart (code 1101, upper case).
        LedgerAccount.objects.create(code='1101', name='FASI KAMALA', kind='customer', parent=ar)
        lines = ('name , phone, Code, Opening Balance',
                 'Fasi Kamala,0755000000,,',              # matched by name, any case
                 'NEW BUYER,0711000000,1190,"150,000"',
                 'OWES NOTHING,,1191,-20000')
        res = self.upload(_csv(*lines))
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual((res.json()['created'], res.json()['updated']), (2, 1))
        self.assertEqual(Customer.objects.filter(name__iexact='fasi kamala').count(), 1)
        self.assertEqual(LedgerAccount.objects.get(code='1101').customer.phone, '0755000000')
        new = LedgerAccount.objects.get(code='1190')
        self.assertEqual((new.customer.name, new.parent, new.kind), ('NEW BUYER', ar, 'customer'))
        self.assertEqual((new.opening_balance, new.opening_side), (Decimal('150000'), 'debit'))
        owes = LedgerAccount.objects.get(code='1191')
        self.assertEqual((owes.opening_balance, owes.opening_side), (Decimal('20000'), 'credit'))

        # Running the same file again changes nothing.
        self.upload(_csv(*lines))
        self.assertEqual(Customer.objects.count(), 3)

    def test_a_code_belonging_to_another_ledger_is_refused(self):
        from apps.finance.models import LedgerAccount
        LedgerAccount.objects.create(code='5001', name='RENT', kind='expense')
        res = self.upload(_csv('Name,Code', 'SOMEBODY,5001'))
        self.assertEqual(res.status_code, 207)
        self.assertIn('not a customer', res.json()['errors'][0])
        self.assertFalse(Customer.objects.filter(name='SOMEBODY').exists())


class WalkInIsCashOnlyTest(TestCase):
    """A walk-in customer is for cash sales only: anything left on credit must
    name a registered customer, whichever client posts the sale."""

    def setUp(self):
        from apps.inventory.models import Stock
        from apps.inventory.stock import add_stock
        self.branch = Branch.objects.create(name='Main Branch')
        category = Category.objects.create(name='Construction')
        self.cement = Product.objects.create(name='Cement', category=category,
                                             price=18000, cost=15000)
        add_stock(self.cement, 100, branch=self.branch)
        self.customer = Customer.objects.create(name='Kibo Traders')
        self.admin = User.objects.create_superuser(username='pos_admin', password='pw', email='')
        self.client.force_login(self.admin)
        from apps.finance.vouchers import open_the_books
        open_the_books()
        from apps.finance.models import LedgerAccount
        self.cash = LedgerAccount.objects.filter(kind='cash', is_active=True).first()

    def sell(self, customer=None, method='cash', amount=36000):
        payment = {'method': method, 'amount': amount}
        if amount:
            payment['account'] = self.cash.pk
        return self.client.post('/api/sales/', {
            'branch': self.branch.pk, 'customer': customer,
            'customer_name': 'Walk-in Customer', 'salesperson_name': 'Asha', 'pi_number': next_pi(),
            'items': [{'product': self.cement.pk, 'quantity': 2, 'price_at_sale': 18000}],
            'payment_details': payment,
        }, content_type='application/json')

    def test_a_walk_in_may_pay_cash(self):
        self.assertEqual(self.sell().status_code, 201)

    def test_a_walk_in_cannot_buy_on_credit(self):
        res = self.sell(method='credit', amount=0)
        self.assertEqual(res.status_code, 400)
        self.assertIn('cash sales only', str(res.json()))

    def test_a_walk_in_cannot_leave_part_unpaid(self):
        self.assertEqual(self.sell(amount=10000).status_code, 400)
        self.assertFalse(Sale.objects.exists())

    def test_a_registered_customer_may_buy_on_credit(self):
        self.assertEqual(self.sell(customer=self.customer.pk, method='credit', amount=0).status_code, 201)
        self.assertEqual(self.sell(customer=self.customer.pk, amount=10000).status_code, 201)


class SalesByItemReportTest(TestCase):
    """Reports -> Sales by Item: one row per item sold in the period, in the
    office's layout (DATE, ORDER NO, PI NO, CUSTOMER NAME, ITEM, QTY)."""

    def setUp(self):
        import datetime as dt
        from django.utils import timezone
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        self.nails = Product.objects.create(name='NAILS 4"', category=cat, cost=100, price=200)
        self.admin = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)
        self.client.force_login(self.admin)
        acme = Customer.objects.create(name='Acme Builders')
        tz = timezone.get_current_timezone()

        def sale(day, inv, items, status='pending', **kw):
            s = Sale.objects.create(branch=self.branch, invoice_number=inv, status=status,
                                    created_at=timezone.make_aware(dt.datetime(2026, 12, day, 10), tz), **kw)
            for product, qty in items:
                s.items.create(product=product, quantity=qty, price_at_sale=product.price,
                               subtotal=product.price * qty)
            return s
        sale(2, 'INV-A', [(self.cement, 10), (self.nails, 3)], customer=acme,
             order_number='106409', pi_number='PI-1')
        sale(4, 'INV-B', [(self.cement, 5)], customer_name='Walk-in Customer', pi_number='PI-2')
        sale(3, 'INV-X', [(self.cement, 99)], status='cancelled', customer=acme)
        sale(20, 'INV-LATE', [(self.cement, 7)], customer=acme)

    URL = '/sales/reports/sales-by-item/?date_from=2026-12-01&date_to=2026-12-05'

    def test_rows_in_the_period_minus_cancelled(self):
        res = self.client.get(self.URL)
        self.assertEqual(res.status_code, 200)
        rows = res.context['rows']
        self.assertEqual([(r['order_no'], r['pi_no'], r['customer'], r['item'], r['qty']) for r in rows], [
            ('106409', 'PI-1', 'Acme Builders', 'CEMENT', 10),
            ('106409', 'PI-1', 'Acme Builders', 'NAILS 4"', 3),
            ('', 'PI-2', 'Walk-in Customer', 'CEMENT', 5),
        ])
        self.assertEqual(res.context['total_qty'], 18)
        self.assertContains(res, '01/12/2026')
        self.assertContains(res, '05/12/2026')

    def test_excel_has_the_period_line_and_the_columns(self):
        import io
        from openpyxl import load_workbook
        res = self.client.get(self.URL.replace('sales-by-item/', 'sales-by-item/export/'))
        self.assertEqual(res.status_code, 200)
        ws = load_workbook(io.BytesIO(res.content)).active
        self.assertEqual([ws['A1'].value, ws['B1'].value, ws['C1'].value], ['PERIOD', '01/12/2026', '05/12/2026'])
        self.assertEqual([c.value for c in ws[3]],
                         ['DATE', 'BRANCH', 'ORDER NO', 'PI NO', 'CUSTOMER NAME', 'ITEM', 'QTY'])
        self.assertEqual([c.value for c in ws[4]][1:], ['Main Branch', '106409', 'PI-1', 'Acme Builders', 'CEMENT', 10])
        self.assertEqual(ws['G7'].value, 18)

    def test_a_hundred_lines_a_page_and_the_total_covers_them_all(self):
        from apps.sales.sales_items_report import SalesItemsReportView
        sale = Sale.objects.get(invoice_number='INV-B')
        for _ in range(SalesItemsReportView.paginate_by):
            sale.items.create(product=self.nails, quantity=1, price_at_sale=200, subtotal=200)
        res = self.client.get(self.URL)
        self.assertEqual(len(res.context['rows']), 100)
        self.assertEqual(res.context['line_count'], 103)
        self.assertEqual(res.context['total_qty'], 118)
        self.assertContains(res, 'Main Branch')
        self.assertEqual(len(self.client.get(self.URL + '&page=2').context['rows']), 3)

    def test_search_narrows_by_pi(self):
        rows = self.client.get(self.URL + '&q=PI-2').context['rows']
        self.assertEqual(len(rows), 1)

    def test_people_outside_reports_are_refused(self):
        rep = User.objects.create_user(username='rep', password='pw', role='sales_rep')
        self.client.force_login(rep)
        self.assertEqual(self.client.get(self.URL).status_code, 403)


class DeliveryByItemReportTest(TestCase):
    """Reports -> Delivery by Item: each dispatch round on the day it went out,
    with what went out that round."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        from apps.sales.models import SaleItem
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='METAL')
        self.rod = Product.objects.create(name='NONDO 16MM', category=cat, cost=40000, price=50000)
        self.stock = Stock.objects.create(product=self.rod, branch=self.branch, quantity=100)
        self.admin = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.sale = Sale.objects.create(branch=self.branch, customer_name='KOJAS BUILDERS', invoice_number='DD1',
                                        status='approved', total_amount=500000, order_number='106409',
                                        pi_number='PI-9')
        self.item = SaleItem.objects.create(sale=self.sale, product=self.rod, quantity=10,
                                            price_at_sale=50000, subtotal=500000)

    def _dispatch(self, qty, day):
        res = self.client.post(f'/api/sales/{self.sale.id}/dispatch_order/',
                               {'store_keeper': self.admin.id, 'lorry_info': 'TZ 1', 'dispatched_at': day,
                                'deliveries': [{'item': self.item.id, 'quantity': qty}]},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)

    def test_each_round_shows_on_its_own_day(self):
        self._dispatch(4, '2026-12-02')
        self._dispatch(6, '2026-12-04')
        url = '/sales/reports/delivery-by-item/?date_from=2026-12-01&date_to=2026-12-05'
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        rows = [(r['date'].day, r['branch'], r['order_no'], r['pi_no'], r['customer'], r['item'], r['qty'])
                for r in res.context['rows']]
        self.assertEqual(rows, [
            (2, 'Main Branch', '106409', 'PI-9', 'KOJAS BUILDERS', 'NONDO 16MM', 4),
            (4, 'Main Branch', '106409', 'PI-9', 'KOJAS BUILDERS', 'NONDO 16MM', 6),
        ])
        self.assertContains(res, 'Delivery by Item')
        only_the_2nd = self.client.get(url.replace('2026-12-05', '2026-12-03')).context['rows']
        self.assertEqual([r['qty'] for r in only_the_2nd], [4])

    def test_excel_export(self):
        import io
        from openpyxl import load_workbook
        self._dispatch(10, '2026-12-03')
        res = self.client.get('/sales/reports/delivery-by-item/export/?date_from=2026-12-01&date_to=2026-12-05')
        ws = load_workbook(io.BytesIO(res.content)).active
        self.assertEqual(ws.title, 'Delivery by Item')
        self.assertEqual([c.value for c in ws[4]][1:], ['Main Branch', '106409', 'PI-9', 'KOJAS BUILDERS',
                                                         'NONDO 16MM', 10])

    def test_a_refused_backdate_moves_no_stock(self):
        keeper = User.objects.create_user(username='keeper', password='pw', role='store_keeper')
        keeper.groups.add(Group.objects.get(name='Store Keeper'))
        self.client.force_login(keeper)
        res = self.client.post(f'/api/sales/{self.sale.id}/dispatch_order/',
                               {'store_keeper': keeper.id, 'lorry_info': 'TZ 1', 'dispatched_at': '2026-11-01'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 403)
        self.stock.refresh_from_db(); self.item.refresh_from_db()
        self.assertEqual(self.stock.quantity, 100)
        self.assertEqual(self.item.delivered_quantity, 0)


class PiNumberRequiredTest(TestCase):
    """PI No. is required on every sale keyed in the browser (new sale and the
    admin's Edit); the Android app, on a token, has no PI box yet."""

    def setUp(self):
        from apps.inventory.models import Stock
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=50)
        self.admin = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)

    def body(self, **extra):
        return {'branch': self.branch.id, 'salesperson_name': 'Till Rep',
                'items': [{'product': self.cement.id, 'quantity': 1}],
                'payment_details': {'amount': '20000', 'method': 'cash'}, **extra}

    def test_the_web_refuses_a_sale_without_one(self):
        self.client.force_login(self.admin)
        for pi in (None, '', '   '):
            body = self.body() if pi is None else self.body(pi_number=pi)
            res = self.client.post('/api/sales/', body, content_type='application/json')
            self.assertEqual(res.status_code, 400, res.content)
            self.assertIn('pi_number', res.json())
        res = self.client.post('/api/sales/', self.body(pi_number=' PI-1 '), content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Sale.objects.get().pi_number, 'PI-1')

    def test_the_android_app_is_let_through(self):
        from rest_framework.authtoken.models import Token
        token = Token.objects.create(user=self.admin)
        res = self.client.post('/api/sales/', self.body(), content_type='application/json',
                               HTTP_AUTHORIZATION=f'Token {token.key}')
        self.assertEqual(res.status_code, 201, res.content)

    def test_edit_cannot_blank_it(self):
        self.client.force_login(self.admin)
        sale = Sale.objects.create(branch=self.branch, invoice_number='E1', pi_number='PI-5', total_amount=1)
        res = self.client.post(f'/api/sales/{sale.id}/edit_details/', {'pi_number': ' '},
                               content_type='application/json')
        self.assertEqual(res.status_code, 400)
        sale.refresh_from_db()
        self.assertEqual(sale.pi_number, 'PI-5')


class DeliveryNoteDateTest(TestCase):
    """The delivery note carries the day the goods went out, not the day it is printed."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.inventory.models import Stock
        from apps.sales.models import SaleItem
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='METAL')
        rod = Product.objects.create(name='NONDO 16MM', category=cat, cost=40000, price=50000)
        Stock.objects.create(product=rod, branch=self.branch, quantity=100)
        self.admin = User.objects.create_user(username='boss', password='pw', role='admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.sale = Sale.objects.create(branch=self.branch, customer_name='DF MISTRY', invoice_number='DN1',
                                        status='approved', total_amount=500000, pi_number='401974')
        self.item = SaleItem.objects.create(sale=self.sale, product=rod, quantity=10,
                                            price_at_sale=50000, subtotal=500000)

    def note_date(self):
        from unittest import mock
        with mock.patch('apps.sales.utils.render_to_pdf') as render:
            render.return_value = __import__('django.http', fromlist=['HttpResponse']).HttpResponse(b'pdf')
            self.client.get(f'/api/sales/{self.sale.id}/delivery_note/')
        return render.call_args[0][1]['doc']['date'].date()

    def dispatch(self, qty, day):
        res = self.client.post(f'/api/sales/{self.sale.id}/dispatch_order/',
                               {'store_keeper': self.admin.id, 'lorry_info': 'T 548 DXP', 'dispatched_at': day,
                                'deliveries': [{'item': self.item.id, 'quantity': qty}]},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)

    def test_printed_later_still_shows_the_dispatch_day(self):
        import datetime as dt
        self.dispatch(10, '2026-12-07')
        self.assertEqual(self.note_date(), dt.date(2026, 12, 7))

    def test_a_part_order_shows_its_latest_round(self):
        import datetime as dt
        self.dispatch(4, '2026-12-02')
        self.dispatch(6, '2026-12-05')
        self.assertEqual(self.note_date(), dt.date(2026, 12, 5))

    def test_an_old_dispatch_without_rounds_uses_the_sale_dispatch_date(self):
        import datetime as dt
        from django.utils import timezone
        Sale.objects.filter(pk=self.sale.pk).update(
            status='dispatched',
            dispatched_at=timezone.make_aware(dt.datetime(2026, 11, 30, 9), timezone.get_current_timezone()))
        self.assertEqual(self.note_date(), dt.date(2026, 11, 30))


class SalesListFiltersTest(TestCase):
    """The order screens ask for one tab's sales, not every sale ever made."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        self.branch = Branch.objects.create(name='Main Branch')
        self.admin = User.objects.create_superuser(username='flt_admin', password='pw', email='f@example.com')
        self.client.force_login(self.admin)
        mk = lambda inv, status, **kw: Sale.objects.create(
            invoice_number=inv, branch=self.branch, total_amount=Decimal('1000'), status=status, **kw)
        mk('P-1', 'pending')
        mk('A-1', 'approved')
        mk('PA-1', 'partial')
        old = mk('D-OLD', 'dispatched', dispatched_at=timezone.now() - timedelta(days=60))
        Sale.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=60))
        mk('D-NEW', 'dispatched', dispatched_at=timezone.now())

    def invoices(self, query):
        return sorted(s['invoice_number'] for s in self.client.get('/api/sales/?' + query).json())

    def test_status_narrows_the_list(self):
        self.assertEqual(self.invoices('status=pending'), ['P-1'])
        self.assertEqual(self.invoices('status=approved,partial'), ['A-1', 'PA-1'])
        self.assertEqual(len(self.invoices('')), 5)

    def test_since_keeps_recent_dispatches_only(self):
        from django.utils import timezone
        today = timezone.localdate().isoformat()
        self.assertEqual(self.invoices('status=dispatched&since=' + today), ['D-NEW'])
        self.assertEqual(self.invoices('status=dispatched&since=bad'), ['D-NEW', 'D-OLD'])

    def test_credit_filter_still_works(self):
        self.assertIn('P-1', self.invoices('status=credit'))


class SalesReturnTest(TestCase):
    """A sales return reverses a dispatched sale — stock goes back, a Journal
    voucher is posted — and refuses anything stupid (over-return, cancelled
    sale, walk-in with a credit note)."""

    @classmethod
    def setUpTestData(cls):
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from apps.finance.vouchers import sync_chart_of_accounts
        from apps.finance.models import LedgerAccount
        from apps.inventory.models import Godown, Stock

        self.accountant = User.objects.create_user(
            username='sr_accountant', password='pw', role='accountant')
        self.accountant.groups.add(Group.objects.get(name='Accountant'))

        self.branch = Branch.objects.create(name='SR Main')
        self.godown = Godown.default_for(self.branch)
        self.category = Category.objects.create(name='SR Cement', commission_percentage=0)
        self.product = Product.objects.create(
            name='SR Cement 42.5', category=self.category,
            price=Decimal('30000'), cost=Decimal('25000'), unit='Bags',
        )
        Stock.objects.get_or_create(product=self.product, godown=self.godown,
                                    defaults={'branch': self.branch, 'quantity': 0})
        self.customer = Customer.objects.create(name='Alpha Hardware')

        sync_chart_of_accounts()
        self.cash = LedgerAccount.objects.get(name='Main Cash Book')

        self.sale = Sale.objects.create(
            invoice_number='SR-INV-1', branch=self.branch, godown=self.godown,
            customer=self.customer, customer_name=self.customer.name,
            total_amount=Decimal('90000'), status='dispatched',
            pi_number=next_pi(), user=self.accountant,
        )
        from apps.sales.models import SaleItem
        self.item = SaleItem.objects.create(
            sale=self.sale, product=self.product, quantity=3,
            delivered_quantity=3, price_at_sale=Decimal('30000'),
            subtotal=Decimal('90000'),
        )

    def _file(self, lines, method='cash', **extra):
        self.client.force_login(self.accountant)
        payload = {'sale': self.sale.id, 'lines': lines, 'refund_method': method,
                   'refund_account': self.cash.id if method != 'credit' else None,
                   'reason': 'test', **extra}
        return self.client.post('/api/sales-returns/', payload, content_type='application/json')

    def test_a_full_cash_refund_puts_stock_back_and_nets_out_revenue(self):
        from apps.inventory.models import Stock
        from apps.finance.models import GeneralLedgerEntry
        from apps.sales.models import SalesReturn
        res = self._file([{'sale_item': self.item.id, 'quantity': 3}], method='cash')
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertEqual(body['status'], 'posted')
        self.assertEqual(Decimal(body['total_amount']), Decimal('90000.00'))
        # Stock back in the godown.
        stock = Stock.objects.get(product=self.product, godown=self.godown)
        self.assertEqual(stock.quantity, 3)
        # Journal voucher posted — one debit on Sales Revenue, one credit on cash.
        sr = SalesReturn.objects.get(pk=body['id'])
        self.assertIsNotNone(sr.voucher)
        gls = GeneralLedgerEntry.objects.filter(voucher=sr.voucher)
        self.assertEqual(gls.count(), 2)

    def test_a_credit_note_sits_on_the_customer_ledger(self):
        res = self._file([{'sale_item': self.item.id, 'quantity': 2}], method='credit',
                         refund_account=None)
        self.assertEqual(res.status_code, 201, res.content)
        from apps.sales.models import SalesReturn
        sr = SalesReturn.objects.get(pk=res.json()['id'])
        self.assertEqual(sr.refund_method, 'credit')
        self.assertIsNone(sr.refund_account)
        # Customer's ledger carries a credit — Dr Revenue 60000, Cr Customer 60000.
        from apps.finance.models import GeneralLedgerEntry
        customer_lines = GeneralLedgerEntry.objects.filter(
            voucher=sr.voucher, account=self.customer.ledger)
        self.assertEqual(customer_lines.count(), 1)
        self.assertEqual(customer_lines.first().credit, Decimal('60000'))

    def test_refuses_returning_more_than_was_dispatched(self):
        res = self._file([{'sale_item': self.item.id, 'quantity': 4}])
        self.assertEqual(res.status_code, 400)
        self.assertIn('only 3', res.json()['detail'])

    def test_refuses_a_cancelled_sale(self):
        self.sale.status = 'cancelled'
        self.sale.save(update_fields=['status'])
        res = self._file([{'sale_item': self.item.id, 'quantity': 1}])
        self.assertEqual(res.status_code, 400)
        self.assertIn('cancelled', res.json()['detail'])

    def test_second_return_sees_only_what_is_still_returnable(self):
        self._file([{'sale_item': self.item.id, 'quantity': 2}])
        # Only one unit of the original three is left to return.
        res = self._file([{'sale_item': self.item.id, 'quantity': 2}])
        self.assertEqual(res.status_code, 400)
        self.assertIn('only 1', res.json()['detail'])
