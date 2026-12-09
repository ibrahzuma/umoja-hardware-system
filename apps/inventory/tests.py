"""Delivery cross-check flow: store check -> Afisa Ugavi -> Admin -> stock.

The rule these tests pin down: a short delivery puts *nothing* into stock until
an Admin confirms it, and confirming takes in only what actually arrived while
the balance stays owing on the same order.
"""

from django.utils import timezone
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.inventory.models import (
    Branch, Category, DeliveryCheck, DeliveryCheckItem, Product, PurchaseOrder,
    PurchaseOrderItem, Stock, Supplier,
)
from apps.users.models import User


class DeliveryFlowTestCase(TestCase):
    """Shared fixture: one PO for 100 cement + 50 iron sheets."""

    def setUp(self):
        self.branch = Branch.objects.create(name='Main Branch')
        self.category = Category.objects.create(name='Construction')
        self.supplier = Supplier.objects.create(name='Kibo Suppliers')
        self.cement = Product.objects.create(
            name='Cement 50kg', category=self.category, price=18000, cost=15000)
        self.iron = Product.objects.create(
            name='Iron Sheets', category=self.category, price=32000, cost=28000)

        self.afisa = User.objects.create_user(username='afisa', password='pw', role='afisa_ugavi')
        self.store_manager = User.objects.create_user(username='sm', password='pw', role='store_manager')
        self.admin = User.objects.create_user(username='boss', password='pw', role='admin')

        self.po = PurchaseOrder.objects.create(
            supplier=self.supplier, branch=self.branch, status='sent', created_by=self.afisa)
        self.cement_item = PurchaseOrderItem.objects.create(
            purchase_order=self.po, product=self.cement, quantity=100, unit_cost=15000)
        self.iron_item = PurchaseOrderItem.objects.create(
            purchase_order=self.po, product=self.iron, quantity=50, unit_cost=28000)

    # --- helpers ---------------------------------------------------------

    def stock_of(self, product):
        stock = Stock.objects.filter(product=product, branch=self.branch).first()
        return stock.quantity if stock else 0

    def confirm(self, user=None):
        self.client.force_login(user or self.afisa)
        return self.client.post(f'/api/purchase-orders/{self.po.id}/confirm/')

    def cross_check(self, cement, iron, user=None, note=''):
        self.client.force_login(user or self.store_manager)
        return self.client.post(
            f'/api/purchase-orders/{self.po.id}/cross_check/',
            {'store_note': note, 'items': [
                {'item': self.cement_item.id, 'delivered_quantity': cement},
                {'item': self.iron_item.id, 'delivered_quantity': iron, 'note': 'not loaded'},
            ]},
            content_type='application/json',
        )

    def comment(self, text='Supplier ran out of sheets.', user=None):
        self.client.force_login(user or self.afisa)
        return self.client.post(f'/api/purchase-orders/{self.po.id}/comment/',
                                {'comment': text}, content_type='application/json')

    def decide(self, decision, note='', user=None):
        self.client.force_login(user or self.admin)
        return self.client.post(f'/api/purchase-orders/{self.po.id}/admin-decision/',
                                {'decision': decision, 'note': note}, content_type='application/json')


class FullDeliveryTest(DeliveryFlowTestCase):
    def test_complete_delivery_needs_no_admin_and_goes_to_stock(self):
        self.confirm()
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'awaiting_check')

        response = self.cross_check(100, 50)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['has_discrepancy'])

        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'received')
        self.assertEqual(self.stock_of(self.cement), 100)
        self.assertEqual(self.stock_of(self.iron), 50)
        self.cement_item.refresh_from_db()
        self.assertEqual(self.cement_item.outstanding, 0)


class ShortDeliveryTest(DeliveryFlowTestCase):
    def test_shortfall_adds_nothing_to_stock_until_admin_confirms(self):
        self.confirm()
        response = self.cross_check(100, 30)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['has_discrepancy'])

        # Flagged and parked with Afisa Ugavi — stock untouched, including the
        # line that arrived in full.
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'discrepancy')
        self.assertEqual(self.stock_of(self.cement), 0)
        self.assertEqual(self.stock_of(self.iron), 0)

        self.assertEqual(self.comment().status_code, 200)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'awaiting_admin')
        self.assertEqual(self.stock_of(self.cement), 0)

        self.assertEqual(self.decide('confirm').status_code, 200)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'partial')
        # Only what arrived went in.
        self.assertEqual(self.stock_of(self.cement), 100)
        self.assertEqual(self.stock_of(self.iron), 30)
        self.iron_item.refresh_from_db()
        self.assertEqual(self.iron_item.received_quantity, 30)
        self.assertEqual(self.iron_item.outstanding, 20)

    def test_admin_rejection_returns_to_afisa_with_no_stock_movement(self):
        self.confirm()
        self.cross_check(100, 30)
        self.comment()

        response = self.decide('reject', note='Call the supplier first.')
        self.assertEqual(response.status_code, 200)

        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'discrepancy')
        self.assertEqual(self.stock_of(self.cement), 0)
        self.assertEqual(self.po.latest_check.decision, 'rejected')

        # Afisa Ugavi can comment again and it goes back to the Admin.
        self.assertEqual(self.comment('Supplier confirmed the balance ships Friday.').status_code, 200)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'awaiting_admin')

    def test_rejection_requires_a_reason(self):
        self.confirm()
        self.cross_check(100, 30)
        self.comment()
        self.assertEqual(self.decide('reject').status_code, 400)


class BalanceDeliveryTest(DeliveryFlowTestCase):
    def test_balance_round_checks_only_what_is_still_owed(self):
        # Round 1: 20 iron sheets short, confirmed by the Admin.
        self.confirm()
        self.cross_check(100, 30)
        self.comment()
        self.decide('confirm')

        # Round 2: the balance arrives and Afisa Ugavi confirms again.
        self.assertEqual(self.confirm().status_code, 200)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'awaiting_check')

        # Only the outstanding item needs checking now.
        self.assertEqual([it.id for it in self.po.outstanding_items()], [self.iron_item.id])

        self.client.force_login(self.store_manager)
        response = self.client.post(
            f'/api/purchase-orders/{self.po.id}/cross_check/',
            {'items': [{'item': self.iron_item.id, 'delivered_quantity': 20}]},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['has_discrepancy'])

        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'received')
        self.assertEqual(self.stock_of(self.iron), 50)      # 30 + 20, never double-counted
        self.assertEqual(self.stock_of(self.cement), 100)   # untouched by round 2
        self.assertEqual(self.po.checks.count(), 2)

        round_two = self.po.checks.get(round_number=2)
        line = round_two.lines.get()
        self.assertEqual(line.expected_quantity, 20)        # the balance, not the original 50

    def test_a_short_balance_loops_through_the_admin_again(self):
        self.confirm()
        self.cross_check(100, 30)
        self.comment()
        self.decide('confirm')

        self.confirm()
        self.client.force_login(self.store_manager)
        self.client.post(
            f'/api/purchase-orders/{self.po.id}/cross_check/',
            {'items': [{'item': self.iron_item.id, 'delivered_quantity': 5}]},
            content_type='application/json',
        )
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'discrepancy')

        self.comment('Still short.')
        self.decide('confirm')
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'partial')
        self.assertEqual(self.stock_of(self.iron), 35)
        self.iron_item.refresh_from_db()
        self.assertEqual(self.iron_item.outstanding, 15)


class CrossCheckValidationTest(DeliveryFlowTestCase):
    def test_every_outstanding_item_must_be_counted(self):
        self.confirm()
        self.client.force_login(self.store_manager)
        response = self.client.post(
            f'/api/purchase-orders/{self.po.id}/cross_check/',
            {'items': [{'item': self.cement_item.id, 'delivered_quantity': 100}]},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('every item', response.json()['detail'].lower())
        self.assertEqual(DeliveryCheck.objects.count(), 0)

    def test_over_delivery_is_clamped_to_what_was_owed(self):
        self.confirm()
        self.cross_check(150, 50)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'received')
        self.assertEqual(self.stock_of(self.cement), 100)
        self.cement_item.refresh_from_db()
        self.assertEqual(self.cement_item.received_quantity, 100)

    def test_cross_check_rejected_unless_awaiting_check(self):
        response = self.cross_check(100, 50)   # never confirmed by Afisa Ugavi
        self.assertEqual(response.status_code, 400)

    def test_comment_rejected_unless_flagged(self):
        self.confirm()
        self.assertEqual(self.comment().status_code, 400)

    def test_admin_decision_rejected_unless_awaiting_admin(self):
        self.confirm()
        self.cross_check(100, 30)
        self.assertEqual(self.decide('confirm').status_code, 400)   # no comment yet


class DeliveryPermissionTest(DeliveryFlowTestCase):
    def test_store_manager_cannot_take_the_admin_decision(self):
        self.confirm()
        self.cross_check(100, 30)
        self.comment()
        self.assertEqual(self.decide('confirm', user=self.store_manager).status_code, 403)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'awaiting_admin')
        self.assertEqual(self.stock_of(self.cement), 0)

    def test_afisa_ugavi_cannot_cross_check(self):
        self.confirm()
        self.assertEqual(self.cross_check(100, 30, user=self.afisa).status_code, 403)

    def test_store_manager_cannot_comment_for_afisa_ugavi(self):
        self.confirm()
        self.cross_check(100, 30)
        self.assertEqual(self.comment(user=self.store_manager).status_code, 403)

    def test_approvals_screen_is_admin_only(self):
        url = reverse('inventory:po_delivery_approvals')
        self.client.force_login(self.store_manager)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_check_screens_are_store_manager_only(self):
        self.client.force_login(self.afisa)
        self.assertEqual(self.client.get(reverse('inventory:po_cross_check')).status_code, 403)
        self.assertEqual(
            self.client.get(reverse('inventory:po_cross_check_detail', args=[self.po.id])).status_code, 403)
        self.client.force_login(self.store_manager)
        self.assertEqual(
            self.client.get(reverse('inventory:po_cross_check_detail', args=[self.po.id])).status_code, 200)


class StockMovementReportTest(TestCase):
    """Stock in vs out: one item, its documents, and the balance they leave.

    The ledger is derived, so these tests build the paperwork (a delivery round,
    a dispatched invoice) and the stock it left behind, then check the report
    tells the same story back.
    """

    def setUp(self):
        from apps.sales.models import Sale, SaleItem

        self.branch = Branch.objects.create(name='Main Branch')
        self.category = Category.objects.create(name='Construction')
        self.supplier = Supplier.objects.create(name='Kibo Suppliers')
        self.cement = Product.objects.create(
            name='Cement 50kg', category=self.category, price=18000, cost=15000)

        self.admin = User.objects.create_user(username='boss', password='pw', role='admin')
        self.rep = User.objects.create_user(username='rep', password='pw', role='sales_rep')

        # 100 bags ordered and delivered in full.
        self.po = PurchaseOrder.objects.create(
            supplier=self.supplier, branch=self.branch, status='received', created_by=self.admin)
        item = PurchaseOrderItem.objects.create(
            purchase_order=self.po, product=self.cement, quantity=100,
            unit_cost=15000, received_quantity=100)
        check = DeliveryCheck.objects.create(
            purchase_order=self.po, round_number=1, decision='complete')
        DeliveryCheckItem.objects.create(
            delivery_check=check, item=item, expected_quantity=100, delivered_quantity=100)

        # 30 of them sold and dispatched.
        self.sale = Sale.objects.create(
            invoice_number='INV-0001', branch=self.branch, status='dispatched',
            customer_name='Juma Builders', total_amount=540000, user=self.rep)
        # A dispatched sale has delivered its full quantity (stock already left).
        SaleItem.objects.create(
            sale=self.sale, product=self.cement, quantity=30, delivered_quantity=30,
            price_at_sale=18000, subtotal=540000)

        Stock.objects.create(product=self.cement, branch=self.branch, quantity=70)

    def _report(self, user=None, **params):
        self.client.force_login(user or self.admin)
        return self.client.get(reverse('inventory:stock_movement_report'), params)

    def test_ledger_shows_each_movement_with_its_reference_and_balance(self):
        response = self._report()
        self.assertEqual(response.status_code, 200)

        items = response.context['items']
        self.assertEqual(len(items), 1)
        ledger = items[0]
        self.assertEqual(ledger['product'], self.cement)

        rows = ledger['rows']
        self.assertEqual(len(rows), 2)

        delivery, sale = rows
        self.assertEqual(delivery.reference, f'PO-{self.po.id:05d}')
        self.assertEqual(delivery.qty_in, 100)
        self.assertEqual(delivery.qty_out, 0)
        self.assertEqual(delivery.balance, 100)

        self.assertEqual(sale.reference, 'INV-0001')
        self.assertEqual(sale.qty_in, 0)
        self.assertEqual(sale.qty_out, 30)
        self.assertEqual(sale.balance, 70)

        self.assertEqual(ledger['total_in'], 100)
        self.assertEqual(ledger['total_out'], 30)
        self.assertEqual(ledger['closing'], 70)
        # Everything on hand is accounted for by the documents.
        self.assertEqual(ledger['opening'], 0)

    def test_stock_the_documents_do_not_explain_shows_as_opening_balance(self):
        """20 bags that predate the records are brought forward, not lost."""
        stock = Stock.objects.get(product=self.cement, branch=self.branch)
        stock.quantity = 90
        stock.save()

        ledger = self._report().context['items'][0]
        self.assertEqual(ledger['opening'], 20)
        self.assertEqual(ledger['rows'][0].balance, 120)
        self.assertEqual(ledger['closing'], 90)

    def test_goods_in_only_hides_the_sale_but_keeps_the_balance(self):
        ledger = self._report(direction='in').context['items'][0]
        references = [row.reference for row in ledger['rows']]
        self.assertEqual(references, [f'PO-{self.po.id:05d}'])
        self.assertEqual(ledger['total_out'], 0)

    def test_goods_out_only_hides_the_delivery(self):
        ledger = self._report(direction='out').context['items'][0]
        references = [row.reference for row in ledger['rows']]
        self.assertEqual(references, ['INV-0001'])
        self.assertEqual(ledger['total_in'], 0)
        # The balance still knows what came in before it.
        self.assertEqual(ledger['rows'][0].balance, 70)

    def test_a_period_with_no_movement_lists_no_items(self):
        response = self._report(date_from='2000-01-01', date_to='2000-01-31')
        self.assertEqual(response.context['items'], [])

    def test_undelivered_order_is_not_in_the_ledger(self):
        """Nothing reaches stock — or the report — before it is signed off."""
        DeliveryCheck.objects.filter(purchase_order=self.po).update(decision='pending_admin')

        ledger = self._report().context['items'][0]
        self.assertEqual([row.reference for row in ledger['rows']], ['INV-0001'])

    def test_only_roles_that_answer_for_stock_can_open_the_report(self):
        self.client.force_login(self.rep)
        response = self.client.get(reverse('inventory:stock_movement_report'))
        self.assertEqual(response.status_code, 403)

        for role in ('accountant', 'stock_controller', 'store_manager', 'store_keeper',
                     'afisa_ugavi', 'manager'):
            user = User.objects.create_user(username=f'u_{role}', password='pw', role=role)
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(reverse('inventory:stock_movement_report')).status_code, 200,
                f'{role} should be able to open the stock report')

    def test_export_returns_a_workbook(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('inventory:stock_movement_export'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('spreadsheetml', response['Content-Type'])
        self.assertIn('stock_in_vs_out', response['Content-Disposition'])


class ProductImportTypeTest(TestCase):
    """The import's Type column, filled the way people really fill it: blank,
    a short name, or a long description. None of it may fail a row or leave a
    product the edit form cannot save."""

    CSV = (
        '﻿Name,SKU,Category,Type,Cost,Price,Weight (kg),Description,Opening Stock,Low Stock Alert\r\n'
        'A/GREY H/GLOSS,,PAINTS,,,,,,42,\r\n'
        'ANDIKA POWDER,,POWDER ,ANDIKA ,28750,32000,25,BAGS ,751,\r\n'
        '"ANGLE LINE 1.25"" X4MM",,ANGLE LINE ,"A/LINE 1.25""X4MM ",34500,40000,,PCS ,131,\r\n'
        'DELIVERY,,TRANSPORT,Service,0,5000,,,,\r\n'
    )

    def setUp(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        self.client.force_login(self.admin)
        self.upload = lambda: self.client.post('/api/products/import/', {
            'file': SimpleUploadedFile('products.csv', self.CSV.encode('utf-8'), 'text/csv')})

    def test_every_row_imports_with_a_valid_type(self):
        res = self.upload()
        self.assertEqual(res.status_code, 201, res.json())
        self.assertEqual(res.json()['errors'], [])
        types = dict(Product.objects.values_list('name', 'product_type'))
        self.assertEqual(types, {
            'A/GREY H/GLOSS': 'product', 'ANDIKA POWDER': 'product',
            'ANGLE LINE 1.25" X4MM': 'product', 'DELIVERY': 'service'})
        self.assertEqual(Stock.objects.get(product__name='ANDIKA POWDER').quantity, 751)
        self.assertFalse(Stock.objects.filter(product__name='DELIVERY').exists())

    def test_an_imported_product_can_be_edited(self):
        self.upload()
        p = Product.objects.get(name='ANDIKA POWDER')
        res = self.client.put(f'/api/products/{p.id}/', {
            'name': p.name, 'sku': p.sku, 'category': p.category_id, 'product_type': p.product_type,
            'cost': '28750', 'price': '33000', 'weight': '25', 'description': 'BAGS',
        }, content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)

    def test_re_uploading_repairs_a_product_saved_with_a_bad_type(self):
        cat = Category.objects.create(name='POWDER')
        Product.objects.create(name='ANDIKA POWDER', category=cat, product_type='andika',
                               cost=0, price=0)
        self.upload()
        p = Product.objects.get(name='ANDIKA POWDER')
        self.assertEqual(p.product_type, 'product')
        self.assertEqual(Stock.objects.get(product=p).quantity, 751)


class ProductImportUnitTest(TestCase):
    """The Unit (measuring unit) column: Nos, Kgs, Pcs, Boxes, Tons, Bags, Rolls, Bundles, Tins."""

    HEADER = 'Name,SKU,Category,Type,Unit,Cost,Price,Weight (kg),Description,Opening Stock,Low Stock Alert\r\n'

    def setUp(self):
        self.admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        self.client.force_login(self.admin)

    def upload(self, body):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post('/api/products/import/', {
            'file': SimpleUploadedFile('p.csv', (self.HEADER + body).encode('utf-8'), 'text/csv')})

    def unit(self, name):
        return Product.objects.get(name=name).unit

    def test_each_unit_and_its_common_spellings(self):
        res = self.upload(
            'CEMENT,,POWDER,,Bags,1,2,,,1,\r\n'
            'NAILS,,NAILS,,kg,1,2,,,1,\r\n'
            'PIPE,,PIPES,,PCS,1,2,,,1,\r\n'
            'BOLT,,BOLTS,,No,1,2,,,1,\r\n'
            'TILES,,TILES,,box,1,2,,,1,\r\n'
            'STEEL,,STEEL,,Tonnes,1,2,,,1,\r\n')
        self.assertEqual(res.json()['errors'], [])
        self.assertEqual([self.unit(n) for n in ('CEMENT', 'NAILS', 'PIPE', 'BOLT', 'TILES', 'STEEL')],
                         ['bags', 'kgs', 'pcs', 'nos', 'boxes', 'tons'])

    def test_rolls_bundles_and_tins(self):
        res = self.upload('WIRE,,WIRE,,Roll,1,2,,,1,\r\n'
                          'RODS,,STEEL,,Bundles,1,2,,,1,\r\n'
                          'PAINT,,PAINT,,TIN,1,2,,,1,\r\n')
        self.assertEqual(res.json()['errors'], [])
        self.assertEqual([self.unit(n) for n in ('WIRE', 'RODS', 'PAINT')],
                         ['rolls', 'bundles', 'tins'])

    def test_a_blank_unit_comes_from_the_description_then_defaults_to_pcs(self):
        self.upload('ANDIKA POWDER,,POWDER,,,1,2,,BAGS ,1,\r\n'
                    'HAMMER,,TOOLS,,,1,2,,Heavy duty,1,\r\n')
        self.assertEqual(self.unit('ANDIKA POWDER'), 'bags')
        self.assertEqual(self.unit('HAMMER'), 'pcs')

    def test_an_unknown_unit_is_reported_not_guessed(self):
        res = self.upload('ROPE,,ROPES,,Metres,1,2,,,1,\r\n')
        self.assertIn("Unit 'Metres' is not one of", res.json()['errors'][0])
        self.assertFalse(Product.objects.filter(name='ROPE').exists())

    def test_re_uploading_with_a_unit_updates_the_product(self):
        self.upload('CEMENT,,POWDER,,,1,2,,,1,\r\n')
        self.assertEqual(self.unit('CEMENT'), 'pcs')
        self.upload('CEMENT,,POWDER,,Bags,1,2,,,0,\r\n')
        self.assertEqual(self.unit('CEMENT'), 'bags')

    def test_the_template_has_the_unit_column(self):
        res = self.client.get('/inventory/import/template/')
        self.assertIn('Unit', res.content.decode().splitlines()[0].split(','))

    def test_the_unit_is_saved_from_the_product_form(self):
        cat = Category.objects.create(name='POWDER')
        res = self.client.post('/api/products/', {
            'name': 'GYPSUM', 'category': cat.id, 'product_type': 'product', 'unit': 'bags',
            'cost': '100', 'price': '200', 'weight': '0'}, content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()['unit_display'], 'Bags')


class ProductUnitOnDocumentsTest(TestCase):
    """Invoices, delivery notes and quotations print each product's own unit —
    they used to print PCS for everything."""

    def setUp(self):
        from apps.sales.models import Sale, SaleItem
        self.admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        self.client.force_login(self.admin)
        branch = Branch.objects.create(name='Main')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, unit='bags', cost=1, price=2)
        Stock.objects.create(product=self.cement, branch=branch, quantity=100)
        self.sale = Sale.objects.create(invoice_number='U-1', branch=branch, total_amount=10,
                                        status='approved')
        SaleItem.objects.create(sale=self.sale, product=self.cement, quantity=5,
                                price_at_sale=2, subtotal=10)

    def test_the_document_unit_is_the_products(self):
        from apps.sales.views import _uom
        self.assertEqual(_uom(self.cement), 'BAGS')

    def test_the_sale_api_carries_the_unit(self):
        res = self.client.get(f'/api/sales/{self.sale.id}/')
        self.assertEqual(res.json()['items_response'][0]['product_unit'], 'Bags')

    def test_the_invoice_and_delivery_note_render(self):
        for action in ('receipt', 'delivery_note'):
            res = self.client.get(f'/api/sales/{self.sale.id}/{action}/')
            self.assertEqual(res.status_code, 200, action)
            self.assertEqual(res['Content-Type'], 'application/pdf', action)

    def test_a_purchase_order_line_can_be_in_nos(self):
        self.assertIn('nos', dict(PurchaseOrderItem.UNIT_CHOICES))


class VehicleLoadTest(TestCase):
    """Goods against a vehicle: an order weighs Σ quantity × what one unit
    weighs. Kgs and Tons weigh what their unit says; a counted product with
    no weight set is unknown, never zero."""

    def setUp(self):
        from apps.sales.models import Sale, SaleItem
        self.admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        self.client.force_login(self.admin)
        self.branch = Branch.objects.create(name='Main')
        cat = Category.objects.create(name='GOODS')
        make = lambda name, unit, weight=0, kind='product': Product.objects.create(
            name=name, category=cat, unit=unit, weight=weight, cost=1, price=2, product_type=kind)
        self.cement = make('CEMENT', 'bags', 50)
        self.nails = make('NAILS', 'kgs', 7)          # a stray weight on a Kgs product is ignored
        self.steel = make('STEEL', 'tons')
        self.pipe = make('PIPE', 'pcs')               # no weight set
        self.transport = make('TRANSPORT', 'nos', kind='service')
        self.Sale, self.SaleItem = Sale, SaleItem

    def sale(self, *lines):
        sale = self.Sale.objects.create(invoice_number=f'L-{self.Sale.objects.count() + 1}',
                                        branch=self.branch, total_amount=1, status='approved')
        for product, qty in lines:
            self.SaleItem.objects.create(sale=sale, product=product, quantity=qty,
                                         price_at_sale=1, subtotal=qty)
        return sale

    def test_what_one_unit_weighs(self):
        self.assertEqual(self.cement.unit_weight, Decimal('50'))
        self.assertEqual(self.nails.unit_weight, Decimal('1'))
        self.assertEqual(self.steel.unit_weight, Decimal('1000'))
        self.assertIsNone(self.pipe.unit_weight)

    def test_a_fully_weighed_order(self):
        from apps.sales.models import load_of
        sale = self.sale((self.cement, 40), (self.nails, 25), (self.steel, 2), (self.transport, 1))
        kg, missing = load_of(sale.items.all())
        self.assertEqual(kg, Decimal('4025'))       # 2000 + 25 + 2000; the service is not loaded
        self.assertEqual(missing, [])

    def test_an_unweighed_product_is_reported_not_counted_as_zero(self):
        res = self.client.get(f'/api/sales/{self.sale((self.cement, 10), (self.pipe, 30)).id}/')
        body = res.json()
        self.assertEqual(Decimal(str(body['total_weight'])), Decimal('500'))
        self.assertEqual(body['unweighed_items'], ['PIPE'])

    def test_the_delivery_note_renders_with_a_partial_load(self):
        res = self.client.get(f'/api/sales/{self.sale((self.cement, 10), (self.pipe, 3)).id}/delivery_note/')
        self.assertEqual(res.status_code, 200)

    def test_the_import_reads_both_weight_headers(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        for header, name in (('Weight per unit (kg)', 'GYPSUM'), ('Weight (kg)', 'PUTTY')):
            csv = f'Name,Category,Unit,Cost,Price,{header},Opening Stock\r\n{name},POWDER,Bags,1,2,25,1\r\n'
            self.client.post('/api/products/import/', {
                'file': SimpleUploadedFile('p.csv', csv.encode(), 'text/csv')})
            self.assertEqual(Product.objects.get(name=name).unit_weight, Decimal('25'))


# PI No. is required on sales keyed in the browser, and unique.
_GODOWN_PI = __import__('itertools').count(1)


class GodownTest(TestCase):
    """Godowns: stock is counted per godown inside a branch. Mwanza has VOIL
    and Shop 1; selling, dispatching, receiving, adjusting and transferring
    all happen in a named godown, and anything naming none uses the default."""

    @classmethod
    def setUpTestData(cls):
        from django.core.management import call_command
        call_command('create_roles', verbosity=0)

    def setUp(self):
        from django.contrib.auth.models import Group
        from apps.inventory.models import Godown
        from apps.inventory.stock import add_stock
        self.Godown = Godown
        self.mwanza = Branch.objects.create(name='Mwanza Branch')
        self.dar = Branch.objects.create(name='Dar Branch')
        self.voil = Godown.objects.create(branch=self.mwanza, name='VOIL')
        self.shop1 = Godown.objects.create(branch=self.mwanza, name='SHOP 1', kind='shop')
        self.godown1 = Godown.objects.create(branch=self.dar, name='Godown1')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, unit='bags', cost=15000, price=20000)
        add_stock(self.cement, 10, godown=self.voil)
        self.admin = User.objects.create_superuser(username='boss', password='pw', role='admin')
        self.rep = User.objects.create_user(username='rep', password='pw', role='sales_rep',
                                            branch=self.mwanza, godown=self.shop1)
        self.rep.groups.add(Group.objects.get(name='Sales Representative'))

    def qty(self, godown):
        return Stock.objects.filter(product=self.cement, godown=godown).values_list('quantity', flat=True).first() or 0

    def sell(self, user, godown, qty):
        self.client.force_login(user)
        # Unpaid, so on credit: it names a registered customer (walk-in is cash only).
        from apps.sales.models import Customer
        buyer = Customer.objects.get_or_create(name='Godown Buyer')[0]
        body = {'branch': self.mwanza.id, 'customer': buyer.id, 'customer_name': buyer.name,
                'salesperson_name': 'Till Rep', 'pi_number': f'PI-G{next(_GODOWN_PI)}',
                'items': [{'product': self.cement.id, 'quantity': qty}]}
        if godown is not None:
            body['godown'] = godown.id
        return self.client.post('/api/sales/', body, content_type='application/json')

    def test_the_first_godown_is_the_default_and_there_is_only_one(self):
        self.assertTrue(self.voil.is_default)
        self.shop1.refresh_from_db()
        self.assertFalse(self.shop1.is_default)
        self.shop1.is_default = True
        self.shop1.save()
        self.voil.refresh_from_db()
        self.assertFalse(self.voil.is_default)

    def test_a_branch_with_no_godown_gets_a_main_store(self):
        kigoma = Branch.objects.create(name='Kigoma')
        row = Stock.objects.create(product=self.cement, branch=kigoma, quantity=4)
        self.assertEqual(row.godown.name, 'Main Store')
        self.assertTrue(row.godown.is_default)

    def test_stock_is_counted_per_godown_and_summed_per_branch(self):
        from apps.inventory.stock import add_stock
        add_stock(self.cement, 3, godown=self.shop1)
        self.assertEqual((self.qty(self.voil), self.qty(self.shop1)), (10, 3))
        from django.db.models import Sum
        self.assertEqual(Stock.objects.filter(branch=self.mwanza).aggregate(t=Sum('quantity'))['t'], 13)

    def test_a_sale_is_checked_against_its_godown(self):
        self.assertEqual(self.sell(self.admin, self.shop1, 5).status_code, 400)   # SHOP 1 is empty
        self.assertEqual(self.sell(self.admin, self.voil, 5).status_code, 201)
        # 5 of VOIL's 10 are now promised: only 5 more can be sold there.
        self.assertEqual(self.sell(self.admin, self.voil, 6).status_code, 400)

    def test_a_sale_naming_no_godown_uses_the_default(self):
        self.assertEqual(self.sell(self.admin, None, 10).status_code, 201)
        self.assertEqual(self.sell(self.admin, None, 1).status_code, 400)

    def test_a_godown_from_another_branch_is_refused(self):
        res = self.sell(self.admin, self.godown1, 1)
        self.assertEqual(res.status_code, 400)
        self.assertIn('godown', res.json())

    def test_dispatch_takes_the_goods_from_the_sales_godown(self):
        from apps.inventory.stock import add_stock
        from apps.sales.models import Sale
        add_stock(self.cement, 8, godown=self.shop1)
        sale = Sale.objects.get(pk=self.sell(self.admin, self.shop1, 6).json()['id'])
        sale.status = 'approved'
        sale.save()
        res = self.client.post(f'/api/sales/{sale.id}/dispatch_order/',
                               {'store_keeper': self.admin.id, 'lorry_info': 'T 1 AAA'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((self.qty(self.voil), self.qty(self.shop1)), (10, 2))

    def test_a_seller_tied_to_a_shop_sells_from_it(self):
        from apps.inventory.stock import add_stock
        add_stock(self.cement, 4, godown=self.shop1)
        res = self.sell(self.rep, self.voil, 1)
        self.assertEqual(res.status_code, 400)
        self.assertIn('SHOP 1', str(res.json()))
        res = self.sell(self.rep, None, 2)                 # no godown named: theirs is used
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()['godown'], self.shop1.id)
        self.client.force_login(self.rep)
        page = self.client.get('/sales/pos/')
        self.assertContains(page, f'const HOME_GODOWN = {self.shop1.id};')

    def test_a_transfer_moves_stock_between_godowns(self):
        self.client.force_login(self.admin)
        res = self.client.post('/api/transfers/', {
            'product': self.cement.id, 'from_godown': self.voil.id, 'to_godown': self.shop1.id,
            'quantity': 4}, content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual((self.qty(self.voil), self.qty(self.shop1)), (6, 4))
        # Across branches too, and never more than the godown holds.
        res = self.client.post('/api/transfers/', {
            'product': self.cement.id, 'from_godown': self.voil.id, 'to_godown': self.godown1.id,
            'quantity': 7}, content_type='application/json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.qty(self.voil), 6)
        res = self.client.post('/api/transfers/', {
            'product': self.cement.id, 'from_godown': self.voil.id, 'to_godown': self.voil.id,
            'quantity': 1}, content_type='application/json')
        self.assertEqual(res.status_code, 400)

    def _bulk(self, **over):
        cat = Category.objects.get(name='POWDER')
        self.sand = getattr(self, 'sand', None) or Product.objects.create(
            name='SAND', category=cat, unit='tons', cost=1, price=2)
        from apps.inventory.stock import add_stock
        if not Stock.objects.filter(product=self.sand, godown=self.voil).exists():
            add_stock(self.sand, 5, godown=self.voil)
        body = {'from_godown': self.voil.id, 'to_godown': self.shop1.id,
                'date': '2026-12-01', 'dn_number': 'DN-77', 'requested_by': 'Juma',
                'description': 'Restock the shop',
                'items': [{'product': self.cement.id, 'quantity': 3},
                          {'product': self.sand.id, 'quantity': 2}]}
        body.update(over)
        self.client.force_login(self.admin)
        return self.client.post('/api/transfers/bulk/', body, content_type='application/json')

    def test_several_items_move_on_one_transfer_note(self):
        from apps.inventory.models import StockTransfer
        res = self._bulk()
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual((self.qty(self.voil), self.qty(self.shop1)), (7, 3))
        sand = Stock.objects.get(product=self.sand, godown=self.shop1).quantity
        self.assertEqual(sand, 2)
        rows = StockTransfer.objects.all()
        self.assertEqual(rows.count(), 2)
        self.assertEqual(len({r.batch for r in rows}), 1)
        first = rows.first()
        self.assertEqual((first.dn_number, first.requested_by, first.description),
                         ('DN-77', 'Juma', 'Restock the shop'))
        self.assertEqual(timezone.localtime(first.date).date().isoformat(), '2026-12-01')
        self.assertEqual(first.created_by, self.admin)

    def test_a_transfer_note_lands_whole_or_not_at_all(self):
        from apps.inventory.models import StockTransfer
        res = self._bulk(items=[{'product': self.cement.id, 'quantity': 3},
                                {'product': self.cement.id, 'quantity': 8}])   # 11 > 10 held
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.qty(self.voil), 10)
        self.assertFalse(StockTransfer.objects.exists())

    def test_a_transfer_note_needs_its_paperwork(self):
        for field in ('dn_number', 'requested_by', 'description'):
            res = self._bulk(**{field: ''})
            self.assertEqual(res.status_code, 400)
            self.assertIn(field, res.json())
        self.assertEqual(self._bulk(items=[]).status_code, 400)
        self.assertEqual(self._bulk(date='2999-01-01').status_code, 400)
        self.assertEqual(self.qty(self.voil), 10)

    def test_an_adjustment_lands_in_its_godown(self):
        self.client.force_login(self.admin)
        res = self.client.post('/api/stock-adjustments/', {
            'product': self.cement.id, 'branch': self.mwanza.id, 'godown': self.shop1.id,
            'adjustment_type': 'addition', 'quantity': 7, 'reason': 'count'},
            content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual((self.qty(self.voil), self.qty(self.shop1)), (10, 7))

    def test_a_delivery_is_received_into_the_orders_godown(self):
        from apps.inventory.views import _receive_delivery
        supplier = Supplier.objects.create(name='Kibo')
        po = PurchaseOrder.objects.create(supplier=supplier, branch=self.mwanza, godown=self.shop1,
                                          status='sent', created_by=self.admin)
        item = PurchaseOrderItem.objects.create(purchase_order=po, product=self.cement, quantity=20,
                                                unit_cost=15000)
        check = DeliveryCheck.objects.create(purchase_order=po)
        DeliveryCheckItem.objects.create(delivery_check=check, item=item, expected_quantity=20, delivered_quantity=20)
        _receive_delivery(check)
        self.assertEqual((self.qty(self.voil), self.qty(self.shop1)), (10, 20))

    def test_godowns_api(self):
        self.client.force_login(self.admin)
        res = self.client.post('/api/godowns/', {'branch': self.mwanza.id, 'name': 'ALAF', 'kind': 'godown'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        res = self.client.post('/api/godowns/', {'branch': self.mwanza.id, 'name': 'alaf'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 400)                       # same name in the branch
        res = self.client.post('/api/godowns/', {'branch': self.dar.id, 'name': 'ALAF'},
                               content_type='application/json')
        self.assertEqual(res.status_code, 201)                       # fine in another branch
        self.assertEqual(self.client.delete(f'/api/godowns/{self.voil.id}/').status_code, 400)  # holds stock
        self.assertEqual(self.client.delete(f'/api/godowns/{self.shop1.id}/').status_code, 204)

    def test_the_seller_sees_godowns(self):
        self.client.force_login(self.rep)
        res = self.client.get('/api/godowns/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.client.post('/api/godowns/', {'branch': self.mwanza.id, 'name': 'X'},
                                          content_type='application/json').status_code, 403)


class BackdatedDeliveryTest(DeliveryFlowTestCase):
    """A back-dated order is checked today for goods that arrived weeks ago:
    the Store Manager keys the delivery date, and that is the date it carries."""

    def setUp(self):
        super().setUp()
        from datetime import timedelta
        from django.utils import timezone
        self.today = timezone.localdate()
        self.order_day = self.today - timedelta(days=30)
        self.delivery_day = self.today - timedelta(days=20)
        PurchaseOrder.objects.filter(pk=self.po.pk).update(order_date=self.order_day)
        self.confirm()

    def check_on(self, day):
        self.client.force_login(self.store_manager)
        return self.client.post(
            f'/api/purchase-orders/{self.po.id}/cross_check/',
            {'delivered_on': day, 'items': [
                {'item': self.cement_item.id, 'delivered_quantity': 100},
                {'item': self.iron_item.id, 'delivered_quantity': 50},
            ]},
            content_type='application/json',
        )

    def test_the_store_manager_keys_the_delivery_date(self):
        res = self.check_on(self.delivery_day.isoformat())
        self.assertEqual(res.status_code, 200, res.content)
        check = DeliveryCheck.objects.get(purchase_order=self.po)
        self.assertEqual(check.delivered_on, self.delivery_day)
        self.assertTrue(check.delivered_before_check)

    def test_the_stock_report_dates_the_delivery_by_it(self):
        from apps.inventory.movements import _po_lines, _delivery_moment
        self.check_on(self.delivery_day.isoformat())
        lines = list(_po_lines(date_from=self.delivery_day, date_to=self.delivery_day))
        self.assertEqual(len(lines), 2)
        self.assertEqual(_delivery_moment(lines[0].delivery_check).date(), self.delivery_day)
        self.assertFalse(list(_po_lines(date_from=self.today, date_to=self.today)))

    def test_blank_means_today(self):
        self.assertEqual(self.check_on('').status_code, 200)
        self.assertEqual(DeliveryCheck.objects.get(purchase_order=self.po).delivered_on, self.today)

    def test_not_before_the_order_nor_in_the_future(self):
        from datetime import timedelta
        too_early = self.check_on((self.order_day - timedelta(days=1)).isoformat())
        self.assertEqual(too_early.status_code, 400)
        self.assertIn('before the order date', too_early.json()['detail'])
        future = self.check_on((self.today + timedelta(days=1)).isoformat())
        self.assertEqual(future.status_code, 400)
        self.assertFalse(DeliveryCheck.objects.filter(purchase_order=self.po).exists())
        self.assertEqual(self.stock_of(self.cement), 0)


class DeclaredPartDeliveryTest(DeliveryFlowTestCase):
    """Afisa Ugavi declares what arrived and why the rest is short; when the
    Store Manager counts the same, it goes to stock with no Admin step and the
    balance waits for arrival on the order."""

    def declare(self, cement, iron, cement_note='', iron_note=''):
        self.client.force_login(self.afisa)
        return self.client.post(
            f'/api/purchase-orders/{self.po.id}/confirm/',
            {'items': [
                {'item': self.cement_item.id, 'declared_quantity': cement, 'note': cement_note},
                {'item': self.iron_item.id, 'declared_quantity': iron, 'note': iron_note},
            ]},
            content_type='application/json',
        )

    def test_a_short_line_needs_a_reason(self):
        res = self.declare(100, 30)
        self.assertEqual(res.status_code, 400)
        self.assertIn('Iron Sheets', res.json()['detail'])
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'sent')

    def test_declared_part_delivery_goes_to_stock_and_the_rest_waits(self):
        from apps.core.models import Notification
        from apps.inventory.templatetags.po_tags import orders_awaiting_arrival
        self.assertEqual(self.declare(100, 30, iron_note='Lorry full, rest on Friday').status_code, 200)
        res = self.cross_check(100, 30)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(res.json()['has_discrepancy'])

        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'partial')
        self.assertEqual((self.stock_of(self.cement), self.stock_of(self.iron)), (100, 30))
        check = DeliveryCheck.objects.get(purchase_order=self.po)
        self.assertEqual(check.decision, 'part_declared')
        line = check.lines.get(item=self.iron_item)
        self.assertEqual((line.declared_quantity, line.declared_note),
                         (30, 'Lorry full, rest on Friday'))
        self.assertTrue(Notification.objects.filter(
            recipient=self.afisa, title__contains='still waiting for arrival').exists())

        # The warning lists the order and exactly what is still to come.
        waiting = orders_awaiting_arrival(self.store_manager)
        self.assertEqual([row['po'].id for row in waiting], [self.po.id])
        self.assertEqual([(it.product.name, it.outstanding) for it in waiting[0]['waiting']],
                         [('Iron Sheets', 20)])
        self.client.force_login(self.afisa)
        page = self.client.get(reverse('inventory:purchase_order_list'))
        self.assertContains(page, 'still waiting for arrival')
        self.assertContains(page, f'PO-{self.po.id:05d}')

        # The balance arrives: confirm again, count it, and the order closes.
        self.assertEqual(self.declare(0, 20).status_code, 200)
        self.assertEqual(self.cross_check(0, 20).status_code, 200)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'received')
        self.assertEqual(self.stock_of(self.iron), 50)
        self.assertEqual(orders_awaiting_arrival(self.store_manager), [])

    def test_counting_less_than_declared_still_goes_to_the_admin(self):
        self.declare(100, 30, iron_note='Rest on Friday')
        res = self.cross_check(100, 25)
        self.assertTrue(res.json()['has_discrepancy'])
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, 'discrepancy')
        self.assertEqual((self.stock_of(self.cement), self.stock_of(self.iron)), (0, 0))

    def test_nothing_arrived_is_refused(self):
        res = self.declare(0, 0, 'none', 'none')
        self.assertEqual(res.status_code, 400)


class AwaitingArrivalOnTheDashboardTest(DeliveryFlowTestCase):
    def test_the_dashboard_shows_the_warning(self):
        self.client.force_login(self.afisa)
        self.client.post(f'/api/purchase-orders/{self.po.id}/confirm/', {'items': [
            {'item': self.cement_item.id, 'declared_quantity': 100},
            {'item': self.iron_item.id, 'declared_quantity': 10, 'note': 'Rest next week'},
        ]}, content_type='application/json')
        self.cross_check(100, 10)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('dashboard'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Stock still waiting for arrival')
        self.assertContains(page, 'Iron Sheets')


class _StockReportData:
    """Cement at Main Branch, 70 on hand: sale A (Nov 27, 30, delivered Nov 28),
    sale B (Dec 1, 25: 10 delivered Dec 2, 5 on Dec 10), +20 found on Dec 3."""

    def setUp(self):
        import datetime as dt
        from django.utils import timezone
        from apps.inventory.models import StockAdjustment
        from apps.sales.models import Sale, SaleItem, SaleItemDelivery
        tz = timezone.get_current_timezone()
        at = lambda m, d: timezone.make_aware(dt.datetime(2026, m, d, 10), tz)
        self.branch = Branch.objects.create(name='Main Branch')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        Product.objects.create(name='IDLE THING', category=cat, cost=1, price=2)   # never held, never moved
        Stock.objects.create(product=self.cement, branch=self.branch, quantity=70)
        adj = StockAdjustment.objects.create(product=self.cement, branch=self.branch,
                                             adjustment_type='addition', quantity=20, reason='found')
        StockAdjustment.objects.filter(pk=adj.pk).update(created_at=at(12, 3))
        Stock.objects.filter(product=self.cement).update(quantity=70)     # whatever a signal did
        a = Sale.objects.create(branch=self.branch, invoice_number='A', status='dispatched',
                                total_amount=1, created_at=at(11, 27))
        b = Sale.objects.create(branch=self.branch, invoice_number='B', status='partial',
                                total_amount=1, created_at=at(12, 1))
        ia = SaleItem.objects.create(sale=a, product=self.cement, quantity=30, delivered_quantity=30,
                                     price_at_sale=1, subtotal=30)
        ib = SaleItem.objects.create(sale=b, product=self.cement, quantity=25, delivered_quantity=15,
                                     price_at_sale=1, subtotal=25)
        SaleItemDelivery.objects.create(item=ia, quantity=30, delivered_at=at(11, 28))
        SaleItemDelivery.objects.create(item=ib, quantity=10, delivered_at=at(12, 2))
        SaleItemDelivery.objects.create(item=ib, quantity=5, delivered_at=at(12, 10))
        self.admin = User.objects.create_superuser(username='boss', password='pw')
        self.client.force_login(self.admin)

    URL = '/inventory/reports/stock-summary/?date_from=2026-12-01&date_to=2026-12-05'


class StockSummaryReportTest(_StockReportData, TestCase):
    """Reports -> Stock Summary: opening, in, out and closing per item, out
    counted by deliveries or by sales, and the columns always add up."""

    def row(self, basis):
        rows = self.client.get(self.URL + '&basis=' + basis).context['rows']
        self.assertEqual([r['item'] for r in rows], ['CEMENT'])
        r = rows[0]
        return r['opening'], r['in'], r['out'], r['closing']

    def test_by_deliveries(self):
        # 95 before records -> 65 after Nov 28; +20 on Dec 3, -10 on Dec 2; -5 on Dec 10 lands on 70.
        self.assertEqual(self.row('deliveries'), (65, 20, 10, 75))

    def test_by_sales(self):
        # Sold, delivered or not: 25 on Dec 1. Anchored on 70 on hand less 10 still to deliver.
        self.assertEqual(self.row('sales'), (65, 20, 25, 60))

    def test_a_period_past_the_last_movement_closes_on_the_shelf(self):
        rows = self.client.get('/inventory/reports/stock-summary/?date_from=2026-12-01'
                               '&date_to=2026-12-31&basis=deliveries').context['rows']
        self.assertEqual(rows[0]['closing'], 70)

    def test_excel_layout(self):
        import io
        from openpyxl import load_workbook
        res = self.client.get(self.URL.replace('stock-summary/', 'stock-summary/export/') + '&basis=sales')
        ws = load_workbook(io.BytesIO(res.content)).active
        self.assertEqual(ws['A1'].value, 'STOCK SUMMARY REPORT')
        self.assertEqual([ws['A2'].value, ws['C2'].value, ws['D2'].value], ['PERIOD', '01/12/2026', '05/12/2026'])
        self.assertEqual([ws['A4'].value, ws['A5'].value], [' - ALL BRANCHES', ' - SALES'])
        self.assertEqual([c.value for c in ws[6]], ['ITEM NAME', 'OPENING BALANCE', 'IN', 'OUT', 'CLOSING BALANCE'])
        self.assertEqual([c.value for c in ws[7]], ['CEMENT', 65, 20, 25, 60])


class StockLedgerReportTest(_StockReportData, TestCase):
    """Reports -> Stock Ledger: one item movement by movement; its opening and
    closing are the summary's. Reuses the summary's data."""

    def ledger(self, basis):
        res = self.client.get(self.URL.replace('stock-summary', 'stock-ledger')
                              + f'&basis={basis}&product={self.cement.id}')
        self.assertEqual(res.status_code, 200)
        return res.context

    def test_by_deliveries(self):
        ctx = self.ledger('deliveries')
        self.assertEqual(ctx['opening'], 65)
        self.assertEqual([(r['date'].day, r['branch'], r['in'], r['out'], r['balance']) for r in ctx['rows']],
                         [(2, 'Main Branch', 0, 10, 55), (3, 'Main Branch', 20, 0, 75)])
        self.assertTrue(ctx['rows'][1]['order_no'].startswith('ADJ-'))   # an adjustment quotes its own number
        self.assertEqual(ctx['closing'], 75)

    def test_by_sales(self):
        ctx = self.ledger('sales')
        self.assertEqual([(r['date'].day, r['in'], r['out'], r['balance']) for r in ctx['rows']],
                         [(1, 0, 25, 40), (3, 20, 0, 60)])
        self.assertEqual(ctx['closing'], 60)

    def test_a_sale_row_carries_its_references(self):
        from apps.sales.models import Sale
        Sale.objects.filter(invoice_number='B').update(order_number='106409', pi_number='PI-9',
                                                       customer_name='KOJAS')
        row = self.ledger('sales')['rows'][0]
        self.assertEqual((row['order_no'], row['pi_no'], row['customer']), ('106409', 'PI-9', 'KOJAS'))

    def test_excel(self):
        import io
        from openpyxl import load_workbook
        res = self.client.get('/inventory/reports/stock-ledger/export/?date_from=2026-12-01&date_to=2026-12-05'
                              f'&basis=deliveries&product={self.cement.id}')
        ws = load_workbook(io.BytesIO(res.content)).active
        self.assertEqual(ws['A1'].value, 'STOCK LEDGER')
        self.assertEqual([c.value for c in ws[8]],
                         ['DATE', 'BRANCH', 'ORDER NO', 'PI NO', 'CUSTOMER NAME', 'IN', 'OUT', 'RUNNING BALANCE'])
        self.assertEqual(ws['H9'].value, 65)       # opening
        self.assertEqual(ws['H12'].value, 75)      # closing

    def test_no_item_picked_shows_the_picker(self):
        res = self.client.get('/inventory/reports/stock-ledger/')
        self.assertContains(res, 'Select a stock item')


class PurchaseOrderTransportTest(TestCase):
    """Vehicle No., driver name, D/Licence No. and driver mobile ride on the
    order: saved from the form, shown to the Store Manager and on the PDF."""

    def setUp(self):
        self.branch = Branch.objects.create(name='Main Branch')
        self.supplier = Supplier.objects.create(name='Twiga Cement')
        cat = Category.objects.create(name='POWDER')
        self.cement = Product.objects.create(name='CEMENT', category=cat, cost=15000, price=20000)
        self.client.force_login(User.objects.create_superuser(username='boss', password='pw'))

    def test_saved_and_shown(self):
        res = self.client.post('/api/purchase-orders/', {
            'supplier': self.supplier.id, 'branch': self.branch.id, 'status': 'draft',
            'vehicle_number': 'T 123 ABC', 'driver_name': 'Juma Hassan',
            'driver_licence_number': 'DL-445566', 'driver_mobile': '0712345678',
            'items_input': [{'product': self.cement.id, 'quantity': 5, 'unit_cost': 15000}],
        }, content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
        po = PurchaseOrder.objects.get()
        self.assertEqual((po.vehicle_number, po.driver_name, po.driver_licence_number, po.driver_mobile),
                         ('T 123 ABC', 'Juma Hassan', 'DL-445566', '0712345678'))
        row = self.client.get('/api/purchase-orders/').json()[0]
        self.assertEqual(row['driver_mobile'], '0712345678')
        self.assertEqual(self.client.get(f'/api/purchase-orders/{po.id}/pdf/').status_code, 200)
        PurchaseOrder.objects.filter(pk=po.pk).update(status='awaiting_check')
        page = self.client.get(f'/inventory/deliveries/verify/{po.id}/')
        self.assertContains(page, 'T 123 ABC')
        self.assertContains(page, 'DL-445566')

    def test_optional(self):
        res = self.client.post('/api/purchase-orders/', {
            'supplier': self.supplier.id, 'branch': self.branch.id, 'status': 'draft',
            'items_input': [{'product': self.cement.id, 'quantity': 5, 'unit_cost': 15000}],
        }, content_type='application/json')
        self.assertEqual(res.status_code, 201, res.content)
