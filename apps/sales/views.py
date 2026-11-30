from decimal import Decimal

from core.quantities import product_price_fields, set_product_price, product_portion

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Prefetch, Q
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from .forms import (SaleForm, SaleItemFormSet, CustomerForm, CustomerProductPriceFormSet,
                    ManualInvoiceForm, ManualInvoiceLineFormSet, manual_invoice_customer_prices,
                    manual_invoice_product_options)
from .manual_invoice_pricing import refresh_manual_invoice_customer_prices
from .models import Customer, CustomerPayment, CustomerProductPrice, ManualInvoice, Sale, SaleItem, return_prefetch
from inventory.models import FinishedGood
from production.models import ProductionCostSnapshot
from inventory.services import consume_transferred_physical_stock, record_finished_good_movement
from inventory.models import StockMovement
from core.invoice import sale_invoice_pdf
from core.services import record_cash, audit
from core import ledger
from core.models import FinancialTransaction
from core.verticals import vertical_config


def today():
    return timezone.localdate()


def _direct_sale_prices(channel, saleable_products):
    goods = FinishedGood.objects.filter(saleable_products).select_related("portion_profile").prefetch_related("channel_prices")
    prices = {str(g.pk): str(g.selling_price_for(channel)) for g in goods}
    customer_prices = {}
    if channel == "distribution":
        for customer_id, good_id, price in CustomerProductPrice.objects.filter(
            channel=channel,
            customer__active=True,
        ).values_list("customer_id", "finished_good_id", "price"):
            customer_prices.setdefault(str(customer_id), {})[str(good_id)] = str(price)
    portions = {str(g.pk): {"factor":str(product_portion(g)[1]),"unit":product_portion(g)[0],"base_unit":g.unit} for g in goods}
    return prices, customer_prices, portions


@login_required
def customer_list(request):
    open_sales = (
        Sale.objects.filter(
            source__in=("distribution_order", "online_order"),
            transaction_type__in=("unpaid", "partial"),
        )
        .prefetch_related(
            Prefetch("items", queryset=SaleItem.objects.select_related("finished_good").prefetch_related(return_prefetch())),
            Prefetch("payments", queryset=CustomerPayment.raw_objects.filter(business=request.business)),
        )
    )
    customers = Customer.objects.prefetch_related(
        Prefetch("sales_records", queryset=open_sales, to_attr="_open_sales_for_balance")
    )
    return render(request, "sales/customers_list.html", {"customers": customers})


@login_required
def customer_form(request, pk=None):
    obj = get_object_or_404(Customer.objects.filter(business=request.business), pk=pk) if pk else None
    customer_instance = obj if obj else Customer(business=request.business, created_by=request.user)
    if request.method == "POST":
        form = CustomerForm(request.POST, instance=obj)
        price_formset = CustomerProductPriceFormSet(
            request.POST, instance=customer_instance, prefix="prices"
        )
        parent_valid = form.is_valid()
        pricing_valid = price_formset.is_valid()
        if parent_valid and pricing_valid:
            with transaction.atomic():
                customer = form.save(commit=False)
                customer.business = request.business
                if obj is None:
                    customer.created_by = request.user
                customer.save()
                price_formset.instance = customer
                prices = price_formset.save(commit=False)
                for price in prices:
                    price.business = request.business
                    if not price.pk:
                        price.created_by = request.user
                    price.save()
                for deleted in price_formset.deleted_objects:
                    deleted.delete()
                refresh_manual_invoice_customer_prices_for_customer(customer)
            messages.success(request, "Customer saved.")
            from accounts.services import user_has_permission
            if price_formset.has_changed() and customer.product_prices.filter(channel="distribution").exists() and all(
                user_has_permission(request.user, request.business, module, "edit") for module in ("sales", "finance")
            ):
                return redirect("customer_reprice", pk=customer.pk)
            return redirect("customer_list")
    else:
        form = CustomerForm(instance=obj)
        price_formset = CustomerProductPriceFormSet(instance=customer_instance, prefix="prices")
    return render(request, "sales/customer_form.html", {
        "form": form, "price_formset": price_formset, "obj": obj
    })


@login_required
def customer_toggle_active(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    if request.method == "POST":
        customer.active = not customer.active
        customer.save(update_fields=["active", "updated_at"])
        messages.success(request, f"Customer {'activated' if customer.active else 'archived'}.")
    return redirect("customer_list")


@login_required
def sales_list(request):
    sales = list(
        Sale.objects.select_related("business", "created_by", "linked_order", "customer_master").prefetch_related(
            Prefetch("items", queryset=SaleItem.objects.select_related("finished_good").prefetch_related(return_prefetch()))
        )
    )
    customer_ids = dict(Customer.objects.filter(business=request.business).values_list('name','pk'))
    for sale in sales:
        sale.activity_customer_id = sale.customer_master_id or customer_ids.get(sale.customer)
    total_revenue = sum((s.net_total for s in sales if s.transaction_type == "paid"), Decimal("0"))
    unpaid_value = sum((s.net_total for s in sales if s.transaction_type == "unpaid"), Decimal("0"))
    return render(request, "sales/sales_list.html", {"sales": sales, "total_revenue": total_revenue, "unpaid_value": unpaid_value})


@login_required
@transaction.atomic
def sale_form(request):
    """Physical store stock only — immediate, deducts from existing shelf
    stock right away. For a customer order or a physical store restock
    (production needed first), use the Orders page instead."""
    sale_channel = vertical_config(request.business)["direct_sale_channel"]
    saleable_products = (
        Q(stock__isnull=False, reorder_level__gt=0)
        | Q(stock__isnull=False, business__vertical__in=("wholesale", "retail"))
        | Q(transferred_market_stock__gt=0)
    )
    if request.method == "POST":
        form = SaleForm(request.POST, business=request.business)
        formset = SaleItemFormSet(request.POST, instance=Sale())
        if form.is_valid() and formset.is_valid():
            product_ids = sorted({f.cleaned_data['finished_good'].pk for f in formset.forms
                                  if f.cleaned_data and not f.cleaned_data.get('DELETE')})
            locked = {g.pk: g for g in FinishedGood.objects.select_for_update().filter(pk__in=product_ids).order_by('pk')}
            required = {}
            for row in formset.forms:
                if not row.cleaned_data or row.cleaned_data.get('DELETE'):
                    continue
                good = locked[row.cleaned_data['finished_good'].pk]
                row.cleaned_data['finished_good'] = good
                row.instance.finished_good = good
                qty = (row.cleaned_data.get('batch_qty') or Decimal('0')) * (good.units_per_batch or Decimal('1')) + (row.cleaned_data.get('piece_qty') or Decimal('0'))
                required[good.pk] = required.get(good.pk, Decimal('0')) + qty
            # Defence in depth: the form queryset already restricts choices,
            # but never rely on browser-side/form rendering restrictions alone.
            invalid_products = [
                f.cleaned_data["finished_good"].name
                for f in formset.forms
                if f.cleaned_data and not f.cleaned_data.get("DELETE")
                and f.cleaned_data.get("finished_good")
                and not f.cleaned_data["finished_good"].can_sell_from_physical_store
            ]
            if invalid_products:
                formset.forms[0].add_error(
                    "finished_good",
                    "Only products in physical-store shelf stock can be sold here.",
                )
            # Backlog entry records history, so live shortage checks do not apply.
            force = request.POST.get("force") == "1" or ledger.is_backlog_scope()
            shortages = []
            checked = set()
            for f in formset.forms:
                if not f.cleaned_data or f.cleaned_data.get("DELETE"):
                    continue
                good = f.cleaned_data["finished_good"]
                if good.pk in checked:
                    continue
                checked.add(good.pk)
                if not good.can_sell_from_physical_store:
                    shortages.append({"name": good.name, "unit": good.unit, "needed": Decimal("0"), "have": Decimal("0"), "short": Decimal("0"), "message": "Not available for physical-store sales."})
                    continue
                upb = good.units_per_batch or Decimal("1")
                total_units = required[good.pk]
                # Customer checkout reservations are a temporary hard hold.
                # Direct/POS sales must not consume those units while a website
                # customer is paying, otherwise a fully paid checkout could
                # become unfulfillable before intake materialization.
                from commerce.checkout_services import available_physical_stock
                physical_available = good.physical_saleable_stock
                available = available_physical_stock(good)
                reserved_for_checkout = max(Decimal("0"), physical_available - available)
                if total_units > available:
                    shortages.append({
                        "name": good.name,
                        "unit": good.unit,
                        "needed": total_units,
                        "have": available,
                        "short": total_units - available,
                        "reserved_for_checkout": reserved_for_checkout,
                        # Reserved website checkout stock is never force-sellable.
                        # The ordinary force option otherwise preserves the
                        # existing configured-shelf workflow.
                        "restricted": (not good.is_physical_store_configured) or reserved_for_checkout > 0,
                    })
            restricted_shortage = any(row.get("restricted") for row in shortages)
            if invalid_products or restricted_shortage or (shortages and not force):
                prices, customer_prices, portions = _direct_sale_prices(sale_channel, saleable_products)
                return render(request, "sales/sale_form.html", {
                    "form": form,
                    "formset": formset,
                    "shortages": shortages,
                    "prices": prices,
                    "selling_portions": portions,
                    "customer_prices": customer_prices,
                    "force_allowed": bool(shortages and not restricted_shortage and not invalid_products),
                })
            with transaction.atomic():
                sale = form.save(commit=False)
                sale.business = request.business
                sale.created_by = request.user
                sale.source = "distribution_order" if sale_channel == "distribution" else "walkin"
                sale.save()
                formset.instance = sale
                items = formset.save(commit=False)
                for item in items:
                    set_product_price(item,
                        sale_channel,
                        sale.customer_master if sale_channel == "distribution" else None,
                    )
                    item.save()
                for obj in formset.deleted_objects:
                    obj.delete()
                for item in sale.items.select_related("finished_good"):
                    good = item.finished_good
                    latest_cost = ProductionCostSnapshot.objects.filter(
                        finished_good=good, production_date__lte=sale.date
                    ).order_by("-production_date", "-id").first()
                    latest_purchase = good.stock_movements.filter(
                        movement_type=StockMovement.FG_PURCHASE,
                        business_date__lte=sale.date,
                        quantity__gt=0,
                    ).order_by("-business_date", "-id").first()
                    if not request.business.uses_production and latest_purchase:
                        item.unit_cost = latest_purchase.unit_value
                    else:
                        item.unit_cost = (
                            latest_cost.unit_cost if latest_cost
                            else latest_purchase.unit_value if latest_purchase
                            else good.est_cost
                        )
                    item.save(update_fields=["unit_cost"])
                    record_finished_good_movement(
                        good,
                        -item.total_units,
                        StockMovement.FG_SALE,
                        note="Wholesale stock release" if sale_channel == "distribution" else "Walk-in sale",
                        affects_stock=True,
                        unit_value=item.unit_cost,
                        on_date=sale.date,
                    )
                    consume_transferred_physical_stock(good, item.total_units)

                if sale.transaction_type == "paid":
                    record_cash(request.business, request.user, date=sale.date, amount=sale.total, transaction_type=FinancialTransaction.INCOME, category="Sales revenue", description=f"Sale #{sale.pk}", payment_method=sale.payment_method, reference=f"SALE-{sale.pk}", account=sale.account)
                audit(request.business, request.user, "create", sale, f"Sale #{sale.pk} recorded", {"transaction_type": sale.transaction_type, "unpaid_reason": sale.unpaid_description})
            messages.success(request, "Sale recorded.")
            return redirect("sales_list")
    else:
        form = SaleForm(initial={"date": ledger.default_entry_date(), "customer": "Walk-in"}, business=request.business)
        formset = SaleItemFormSet(instance=Sale())
    prices, customer_prices, portions = _direct_sale_prices(sale_channel, saleable_products)
    return render(request, "sales/sale_form.html", {
        "form": form,
        "formset": formset,
        "prices": prices,
        "selling_portions": portions,
        "customer_prices": customer_prices,
    })


@login_required
@transaction.atomic
def sale_delete(request, pk):
    obj = get_object_or_404(Sale.objects.select_for_update(), pk=pk)
    if request.method == "POST":
        if obj.market_stock_movements.exists():
            messages.error(request, "A Market Stock release sale cannot be deleted because it has inventory allocation history. Record a Distribution return instead.")
        elif obj.items.filter(distribution_returns__isnull=False).exists():
            messages.error(request, "This Distribution sale has recorded returns and cannot be deleted.")
        else:
            messages.error(request, "Recorded sales cannot be deleted because stock, payments and invoices depend on them. Use the originating order reversal or a stock return to correct posted activity.")
    return redirect("sales_list")

@login_required
def sale_invoice(request, pk):
    sale = get_object_or_404(Sale.objects.prefetch_related("items__finished_good"), pk=pk)
    return sale_invoice_pdf(sale)


def _manual_invoice_allowed(request, permission):
    from accounts.services import user_has_permission
    return user_has_permission(request.user, request.business, 'sales', permission)


def refresh_manual_invoice_customer_prices_for_customer(customer):
    """Refresh reference invoices after a saved customer's prices change."""
    for invoice in ManualInvoice.raw_objects.filter(
        business=customer.business, customer_master=customer,
    ):
        refresh_manual_invoice_customer_prices(invoice)


@login_required
@require_GET
def manual_invoice_list(request):
    if not _manual_invoice_allowed(request, 'view'):
        return render(request, '403.html', status=403)
    invoices = ManualInvoice.objects.filter(business=request.business).prefetch_related('lines')
    try:
        open_invoice = int(request.GET.get('open_invoice') or '')
    except (TypeError, ValueError):
        open_invoice = None
    if open_invoice and not invoices.filter(pk=open_invoice).exists():
        open_invoice = None
    return render(request, 'sales/manual_invoice_list.html', {
        'invoices': Paginator(invoices, 25).get_page(request.GET.get('page')),
        'open_invoice': open_invoice,
    })


@login_required
@require_http_methods(['GET', 'POST'])
def manual_invoice_create(request):
    return _manual_invoice_form(request)


@login_required
@require_http_methods(['GET', 'POST'])
def manual_invoice_edit(request, pk):
    invoice = get_object_or_404(ManualInvoice.objects.filter(business=request.business), pk=pk)
    return _manual_invoice_form(request, invoice=invoice)


def _manual_invoice_form(request, invoice=None):
    if not _manual_invoice_allowed(request, 'edit'):
        return render(request, '403.html', status=403)
    creating = invoice is None
    invoice = invoice or ManualInvoice(business=request.business, created_by=request.user)
    product_options = manual_invoice_product_options(request.business)
    customer_prices = manual_invoice_customer_prices(request.business)
    selected_customer_id = request.POST.get('existing_customer') if request.method == 'POST' else None
    if request.method == 'POST':
        form = ManualInvoiceForm(request.POST, instance=invoice, business=request.business)
        formset = ManualInvoiceLineFormSet(
            request.POST, instance=invoice, prefix='lines',
            form_kwargs={
                'business': request.business, 'product_options': product_options,
                'customer_prices': customer_prices, 'customer_id': selected_customer_id,
            },
        )
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                invoice = form.save(commit=False)
                invoice.business = request.business
                if creating:
                    invoice.created_by = request.user
                invoice.save()
                formset.instance = invoice
                formset.save()
                refresh_manual_invoice_customer_prices(invoice)
            messages.success(request, f'{invoice.reference} has been {"created" if creating else "updated"} and is ready to print.')
            return redirect(f'{reverse("manual_invoice_list")}?open_invoice={invoice.pk}')
    else:
        entry_date = ledger.default_entry_date()
        form = ManualInvoiceForm(
            instance=invoice,
            business=request.business,
            initial={'period_start': entry_date, 'period_end': entry_date} if creating else None,
        )
        formset = ManualInvoiceLineFormSet(
            instance=invoice, prefix='lines',
            form_kwargs={
                'business': request.business, 'product_options': product_options,
                'customer_prices': customer_prices,
            },
        )
    return render(request, 'sales/manual_invoice_form.html', {
        'form': form, 'formset': formset,
        'invoice': invoice, 'creating': creating,
        'manual_invoice_product_options': product_options,
        'manual_invoice_customer_prices': customer_prices,
        'manual_invoice_customers': [
            {'id': customer.pk, 'name': customer.name, 'phone': customer.phone, 'email': customer.email}
            for customer in Customer.objects.filter(business=request.business).order_by('name')
        ],
    })


@login_required
@require_http_methods(['POST'])
def manual_invoice_delete(request, pk):
    if not _manual_invoice_allowed(request, 'edit'):
        return render(request, '403.html', status=403)
    invoice = get_object_or_404(ManualInvoice.objects.filter(business=request.business), pk=pk)
    reference = invoice.reference
    invoice.delete()
    messages.success(request, f'{reference} deleted.')
    return redirect('manual_invoice_list')


@login_required
@require_GET
def manual_invoice_document(request, pk):
    from .activity_documents import manual_invoice_document as document_data, render_document
    if not _manual_invoice_allowed(request, 'view'):
        return render(request, '403.html', status=403)
    invoice = get_object_or_404(
        ManualInvoice.objects.filter(business=request.business).prefetch_related('lines'), pk=pk,
    )
    return render_document(
        request, document_data(invoice), name=invoice.customer_name,
        customer_phone=invoice.customer_phone, customer_email=invoice.customer_email,
        customer_note=invoice.customer_note, start=invoice.period_start, end=invoice.period_end,
        reference=invoice.reference,
    )


@login_required
@require_GET
def customer_activity(request, pk):
    from accounts.services import user_has_permission
    from .customer_activity import customer_activity_context
    if not user_has_permission(request.user,request.business,'sales','view'):
        return render(request,'403.html',status=403)
    customer = get_object_or_404(Customer.objects.filter(business=request.business),pk=pk)
    return render(request,'sales/customer_activity.html',customer_activity_context(request,customer))


@login_required
@require_GET
def customer_activity_invoice(request, pk):
    from accounts.services import user_has_permission
    from .customer_activity import activity_dates, customer_activity_context, customer_sales
    from .activity_documents import render_document, sale_document
    if not user_has_permission(request.user, request.business, 'sales', 'view'):
        return render(request, '403.html', status=403)
    customer = get_object_or_404(Customer.objects.filter(business=request.business), pk=pk)
    dates = activity_dates(request)
    if not dates.is_valid():
        return render(request, 'sales/customer_activity.html', customer_activity_context(request, customer), status=400)
    start, end = dates.cleaned_data['start'], dates.cleaned_data['end']
    include_earlier = request.GET.get('include_outstanding') == '1'
    sales = customer_sales(request.business, customer).filter(date__lte=end)
    if not include_earlier:
        sales = sales.filter(date__gte=start)
    sales = sales.order_by('date', 'pk')
    return render_document(request, sale_document(request.business, sales, start=start, end=end, include_earlier=include_earlier), name=customer.name, customer=customer,
        start=start, end=end, reference=f'C{customer.pk}-{start:%Y%m%d}-{end:%Y%m%d}')
