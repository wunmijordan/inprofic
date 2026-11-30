from datetime import date
from decimal import Decimal
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from accounts.models import CustomUser,UserBusiness,UserModulePermission
from accounts.services import seed_business_roles
from core.models import Business
from inventory.models import FinishedGood
from sales.models import Customer,CustomerProductPrice,CustomerPayment,Sale,SaleItem


class CustomerActivityTests(TestCase):
    def setUp(self):
        self.business=Business.objects.create(name='Customer activity',slug='customer-activity')
        self.admin=CustomUser.objects.create_superuser(username='activity-admin',password='test-password')
        self.customer=Customer.raw_objects.create(business=self.business,name='Ada',region='Lagos',customer_group='Trade')
        self.good=FinishedGood.raw_objects.create(business=self.business,name='Bread',unit='loaf',units_per_batch=1)
        CustomerProductPrice.raw_objects.create(business=self.business,customer=self.customer,finished_good=self.good,channel='distribution',price=80)
        self.client.force_login(self.admin)
        self.url=reverse('customer_activity',args=[self.customer.pk])
        self.dates={'start':'2026-10-01','end':'2026-10-31'}

    def sale(self,day,*,master=True,name='Ada',price=50):
        sale=Sale.raw_objects.create(business=self.business,date=day,customer_master=self.customer if master else None,
            customer=name,transaction_type='unpaid',source='distribution_order')
        SaleItem.objects.create(sale=sale,finished_good=self.good,piece_qty=2,price=price)
        return sale

    def test_period_activity_uses_frozen_prices_and_includes_linked_renamed_and_legacy_records(self):
        sale=self.sale(date(2026,10,2),name='Old customer name')
        self.sale(date(2026,10,3),master=False)
        self.sale(date(2026,9,30))
        CustomerPayment.raw_objects.create(business=self.business,sale=sale,date=date(2026,10,5),amount=20,customer='Old customer name')
        response=self.client.get(self.url,self.dates)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.context['sale_count'],2)
        self.assertEqual(response.context['invoiced'],200)
        self.assertEqual(response.context['recorded_payments'],20)
        self.assertContains(response,'80.00 / loaf')
        self.assertContains(response,'2 loaves')
        self.assertEqual(response.context['outstanding'],180)
        detail=self.client.get(reverse('dashboard_search_detail'),{'type':'customer','channel':'distribution','value':self.customer.name})
        self.assertEqual(detail.status_code,200)
        self.assertEqual(detail.json()['activity_url'],self.url)

    def test_customer_scope_access_and_invalid_dates(self):
        other=Business.objects.create(name='Private',slug='private-customer-activity')
        private=Customer.raw_objects.create(business=other,name='PRIVATE CUSTOMER')
        self.assertEqual(self.client.get(reverse('customer_activity',args=[private.pk])).status_code,404)
        response=self.client.get(self.url,{'start':'2026-10-31','end':'2026-10-01'})
        self.assertContains(response,'end date must be on or after')
        self.assertNotIn('sales',response.context)
        roles=seed_business_roles(self.business)
        user=CustomUser.objects.create_user(username='activity-denied',password='test-password')
        member=UserBusiness.objects.create(business=self.business,user=user,role=roles[CustomUser.ROLE_BUSINESS_ADMIN])
        UserModulePermission.objects.create(membership=member,module='sales',can_view=False,can_edit=False)
        cache.clear();self.client.force_login(user)
        self.assertEqual(self.client.get(self.url).status_code,403)

    def test_activity_is_paginated_and_other_customers_are_excluded(self):
        for _ in range(26):self.sale(date(2026,10,1))
        self.sale(date(2026,10,1),master=False,name='Someone else',price=999)
        response=self.client.get(self.url,self.dates)
        self.assertEqual(response.context['sale_count'],26)
        self.assertEqual(len(response.context['sales']),25)
        self.assertEqual(response.context['invoiced'],2600)
        self.assertEqual(len(self.client.get(self.url,{**self.dates,'sales_page':'2'}).context['sales']),1)
        self.assertEqual(self.client.post(self.url,{}).status_code,405)

    def test_production_and_returns_sections_follow_their_module_permissions(self):
        from production.models import Order
        from inventory.models import DistributionReturn
        sale=self.sale(date(2026,10,2))
        Order.raw_objects.create(business=self.business,date=date(2026,10,2),customer=self.customer,
            customer_name=self.customer.name,order_type='distribution',status='pending')
        DistributionReturn.raw_objects.create(business=self.business,date=date(2026,10,3),sale_item=sale.items.get(),
            quantity=1,condition=DistributionReturn.REDISTRIBUTABLE,reason='Customer return')
        page=self.client.get(self.url,self.dates)
        self.assertEqual(len(page.context['orders']),1)
        self.assertEqual(len(page.context['returns']),1)
        roles=seed_business_roles(self.business)
        user=CustomUser.objects.create_user(username='activity-sales-only',password='test-password')
        member=UserBusiness.objects.create(business=self.business,user=user,role=roles[CustomUser.ROLE_BUSINESS_ADMIN])
        for module in ('production','inventory'):
            UserModulePermission.objects.create(membership=member,module=module,can_view=False,can_edit=False)
        cache.clear();self.client.force_login(user)
        page=self.client.get(self.url,self.dates)
        self.assertEqual(page.status_code,200)
        self.assertNotIn('orders',page.context)
        self.assertNotIn('returns',page.context)

    def test_manual_invoice_is_saved_for_reference_without_operational_records(self):
        from core.models import AuditLog, FinancialTransaction
        from inventory.models import MarketStockMovement, StockMovement
        from sales.models import ManualInvoice
        create = reverse('manual_invoice_create')
        response = self.client.post(create, {
            'period_start': '2026-10-09', 'period_end': '2026-10-09',
            'customer_name': 'Ada', 'customer_phone': '08000000000', 'customer_email': 'ada@example.test',
            'customer_note': 'Thank you for your order.',
            'lines-TOTAL_FORMS': '2', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '1', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-description': 'Bread delivery', 'lines-0-quantity': '4', 'lines-0-unit': 'loaves', 'lines-0-unit_price': '120',
            'lines-1-description': 'Delivery', 'lines-1-quantity': '1', 'lines-1-unit': 'service', 'lines-1-unit_price': '500',
        })
        self.assertRedirects(response, f'{reverse("manual_invoice_list")}?open_invoice=1')
        invoice = ManualInvoice.raw_objects.get(business=self.business)
        self.assertEqual((invoice.reference, invoice.total), ('MDI-000001', 980))
        self.assertFalse(Sale.raw_objects.filter(business=self.business).exists())
        self.assertFalse(FinancialTransaction.raw_objects.filter(business=self.business).exists())
        self.assertFalse(StockMovement.raw_objects.filter(business=self.business).exists())
        self.assertFalse(MarketStockMovement.raw_objects.filter(business=self.business).exists())
        self.assertFalse(AuditLog.raw_objects.filter(business=self.business).exists())
        page = self.client.get(reverse('manual_invoice_document', args=[invoice.pk]))
        self.assertContains(page, 'Bread delivery')
        self.assertContains(page, 'MDI-000001')
        self.assertContains(page, 'Invoice total')
        self.assertContains(self.client.get(reverse('manual_invoice_list')), 'MDI-000001')
        self.assertNotContains(page, 'Payment is not recorded')
        self.assertNotContains(page, 'Reference only')
        self.assertNotContains(page, 'Payment:')

    def test_manual_invoice_rejects_invalid_period_and_is_business_scoped(self):
        invalid = self.client.post(reverse('manual_invoice_create'), {
            'period_start': '2026-10-11', 'period_end': '2026-10-10', 'customer_name': 'Ada',
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '1', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-description': 'Bread', 'lines-0-quantity': '1', 'lines-0-unit': 'loaf', 'lines-0-unit_price': '100',
        })
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, 'end date must be on or after')
        other = Business.objects.create(name='Manual invoice other', slug='manual-invoice-other')
        from sales.models import ManualInvoice, ManualInvoiceLine
        invoice = ManualInvoice.raw_objects.create(business=other, period_start=date(2026, 10, 1), period_end=date(2026, 10, 1), customer_name='Private')
        ManualInvoiceLine.objects.create(invoice=invoice, description='Private line', quantity=1, unit_price=1)
        self.assertEqual(self.client.get(reverse('manual_invoice_document', args=[invoice.pk])).status_code, 404)

    def test_manual_invoice_uses_customer_snapshot_and_selected_selling_portion(self):
        from inventory.models import ProductPortionProfile
        from sales.models import ManualInvoice
        ProductPortionProfile.raw_objects.create(
            business=self.business, finished_good=self.good, active=True,
            customer_unit='pack', base_quantity=4,
        )
        create = reverse('manual_invoice_create')
        page = self.client.get(create)
        self.assertContains(page, 'Existing customer (optional)')
        self.assertContains(page, 'Bread · pack · 4 loaves')
        self.assertEqual(page.context['formset'].total_form_count(), 1)
        response = self.client.post(create, {
            'period_start': '2026-10-09', 'period_end': '2026-10-09',
            'existing_customer': self.customer.pk, 'customer_name': '', 'customer_phone': '', 'customer_email': '',
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '1', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-product_option': f'standard:{self.good.pk}', 'lines-0-description': '',
            'lines-0-quantity': '2', 'lines-0-unit': 'tampered', 'lines-0-unit_price': '',
        })
        self.assertRedirects(response, f'{reverse("manual_invoice_list")}?open_invoice=1')
        invoice = ManualInvoice.raw_objects.get(business=self.business)
        line = invoice.lines.get()
        self.assertEqual((invoice.customer_master, invoice.customer_name, invoice.customer_phone, line.description, line.unit, line.unit_price), (self.customer, 'Ada', '', 'Bread', 'pack', Decimal('80.00')))
        self.assertTrue(line.follows_customer_price)
        self.assertEqual(Customer.raw_objects.filter(business=self.business).count(), 1)

    def test_manual_invoice_uses_distribution_price_without_customer_agreement(self):
        from inventory.models import FinishedGoodChannelPrice
        from sales.models import ManualInvoice

        FinishedGoodChannelPrice.objects.create(
            finished_good=self.good, channel='distribution', price=Decimal('65.00'),
        )
        response = self.client.post(reverse('manual_invoice_create'), {
            'period_start': '2026-10-09', 'period_end': '2026-10-09',
            'customer_name': 'New bill-to name',
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0', 'lines-MIN_NUM_FORMS': '1', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-product_option': f'standard:{self.good.pk}', 'lines-0-description': '',
            'lines-0-quantity': '2', 'lines-0-unit': 'tampered', 'lines-0-unit_price': '',
        })

        self.assertRedirects(response, f'{reverse("manual_invoice_list")}?open_invoice=1')
        line = ManualInvoice.raw_objects.get(business=self.business).lines.get()
        self.assertEqual((line.unit, line.unit_price), ('loaf', Decimal('65.00')))

    def test_manual_invoice_can_be_edited_deleted_and_refreshed_from_customer_price(self):
        from sales.models import ManualInvoice, ManualInvoiceLine

        invoice = ManualInvoice.raw_objects.create(
            business=self.business, created_by=self.admin, period_start=date(2026, 10, 9),
            period_end=date(2026, 10, 9), customer_master=self.customer, customer_name='Ada',
        )
        ManualInvoiceLine.objects.create(
            invoice=invoice, description='Bread', quantity=2, unit='loaf', unit_price=80,
            finished_good=self.good, product_option_key=f'standard:{self.good.pk}', follows_customer_price=True,
        )
        agreement = CustomerProductPrice.raw_objects.get(customer=self.customer, finished_good=self.good, channel='distribution')
        response = self.client.post(reverse('customer_edit', args=[self.customer.pk]), {
            'name': 'Ada', 'phone': '', 'email': '', 'address': '', 'region': 'Lagos',
            'customer_group': 'Trade', 'credit_limit': '0', 'payment_terms_days': '0', 'active': 'on', 'notes': '',
            'prices-TOTAL_FORMS': '1', 'prices-INITIAL_FORMS': '1', 'prices-MIN_NUM_FORMS': '0', 'prices-MAX_NUM_FORMS': '1000',
            'prices-0-id': agreement.pk, 'prices-0-finished_good': self.good.pk,
            'prices-0-channel': 'distribution', 'prices-0-price': '95',
        })
        self.assertEqual(response.status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.lines.get().unit_price, Decimal('95.00'))
        self.assertContains(self.client.get(reverse('manual_invoice_document', args=[invoice.pk])), '190.00')

        edit = self.client.post(reverse('manual_invoice_edit', args=[invoice.pk]), {
            'period_start': '2026-10-09', 'period_end': '2026-10-09',
            'existing_customer': self.customer.pk, 'customer_name': 'Ada', 'customer_phone': '', 'customer_email': '', 'customer_note': '',
            'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '1', 'lines-MIN_NUM_FORMS': '1', 'lines-MAX_NUM_FORMS': '1000',
            'lines-0-id': invoice.lines.get().pk, 'lines-0-product_option': f'standard:{self.good.pk}',
            'lines-0-description': '', 'lines-0-quantity': '3', 'lines-0-unit': 'tampered', 'lines-0-unit_price': '',
        })
        self.assertRedirects(edit, f'{reverse("manual_invoice_list")}?open_invoice={invoice.pk}')
        invoice.refresh_from_db()
        self.assertEqual((invoice.lines.get().quantity, invoice.lines.get().unit_price), (Decimal('3.00'), Decimal('95.00')))
        self.assertContains(self.client.get(reverse('manual_invoice_list'), {'open_invoice': invoice.pk}), invoice.reference)

        deleted = self.client.post(reverse('manual_invoice_delete', args=[invoice.pk]))
        self.assertRedirects(deleted, reverse('manual_invoice_list'))
        self.assertFalse(ManualInvoice.raw_objects.filter(pk=invoice.pk).exists())
