from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponse
from django.http import JsonResponse
from django.db.models import OuterRef, Prefetch, Q, Subquery, Sum
from django.db.models.functions import TruncDate

from django.views.decorators.http import require_http_methods, require_POST

from .forms import (
    DistributionReturnForm,
    FinishedGoodForm,
    FinishedGoodChannelPriceFormSet,
    BulkPackProfileFormSet,
    IndividualSaleOptionFormSet,
    ProductCompositionItemFormSet,
    ProductPortionProfileForm,
    MarketStockReleaseHeaderForm,
    MarketStockOnlineSaleForm,
    MarketStockPhysicalSaleForm,
    MarketStockReleaseItemFormSet,
    MarketStockTransferForm,
    ProductionMaterialFormSet,
    ProductCategoryForm,
    RawMaterialForm,
    RecipeItemFormSet,
)
from .models import (
    DistributionReturn,
    FinishedGood,
    InventoryLocation,
    MarketStockLot,
    MarketStockMovement,
    OperationalSupplyDispense,
    ProductionMaterial,
    ProductCategory,
    BulkPackProfile,
    IndividualSaleOption,
    ProductCompositionItem,
    ProductPortionProfile,
    RawMaterial,
    RecipeItem,
    StockMovement,
)
from accounts.services import user_has_permission
from core.services import audit
from core import ledger
from core.verticals import vertical_config
from core.pdf_fonts import (
    PDF_BODY_BOLD_FONT,
    PDF_BODY_FONT,
    PDF_DISPLAY_FONT,
    PDF_MONO_MEDIUM_FONT,
)
from .units import unit_catalog_payload, unit_datalist_options
from .services import (
    change_raw_material_measurement,
    default_location,
    reconcile_expired_market_lot,
    record_distribution_return,
    record_raw_material_movement,
    release_market_stock_items,
    sell_market_stock_items,
    transfer_market_stock_to_physical,
    market_stock_availability,
)


def _raw_material_stock_breakdown_markup(material):
    """ReportLab equivalent of the Inventory screen's stock breakdown."""
    from xml.sax.saxutils import escape
    from core.templatetags.core_extras import num

    breakdown = material.stock_breakdown
    whole, remainder = breakdown if breakdown is not None else (0, material.stock)
    purchase_unit = escape(str(material.purchase_unit or ""))
    usage_unit = escape(str(material.usage_unit or ""))
    purchase_label = f"{purchase_unit}{'' if whole == 1 else 's'}"
    return (
        f"<font name='{PDF_MONO_MEDIUM_FONT}'>{whole}</font> "
        f"<font color='#78716C' size='9'><b><i>{purchase_label}</i></b></font>, "
        f"<font name='{PDF_MONO_MEDIUM_FONT}'>{num(remainder)}</font> "
        f"<font color='#78716C' size='9'><b><i>{usage_unit}</i></b></font>"
    )



@login_required
@require_http_methods(['GET', 'POST'])
def product_stock_issue(request, stock_source):
    from .forms import ProductStockIssueForm
    from .models import StockAdjustment
    from .services import issue_product_stock
    if not user_has_permission(request.user, request.business, 'inventory', 'edit'):
        return render(request, '403.html', status=403)
    if stock_source == StockAdjustment.SOURCE_MARKET and not request.business.uses_production:
        return render(request, '403.html', status=403)
    initial = {'date': ledger.default_entry_date(), 'finished_good': request.GET.get('product')}
    form = ProductStockIssueForm(request.POST or None, business=request.business,
        stock_source=stock_source, initial=initial)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            issue_product_stock(business=request.business, good=data['finished_good'], quantity=data['quantity'],
                date=data['date'], stock_source=stock_source, reason=data['reason'], recipient=data['recipient'],
                description=data['description'], user=request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Product issue recorded and stock updated.')
            if stock_source == StockAdjustment.SOURCE_MARKET:
                return redirect(reverse('market_stock') + '?date=' + data['date'].isoformat())
            return redirect(reverse('inventory') + '#finished')
    return render(request, 'inventory/product_stock_issue.html', {'form': form,
        'stock_source_label': dict(StockAdjustment.STOCK_SOURCE_CHOICES)[stock_source],
        'back_url': reverse('market_stock') if stock_source == StockAdjustment.SOURCE_MARKET else reverse('inventory') + '#finished'})


@login_required
def operational_supply_dispense(request):
    from django import forms
    class DispenseForm(forms.ModelForm):
        class Meta:
            model = OperationalSupplyDispense
            fields = ["date", "raw_material", "quantity", "reason", "description", "location"]
            widgets = {"date": forms.DateInput(attrs={"type": "date"})}
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                field.widget.attrs["class"] = "w-full rounded-md border border-[#D9CFB4] bg-white px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8f172d]/30 focus:border-[#8f172d]"
            self.fields["raw_material"].queryset = RawMaterial.objects.filter(
                category=RawMaterial.CATEGORY_OPERATIONAL_SUPPLY
            ).order_by("name")
            self.fields["location"].queryset = InventoryLocation.objects.filter(active=True).order_by("name")
        def clean_quantity(self):
            q = self.cleaned_data["quantity"]
            if q <= 0: raise forms.ValidationError("Quantity must be greater than zero.")
            return q
        def clean_description(self):
            value = self.cleaned_data["description"].strip()
            if not value: raise forms.ValidationError("Describe how or why the supply was dispensed.")
            return value
        def clean_raw_material(self):
            m = self.cleaned_data["raw_material"]
            if m.category != RawMaterial.CATEGORY_OPERATIONAL_SUPPLY:
                raise forms.ValidationError("Only operational supplies can be dispensed here.")
            return m

    form = DispenseForm(request.POST or None, initial={"date": ledger.default_entry_date()})
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            obj = form.save(commit=False)
            obj.business = request.business
            obj.created_by = request.user
            if obj.location_id is None:
                obj.location = default_location(request.business)
            obj.raw_material = RawMaterial.objects.select_for_update().get(pk=obj.raw_material_id, business=request.business)
            if obj.quantity > obj.raw_material.stock and not ledger.is_backlog_scope():
                form.add_error("quantity", f"Only {obj.raw_material.stock} {obj.raw_material.usage_unit} is available.")
            else:
                obj.save()
                record_raw_material_movement(
                    obj.raw_material, -obj.quantity, StockMovement.OPERATIONAL_DISPENSE,
                    note=obj.description, reference=f"DISP-{obj.pk}",
                    location=obj.location, on_date=obj.date,
                )
                audit(request.business, request.user, "create", obj, f"Operational supply {obj.raw_material.name} dispensed", {"quantity": str(obj.quantity), "reason": obj.reason})
                messages.success(request, "Operational supply dispensed and stock updated.")
                return redirect("inventory")
    return render(request, "inventory/operational_supply_dispense.html", {"form": form, "raw_material_units": {str(m.pk): m.usage_unit for m in RawMaterial.objects.filter(category=RawMaterial.CATEGORY_OPERATIONAL_SUPPLY)}})


@login_required
def inventory(request):
    from datetime import date
    from .product_use import product_issues

    issue_totals = dict(product_issues(request.business, date.min, timezone.localdate())
        .order_by().values("finished_good_id").annotate(total=Sum("quantity"))
        .values_list("finished_good_id", "total"))
    finished_goods = FinishedGood.objects.select_related("business", "product_category", "portion_profile")
    if request.business.uses_production:
        finished_goods = finished_goods.prefetch_related(
            "production_batches__reconciliation_out",
            Prefetch("recipe_items", queryset=RecipeItem.objects.select_related("raw_material")),
            Prefetch("production_materials", queryset=ProductionMaterial.objects.select_related("raw_material")),
            "market_stock_lots",
        )
    else:
        # Stock-first businesses display the latest purchase cost per product.
        # Resolve that value with one correlated subquery instead of one stock
        # movement lookup for every FinishedGood rendered in the table.
        latest_purchase_cost = (
            StockMovement.objects.filter(
                finished_good_id=OuterRef("pk"),
                movement_type=StockMovement.FG_PURCHASE,
                quantity__gt=0,
            )
            .order_by("-occurred_at", "-id")
            .values("unit_value")[:1]
        )
        finished_goods = finished_goods.annotate(
            prefetched_latest_purchase_unit_value=Subquery(latest_purchase_cost)
        ).prefetch_related(
            Prefetch("recipe_items", queryset=RecipeItem.objects.select_related("raw_material")),
            Prefetch("production_materials", queryset=ProductionMaterial.objects.select_related("raw_material")),
        )

    finished_goods = list(finished_goods)
    for good in finished_goods:
        good.staff_gifting_quantity = -issue_totals.get(good.pk, Decimal("0"))

    from .sample_setup import available_for
    return render(request, "inventory/inventory.html", {
        "raw_materials": RawMaterial.objects.all(),
        "finished_goods": finished_goods,
        "sample_available": available_for(request.business) is not None,
    })


@login_required
@require_http_methods(["GET", "POST"])
def sample_setup(request):
    """Offer a zero-stock sample recipe to production businesses with no recipes yet."""
    from .sample_setup import SAMPLES, available_for, load_sample
    sample = available_for(request.business)
    if request.method == "POST":
        product = load_sample(request.business, request.user)
        if product is None:
            messages.info(request, "A sample recipe is not available for this business right now.")
        else:
            audit(request.business, request.user, "sample_recipe", product, f"Sample recipe loaded: {product.name}")
            messages.success(request, f"{product.name} added with its ingredients. Open it to see each ingredient's ratio to the base material.")
        return redirect("inventory")
    return render(request, "inventory/sample_setup.html", {"sample": sample, "samples": SAMPLES})


@login_required
def market_stock(request):
    from .distribution_summary import distribution_summaries, customer_directory, customer_labels
    from sales.models import ManualInvoice
    if not user_has_permission(request.user, request.business, "inventory", "view"):
        return render(request, "403.html", status=403)
    today = timezone.localdate()
    lots = list(
        MarketStockLot.objects.select_related(
            "finished_good__portion_profile", "production_batch", "source_sale_item__sale"
        ).prefetch_related("movements")
    )
    active_lots = [lot for lot in lots if lot.active and lot.quantity_available > 0]
    sellable_units = sum(
        (lot.quantity_available for lot in active_lots), Decimal("0")
    )
    expired_units = sum(
        (lot.quantity_available for lot in active_lots if lot.current_expiry_alert), Decimal("0")
    )
    expiring_units = sum(
        (lot.quantity_available for lot in active_lots if lot.current_expiring_alert), Decimal("0")
    )
    damage_value = sum(
        (row.writeoff_value for row in DistributionReturn.objects.filter(condition=DistributionReturn.DAMAGED)),
        Decimal("0"),
    )
    expiry_value = sum(
        (-movement.value for movement in MarketStockMovement.objects.filter(movement_type=MarketStockMovement.EXPIRY)),
        Decimal("0"),
    )
    movements = list(MarketStockMovement.objects.select_related('lot__finished_good', 'customer', 'sale')[:50])
    directory = customer_directory(request.business)
    for movement in movements:
        customer_id = (movement.sale.customer_master_id if movement.sale_id else None) or movement.customer_id
        name = movement.sale.customer if movement.sale_id else movement.customer.name if movement.customer_id else ''
        movement.customer_labels = customer_labels(directory, customer_id, name)['customer_labels']
    return render(request, "inventory/market_stock.html", {
        **distribution_summaries(request, lots=lots, directory=directory),
        "lots": lots,
        "movements": movements,
        "sellable_units": sellable_units,
        "live_product_count": len({lot.finished_good_id for lot in active_lots}),
        "expiring_lot_count": sum(1 for lot in active_lots if lot.current_expiring_alert),
        "expired_lot_count": sum(1 for lot in active_lots if lot.current_expiry_alert),
        "expired_units": expired_units,
        "expiring_units": expiring_units,
        "damage_value": damage_value,
        "expiry_value": expiry_value,
        "today": today,
        "manual_invoice_count": ManualInvoice.objects.filter(business=request.business).count(),
    })


def _market_stock_request_date(request):
    from datetime import date
    raw = request.POST.get("date") if request.method == "POST" else request.GET.get("stock_date")
    try:
        return date.fromisoformat(raw) if raw else ledger.default_entry_date()
    except (TypeError, ValueError):
        return ledger.default_entry_date()


def _market_form_response(request, form, *, title, intro, submit_label, formset=None, edit_sale=None, edit_error=''):
    online = isinstance(form, MarketStockOnlineSaleForm) or bool(edit_sale and edit_sale.source == "online_order")
    physical = isinstance(form, MarketStockPhysicalSaleForm) or bool(edit_sale and edit_sale.source == "walkin")
    on_date = edit_sale.date if edit_sale else _market_stock_request_date(request)
    available_by_product = market_stock_availability(request.business, on_date)
    if edit_sale:
        from .release_corrections import include_original_quantities
        available_by_product = include_original_quantities(available_by_product, edit_sale)
    if not isinstance(form, MarketStockTransferForm):
        from sales.models import CustomerProductPrice
        for good in FinishedGood.objects.filter(business=request.business, pk__in=available_by_product).select_related('portion_profile').prefetch_related('channel_prices'):
            stock = available_by_product[str(good.pk)]
            price = good.selling_price_for('online') if online else good.selling_price_for('physical_store') if physical else good.explicit_selling_price_for('distribution')
            stock['price'] = str(price) if price is not None else None
            stock['customer_prices'] = {}
        if not physical:
            for price in CustomerProductPrice.objects.filter(business=request.business, customer__business=request.business,
                    finished_good_id__in=available_by_product, channel='online' if online else 'distribution'):
                available_by_product[str(price.finished_good_id)]['customer_prices'][str(price.customer_id)] = str(price.price)
    if edit_sale:
        from core.quantities import product_portion
        for item in edit_sale.items.select_related('finished_good__portion_profile'):
            stock = available_by_product.get(str(item.finished_good_id))
            if stock is not None:
                # Show the saved net price in today's displayed selling unit.
                saved_price = str((item.price - item.discount) * product_portion(item.finished_good)[1] / item.price_unit_quantity)
                if edit_sale.customer_master_id:
                    stock['customer_prices'][str(edit_sale.customer_master_id)] = saved_price
                else:
                    stock['price'] = saved_price
    if request.method == "GET" and request.GET.get("availability") == "1":
        return JsonResponse({"products": available_by_product, "date": on_date.isoformat()})
    return render(request, "inventory/market_stock_form.html", {
        "form": form,
        "formset": formset,
        "title": title,
        "intro": intro,
        "submit_label": submit_label,
        "available_by_product": available_by_product,
        "stock_as_of": on_date.isoformat(),
        "edit_sale": edit_sale, "edit_error": edit_error,
        "market_stock_action": "online" if online else "sale" if physical else "transfer" if isinstance(form, MarketStockTransferForm) else "release",
    })


@login_required
def market_stock_release(request):
    form = MarketStockReleaseHeaderForm(
        request.POST or None,
        business=request.business,
        initial={"date": ledger.default_entry_date()},
    )
    formset = MarketStockReleaseItemFormSet(
        request.POST or None, prefix="items", form_kwargs={"business": request.business, "on_date": _market_stock_request_date(request)},
    )
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        try:
            sale = release_market_stock_items(
                business=request.business,
                items=[row.cleaned_data for row in formset if row.cleaned_data and not row.cleaned_data.get("DELETE")],
                customer=form.cleaned_data["customer"],
                date=form.cleaned_data["date"],
                payment_status=form.cleaned_data["payment_status"],
                payment_method=form.cleaned_data["payment_method"],
                account=form.cleaned_data["account"],
                user=request.user,
                note=(form.cleaned_data.get("note") or "").strip(),
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f"Market Stock released to {sale.customer} as Distribution Sale #{sale.pk}.")
            return redirect("market_stock")
    return _market_form_response(
        request,
        form,
        formset=formset,
        title="Release Market Stock",
        intro="Assign sellable Distribution Market Stock to a customer. Oldest-expiring batches are released first and a Distribution sale/receivable is created.",
        submit_label="Release to customer",
    )


@login_required
@require_http_methods(['GET', 'POST'])
def market_stock_release_edit(request, pk):
    from sales.models import Sale
    from core.quantities import product_portion
    from .forms import MarketStockReleaseCorrectionForm
    from .release_corrections import can_correct_release, correct_market_release, release_correction_error
    if not can_correct_release(request.user, request.business):
        return render(request, '403.html', status=403)
    sale = get_object_or_404(Sale.objects.filter(business=request.business), pk=pk)
    error = release_correction_error(sale)
    initial = {}
    for item in sale.items.select_related('finished_good__portion_profile'):
        good = item.finished_good
        row = initial.setdefault(good.pk, {'finished_good': good.pk, 'quantity': Decimal('0')})
        row['quantity'] += item.total_units / product_portion(good)[1]
    for row in initial.values():
        quantity = row['quantity']
        if quantity == quantity.quantize(Decimal('.01')):
            row['quantity'] = quantity.quantize(Decimal('.01'))
    form = MarketStockReleaseCorrectionForm(request.POST or None, business=request.business, sale=sale,
        initial={'date': sale.date, 'customer': sale.customer_master_id, 'customer_name': sale.customer, 'revision': str(sale.updated_at)})
    formset = MarketStockReleaseItemFormSet(request.POST or None, prefix='items', initial=list(initial.values()),
        form_kwargs={'business': request.business, 'on_date': sale.date, 'include_product_ids': list(initial)})
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        try:
            correct_market_release(business=request.business, sale_id=sale.pk,
                items=[row.cleaned_data for row in formset if row.cleaned_data and not row.cleaned_data.get('DELETE')],
                customer=form.cleaned_data.get('customer'), customer_name=form.cleaned_data.get('customer_name', ''), reason=form.cleaned_data['reason'],
                revision=form.cleaned_data['revision'], user=request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f'Release #{sale.pk} corrected. Recorded cash payments were preserved.')
            return redirect(reverse('market_stock') + '?date=' + sale.date.isoformat() + '#distribution-summary')
    return _market_form_response(request, form, formset=formset, edit_sale=sale, edit_error=error,
        title=f"Edit {'customer release' if sale.source == 'distribution_order' else 'Market Stock sale'} #{sale.pk} · {sale.customer}", submit_label='Save correction',
        intro='Correct customer or product quantities with a reason. The release date and recorded cash stay fixed. Existing product prices are retained; a changed customer or newly added product uses its configured channel price. Any changed balance remains available in Finance.')


@login_required
@require_http_methods(['GET', 'POST'])
def market_stock_online_sale(request):
    from .services import sell_market_stock_online
    if not request.business.uses_production or not all(user_has_permission(
            request.user, request.business, module, 'edit') for module in ('inventory', 'sales')):
        return render(request, '403.html', status=403)
    form = MarketStockOnlineSaleForm(request.POST or None, business=request.business,
        initial={'date': ledger.default_entry_date()})
    formset = MarketStockReleaseItemFormSet(request.POST or None, prefix='items',
        form_kwargs={'business': request.business, 'on_date': _market_stock_request_date(request)})
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        try:
            sale = sell_market_stock_online(business=request.business,
                items=[row.cleaned_data for row in formset if row.cleaned_data and not row.cleaned_data.get('DELETE')],
                date=form.cleaned_data['date'], customer=form.cleaned_data['customer'],
                customer_name=form.cleaned_data['customer_name'], payment_status=form.cleaned_data['payment_status'],
                payment_method=form.cleaned_data['payment_method'], account=form.cleaned_data['account'],
                user=request.user, note=form.cleaned_data['note'])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f'Online sale #{sale.pk} recorded from Market Stock.')
            return redirect(reverse('market_stock') + '?date=' + sale.date.isoformat())
    return _market_form_response(request, form, formset=formset, title='Sell online from Market Stock',
        intro='Sell available Market Stock to an Online customer using Online prices per selling unit. Earliest-expiring batches are used first. Unpaid balances can be collected later in Finance.',
        submit_label='Record Online sale')


@login_required
def market_stock_sell(request):
    if not request.business.uses_production or not all(user_has_permission(request.user, request.business, module, "edit") for module in ("inventory", "sales")):
        return render(request, "403.html", status=403)
    form = MarketStockPhysicalSaleForm(request.POST or None, business=request.business,
        initial={"date": ledger.default_entry_date(), "payment_method": "Cash"})
    formset = MarketStockReleaseItemFormSet(request.POST or None, prefix="items",
        form_kwargs={"business": request.business, "on_date": _market_stock_request_date(request)})
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        try:
            sale = sell_market_stock_items(business=request.business,
                items=[row.cleaned_data for row in formset if row.cleaned_data and not row.cleaned_data.get("DELETE")],
                date=form.cleaned_data["date"], payment_method=form.cleaned_data["payment_method"],
                account=form.cleaned_data["account"], user=request.user,
                customer_name=form.cleaned_data["customer"], note=form.cleaned_data["note"])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f"Physical Store sale #{sale.pk} recorded from Market Stock.")
            return redirect("market_stock")
    return _market_form_response(request, form, formset=formset, title="Sell from Market Stock",
        intro="Record a paid Physical Store sale directly from Market Stock. Earliest-expiring sellable batches are used first; shelf stock is unchanged.",
        submit_label="Record Physical Store sale")


@login_required
def market_stock_transfer(request):
    form = MarketStockTransferForm(
        request.POST or None,
        business=request.business,
        initial={"date": ledger.default_entry_date()},
    )
    if request.method == "POST" and form.is_valid():
        try:
            good = transfer_market_stock_to_physical(
                business=request.business,
                good=form.cleaned_data["finished_good"],
                quantity=form.cleaned_data["quantity"],
                date=form.cleaned_data["date"],
                user=request.user,
                reason=form.cleaned_data["reason"].strip(),
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f"Market Stock transferred to {request.business.name}'s {good.name} shelf balance.")
            return redirect("market_stock")
    return _market_form_response(
        request,
        form,
        title="Transfer Market Stock to Physical Store",
        intro="Move unsold Distribution stock to the shelf. This explicitly permits a normally non-shelf product to be sold only up to the transferred balance.",
        submit_label="Transfer to Physical Store",
    )


@login_required
def distribution_return(request):
    form = DistributionReturnForm(
        request.POST or None,
        business=request.business,
        initial={"date": ledger.default_entry_date()},
    )
    if request.method == "POST" and form.is_valid():
        try:
            returned = record_distribution_return(
                business=request.business,
                sale_item=form.cleaned_data["sale_item"],
                quantity=form.cleaned_data["quantity"],
                date=form.cleaned_data["date"],
                condition=form.cleaned_data["condition"],
                reason=form.cleaned_data["reason"].strip(),
                user=request.user,
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            destination = "Market Stock" if returned.market_lot_id else "damage/write-off analysis"
            messages.success(request, f"Distribution return recorded to {destination}.")
            return redirect("market_stock")
    return _market_form_response(
        request,
        form,
        title="Record Distribution Return",
        intro="Return unsold saleable goods to Market Stock for redistribution, or classify damaged goods as unsellable at their frozen unit cost.",
        submit_label="Record return",
    )


@login_required
@require_POST
def market_stock_expire(request, pk):
    lot = get_object_or_404(MarketStockLot, pk=pk)
    reason = (request.POST.get("reason") or "Shelf life elapsed").strip()
    try:
        quantity = reconcile_expired_market_lot(
            business=request.business,
            lot=lot,
            date=timezone.localdate(),
            user=request.user,
            reason=reason,
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"{quantity:.2f} {lot.finished_good.unit} reconciled as expired and unsellable.")
    return redirect("market_stock")


@login_required
def raw_material_inventory_pdf(request):
    """Shareable procurement snapshot of current raw-material stock.

    Status uses the same model properties as the Inventory screen:
    low = stock <= reorder level; warning = <= 1.5x reorder level;
    sufficient = above the warning band.
    """
    from io import BytesIO
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    materials = list(RawMaterial.objects.all().order_by("name"))
    business = request.business
    background = colors.HexColor(business.background_color or "#4D1C25")
    background_text = colors.HexColor(business.background_text_color)
    accent = colors.HexColor(business.accent_color or "#8F172D")
    accent_text = colors.HexColor(business.button_text_color)
    paper = landscape(A4)
    buffer = BytesIO()
    response = HttpResponse(content_type="application/pdf")
    safe_name = "".join(ch if ch.isalnum() else "_" for ch in business.name).strip("_") or "business"
    response["Content-Disposition"] = f'attachment; filename="{safe_name}_raw_material_stock.pdf"'

    doc = SimpleDocTemplate(
        buffer, pagesize=paper, rightMargin=13 * mm, leftMargin=13 * mm,
        topMargin=13 * mm, bottomMargin=13 * mm,
        title=f"{business.name} - Raw Material Stock",
        author=business.name,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("StockTitle", parent=styles["Title"], fontName=PDF_DISPLAY_FONT, fontSize=22, leading=25, textColor=background_text, spaceAfter=2)
    subtitle_style = ParagraphStyle("StockSubtitle", parent=styles["Normal"], fontName=PDF_BODY_BOLD_FONT, fontSize=11, leading=14, textColor=background_text)
    section_style = ParagraphStyle("StockSection", parent=styles["Heading2"], fontName=PDF_DISPLAY_FONT, fontSize=14, leading=17, textColor=accent)
    small = ParagraphStyle("StockSmall", parent=styles["Normal"], fontName=PDF_BODY_FONT, fontSize=9, leading=12, textColor=colors.HexColor("#57534E"))
    small_right = ParagraphStyle("StockSmallRight", parent=small, alignment=TA_RIGHT)
    cell = ParagraphStyle("StockCell", parent=styles["Normal"], fontName=PDF_BODY_FONT, fontSize=9.5, leading=12, textColor=colors.HexColor("#292524"))
    cell_bold = ParagraphStyle("StockCellBold", parent=cell, fontName=PDF_BODY_BOLD_FONT, fontSize=10)
    header_cell = ParagraphStyle("StockHeaderCell", parent=cell_bold, textColor=accent_text)

    low_count = sum(1 for m in materials if m.is_low)
    warning_count = sum(1 for m in materials if (not m.is_low and m.is_warning))
    sufficient_count = len(materials) - low_count - warning_count

    header = Table([[Paragraph(escape(str(business.name)), title_style)], [Paragraph("Raw Material Inventory - Procurement Stock Snapshot", subtitle_style)]], colWidths=[paper[0] - 26 * mm])
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), background),
        ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (-1, 0), 10), ("BOTTOMPADDING", (0, 0), (-1, 0), 0),
        ("TOPPADDING", (0, 1), (-1, 1), 2), ("BOTTOMPADDING", (0, 1), (-1, 1), 10),
    ]))

    summary_data = [[
        Paragraph(f"<b>{len(materials)}</b><br/><font size=9>Total materials</font>", cell),
        Paragraph(f"<b>{sufficient_count}</b><br/><font size=9>Sufficient</font>", cell),
        Paragraph(f"<b>{warning_count}</b><br/><font size=9>Warning</font>", cell),
        Paragraph(f"<b>{low_count}</b><br/><font size=9>Low / reorder</font>", cell),
        Paragraph(f"Generated: {timezone.localtime().strftime('%d %b %Y, %H:%M')}", small_right),
    ]]
    summary = Table(summary_data, colWidths=[35*mm, 35*mm, 35*mm, 35*mm, paper[0]-26*mm-140*mm])
    summary.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,-1), colors.HexColor("#FFFDF8")),
        ("BOX", (0,0), (-1,-1), 0.5, colors.HexColor("#E7DFCC")),
        ("INNERGRID", (0,0), (-1,-1), 0.25, colors.HexColor("#E7DFCC")),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 8), ("RIGHTPADDING", (0,0), (-1,-1), 8),
        ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7),
    ]))

    table_data = [[
        Paragraph("Material", header_cell), Paragraph("Category", header_cell),
        Paragraph("Current stock", header_cell), Paragraph("Reorder threshold", header_cell),
        Paragraph("Status", header_cell),
    ]]
    row_statuses = []
    for m in materials:
        factor = m.total_conversion_factor or Decimal("1")
        purchase_unit = m.purchase_unit or m.usage_unit
        reorder_purchase = (m.reorder_level / factor) if factor else m.reorder_level
        if m.is_low:
            status = "LOW"
            bg = colors.HexColor("#FEE2E2")
            fg = colors.HexColor("#B91C1C")
        elif m.is_warning:
            status = "WARNING"
            bg = colors.HexColor("#FEF3C7")
            fg = colors.HexColor("#92400E")
        else:
            status = "SUFFICIENT"
            bg = colors.HexColor("#DCFCE7")
            fg = colors.HexColor("#166534")
        safe_purchase_unit = escape(str(purchase_unit))
        safe_usage_unit = escape(str(m.usage_unit))
        current = _raw_material_stock_breakdown_markup(m)
        threshold = f"{reorder_purchase:.3f} {safe_purchase_unit}"
        if purchase_unit != m.usage_unit or factor != 1:
            threshold += f"<br/><font size=9 color='#78716C'><b>{m.reorder_level:.2f} {safe_usage_unit} total</b></font>"
        table_data.append([
            Paragraph(escape(str(m.name)), cell_bold),
            Paragraph(escape(str(m.get_category_display())), cell),
            Paragraph(current, cell),
            Paragraph(threshold, cell),
            Paragraph(f"<b>{status}</b>", ParagraphStyle(f"status{len(table_data)}", parent=cell, textColor=fg)),
        ])
        row_statuses.append(bg)

    stock_table = Table(table_data, repeatRows=1, colWidths=[65*mm, 46*mm, 55*mm, 55*mm, 35*mm])
    ts = [
        ("BACKGROUND", (0,0), (-1,0), accent),
        ("TEXTCOLOR", (0,0), (-1,0), accent_text),
        ("GRID", (0,0), (-1,-1), 0.35, colors.HexColor("#DED6C5")),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 6), ("RIGHTPADDING", (0,0), (-1,-1), 6),
        ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6),
    ]
    for idx, bg in enumerate(row_statuses, start=1):
        ts.append(("BACKGROUND", (0,idx), (-1,idx), bg))
    stock_table.setStyle(TableStyle(ts))

    legend = Table([[
        Paragraph("<b>Green - Sufficient</b>: stock is above 1.5x reorder threshold", small),
        Paragraph("<b>Amber - Warning</b>: stock is above reorder threshold but at/below 1.5x", small),
        Paragraph("<b>Red - Low</b>: stock is at/below reorder threshold", small),
    ]], colWidths=[(paper[0]-26*mm)/3]*3)
    legend.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (0,0), colors.HexColor("#F0FDF4")),
        ("BACKGROUND", (1,0), (1,0), colors.HexColor("#FFFBEB")),
        ("BACKGROUND", (2,0), (2,0), colors.HexColor("#FEF2F2")),
        ("BOX", (0,0), (-1,-1), 0.4, colors.HexColor("#E7DFCC")),
        ("INNERGRID", (0,0), (-1,-1), 0.3, colors.HexColor("#E7DFCC")),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 7), ("RIGHTPADDING", (0,0), (-1,-1), 7),
        ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6),
    ]))

    story = [header, Spacer(1, 6*mm), summary, Spacer(1, 5*mm), Paragraph("Current stock against reorder thresholds", section_style), Spacer(1, 2*mm)]
    if materials:
        story.append(stock_table)
    else:
        story.append(Paragraph("No raw materials are available yet.", cell))
    story += [Spacer(1, 5*mm), legend]
    doc.build(story)
    response.write(buffer.getvalue())
    buffer.close()
    return response


@login_required
def raw_material_form(request, pk=None):
    obj = get_object_or_404(RawMaterial, pk=pk) if pk else None
    if request.method == "POST":
        form = RawMaterialForm(request.POST, instance=obj, business=request.business)
        if form.is_valid():
            if obj is not None and getattr(form, "measurement_definition_changed", False):
                m, _change = change_raw_material_measurement(
                    business=request.business,
                    material=obj,
                    new_measurement={
                        "purchase_unit": form.cleaned_data.get("purchase_unit"),
                        "package_qty": form.cleaned_data.get("package_qty"),
                        "package_unit": form.cleaned_data.get("package_unit"),
                        "usage_unit": form.cleaned_data.get("usage_unit"),
                        "usage_conversion_factor": form.cleaned_data.get("usage_conversion_factor"),
                        "output_grams_per_usage_unit": form.cleaned_data.get("output_grams_per_usage_unit"),
                    },
                    conversion_ratio=form.cleaned_data.get("usage_unit_change_factor") or Decimal("1"),
                    reason=form.cleaned_data.get("measurement_change_reason", ""),
                    actor=request.user,
                )
                # Keep ordinary descriptive edits, while stock/cost/reorder are
                # intentionally preserved by the controlled conversion service.
                m.name = form.cleaned_data["name"]
                m.category = form.cleaned_data["category"]
                m.save(update_fields=["name", "category", "updated_at"])
                messages.success(request, "Material measurement basis converted safely and the change was added to the audit trail.")
            else:
                m = form.save(commit=False)
                m.business = request.business
                if obj is None:
                    m.created_by = request.user
                m.save()
                item_label = "Raw material" if request.business.uses_production else "Supporting supply"
                audit(request.business, request.user, "create" if obj is None else "update", m, f"{item_label} {m.name} saved")
                messages.success(request, f"{item_label} saved.")
            return redirect("raw_material_add" if "save_add_new" in request.POST else "inventory")
    else:
        form = RawMaterialForm(instance=obj, business=request.business)
    return render(
        request,
        "inventory/rawmaterial_form.html",
        {
            "form": form,
            "obj": obj,
            "raw_material_unit_options": unit_datalist_options(),
            "raw_material_unit_catalog": unit_catalog_payload(),
        },
    )


@login_required
def raw_material_delete(request, pk):
    obj = get_object_or_404(RawMaterial, pk=pk)
    if request.method == "POST":
        obj.delete()
        messages.success(request, "Removed.")
    return redirect("inventory")


@login_required
def product_category_list(request):
    form = ProductCategoryForm(request.POST or None, business=request.business)
    if request.method == "POST" and form.is_valid():
        category = form.save(commit=False)
        category.business = request.business
        category.created_by = request.user
        category.save()
        audit(request.business, request.user, "create", category, f"Product category {category.name} created")
        messages.success(request, "Product category added.")
        return redirect("product_categories")
    return render(request, "inventory/product_categories.html", {
        "categories": ProductCategory.objects.filter(business=request.business).prefetch_related("products"),
        "form": form,
    })


@login_required
def product_category_edit(request, pk):
    category = get_object_or_404(ProductCategory, pk=pk)
    form = ProductCategoryForm(request.POST or None, instance=category, business=request.business)
    if request.method == "POST" and form.is_valid():
        category = form.save()
        audit(request.business, request.user, "update", category, f"Product category {category.name} updated")
        messages.success(request, "Product category updated.")
        return redirect("product_categories")
    return render(request, "inventory/product_category_form.html", {"form": form, "category": category})


@login_required
@require_POST
def product_category_toggle(request, pk):
    category = get_object_or_404(ProductCategory, pk=pk)
    category.active = not category.active
    category.save(update_fields=["active", "updated_at"])
    audit(request.business, request.user, "update", category, f"Product category {category.name} {'enabled' if category.active else 'disabled'}")
    messages.success(request, f"{category.name} {'enabled' if category.active else 'disabled'}.")
    return redirect("product_categories")


@login_required
def finished_good_form(request, pk=None):
    obj = get_object_or_404(FinishedGood, pk=pk) if pk else None
    uses_production = request.business.uses_production

    # The product form renders the same material/product selectors across
    # several inline formsets. On GET, load each tenant-owned option table once
    # and reuse labels; bound POST forms keep their ModelChoice querysets for
    # authoritative validation.
    raw_option_rows = None
    good_option_rows = None
    ingredient_choices = None
    production_material_choices = None
    all_raw_choices = None
    composition_good_choices = None
    if request.method != "POST":
        raw_option_rows = list(
            RawMaterial.objects.only("id", "name", "category", "usage_unit", "output_grams_per_usage_unit")
            .order_by("category", "name")
        )
        good_option_rows = list(
            FinishedGood.objects.only("id", "name", "unit").order_by("name")
        )
        ingredient_choices = [
            (str(row.pk), row.name) for row in sorted(raw_option_rows, key=lambda item: item.name.casefold())
            if row.category == RawMaterial.CATEGORY_INGREDIENT
        ]
        production_material_choices = [
            (str(row.pk), row.name) for row in sorted(raw_option_rows, key=lambda item: item.name.casefold())
            if row.category in {RawMaterial.CATEGORY_PACKAGING, RawMaterial.CATEGORY_PRODUCTION_SUPPLY}
        ]
        all_raw_choices = [(str(row.pk), row.name) for row in raw_option_rows]
        composition_good_choices = [
            (str(row.pk), row.name) for row in good_option_rows
            if not obj or row.pk != obj.pk
        ]

    existing_portion = None
    if obj:
        existing_portion = ProductPortionProfile.raw_objects.filter(
            business=request.business, finished_good=obj
        ).first()

    def profile_choices_from_submission():
        choices = [("standard", "Standard portion")]
        seen = {"standard"}
        if obj:
            for pack in BulkPackProfile.raw_objects.filter(
                business=request.business, finished_good=obj
            ).order_by("sort_order", "name", "id"):
                key = pack.profile_key
                if key not in seen:
                    choices.append((key, f"Bulk · {pack.name}"))
                    seen.add(key)
        if request.method == "POST":
            try:
                total = int(request.POST.get("bulk_packs-TOTAL_FORMS") or 0)
            except (TypeError, ValueError):
                total = 0
            for index in range(total):
                if request.POST.get(f"bulk_packs-{index}-DELETE"):
                    continue
                key = (request.POST.get(f"bulk_packs-{index}-profile_key") or "").strip()
                name = (request.POST.get(f"bulk_packs-{index}-name") or "").strip() or "New bulk pack"
                if key.startswith("bulk:") and key not in seen:
                    choices.append((key, f"Bulk · {name}"))
                    seen.add(key)
        return choices

    portion_instance = existing_portion or ProductPortionProfile(
        business=request.business,
        finished_good=obj if obj else None,
        created_by=request.user,
    )
    profile_choices = profile_choices_from_submission()

    if request.method == "POST":
        form = FinishedGoodForm(
            request.POST, instance=obj, business=request.business, ingredient_choices=ingredient_choices
        )
        selected_source = (
            request.POST.get("source_type")
            or getattr(obj, "source_type", FinishedGood.SOURCE_MADE_IN_HOUSE)
        )
        show_production_fields = uses_production and selected_source != FinishedGood.SOURCE_PURCHASED_FOR_RESALE
        parent_instance = obj if obj else FinishedGood()
        formset = RecipeItemFormSet(
            request.POST, instance=parent_instance, prefix="recipe_items",
            form_kwargs={"raw_material_choices": ingredient_choices},
        ) if uses_production else None
        production_formset = ProductionMaterialFormSet(
            request.POST, instance=parent_instance, prefix="production_materials",
            form_kwargs={"raw_material_choices": production_material_choices},
        ) if uses_production else None
        channel_price_formset = FinishedGoodChannelPriceFormSet(
            request.POST, instance=parent_instance, prefix="channel_prices",
            form_kwargs={"business": request.business},
        )
        portion_form = ProductPortionProfileForm(
            request.POST, instance=portion_instance, prefix="portion", business=request.business
        )
        bulk_pack_formset = BulkPackProfileFormSet(
            request.POST, instance=parent_instance, prefix="bulk_packs",
            form_kwargs={"business": request.business},
        )
        individual_option_formset = IndividualSaleOptionFormSet(
            request.POST, instance=parent_instance, prefix="individual_options",
            form_kwargs={"business": request.business},
        )
        composition_formset = ProductCompositionItemFormSet(
            request.POST, instance=parent_instance, prefix="composition_items",
            form_kwargs={
                "business": request.business,
                "parent_good": obj,
                "profile_choices": profile_choices,
                "finished_good_choices": composition_good_choices,
                "raw_material_choices": all_raw_choices,
            },
        ) if uses_production else None

        production_forms_valid = not show_production_fields or (formset.is_valid() and production_formset.is_valid())
        form_valid = form.is_valid()
        portion_valid = portion_form.is_valid()
        bulk_valid = bulk_pack_formset.is_valid()
        individual_options_valid = individual_option_formset.is_valid()
        composition_valid = composition_formset.is_valid() if composition_formset is not None else True

        if form_valid and production_forms_valid and show_production_fields:
            base_material = form.cleaned_data.get("base_material")
            if base_material is not None:
                recipe_material_ids = {
                    row.cleaned_data["raw_material"].pk
                    for row in formset.forms
                    if getattr(row, "cleaned_data", None)
                    and not row.cleaned_data.get("DELETE")
                    and row.cleaned_data.get("raw_material")
                    and (row.cleaned_data.get("qty_per_batch") or Decimal("0")) > 0
                }
                if base_material.pk not in recipe_material_ids:
                    form.add_error("base_material", "Choose a material that is included in the recipe with a quantity greater than zero.")
                    form_valid = False

        # Composition rows are allowed to target the standard portion or a
        # bulk pack submitted in this same form. Validate those stable keys
        # before anything is written.
        submitted_profile_keys = {"standard"}
        if bulk_valid:
            for bulk_form in bulk_pack_formset.forms:
                cleaned = getattr(bulk_form, "cleaned_data", None) or {}
                if cleaned.get("DELETE"):
                    continue
                key = (cleaned.get("profile_key") or "").strip()
                name = (cleaned.get("name") or "").strip()
                if key and name:
                    submitted_profile_keys.add(key)
        if composition_valid and composition_formset is not None:
            for component_form in composition_formset.forms:
                cleaned = getattr(component_form, "cleaned_data", None) or {}
                if cleaned.get("DELETE") or not cleaned:
                    continue
                key = (cleaned.get("profile_key") or "").strip()
                if key not in submitted_profile_keys:
                    component_form.add_error("profile_key", "Choose a standard portion or a bulk pack that is being saved with this product.")
                    composition_valid = False

        if form_valid and production_forms_valid and channel_price_formset.is_valid() and portion_valid and bulk_valid and individual_options_valid and composition_valid:
            with transaction.atomic():
                good = form.save(commit=False)
                good.business = request.business
                if obj is None:
                    good.created_by = request.user
                good.save()

                if show_production_fields:
                    formset.instance = good
                    production_formset.instance = good
                    formset.save()
                    production_formset.save()

                channel_price_formset.instance = good
                channel_price_formset.save()

                portion = portion_form.save(commit=False)
                portion.business = request.business
                portion.finished_good = good
                if not portion.pk:
                    portion.created_by = request.user
                portion.save()

                # Individual/plain selling options reuse this FinishedGood's
                # existing stock/recipe. Save them tenant-scoped; no duplicate
                # stock or production record is created.
                individual_option_formset.instance = good
                for option_form in individual_option_formset.forms:
                    cleaned = getattr(option_form, "cleaned_data", None) or {}
                    if cleaned.get("DELETE"):
                        if option_form.instance.pk:
                            option_form.instance.delete()
                        continue
                    if not (cleaned.get("name") or "").strip():
                        continue
                    option = option_form.save(commit=False)
                    option.business = request.business
                    option.finished_good = good
                    if not option.pk:
                        option.created_by = request.user
                    option.save()

                # Save bulk pack formset manually because BulkPackProfile is a
                # BusinessOwnedModel and the tenant is never trusted from POST.
                bulk_pack_formset.instance = good
                for bulk_form in bulk_pack_formset.forms:
                    cleaned = getattr(bulk_form, "cleaned_data", None) or {}
                    if cleaned.get("DELETE"):
                        # ``deleted_objects`` is populated only after a model
                        # formset save cycle.  These tenant-owned rows are saved
                        # manually, so delete the validated existing instance
                        # directly instead of consulting that late-bound list.
                        if bulk_form.instance.pk:
                            bulk_form.instance.delete()
                        continue
                    if not (cleaned.get("name") or "").strip():
                        continue
                    pack = bulk_form.save(commit=False)
                    pack.business = request.business
                    pack.finished_good = good
                    if not pack.pk:
                        from uuid import UUID
                        key = (cleaned.get("profile_key") or "").strip()
                        if key.startswith("bulk:"):
                            try:
                                pack.public_id = UUID(key.split(":", 1)[1])
                            except (TypeError, ValueError):
                                pass
                        pack.created_by = request.user
                    pack.save()

                if composition_formset is not None:
                    composition_formset.instance = good
                    composition_formset.save()

                audit(request.business, request.user, "create" if obj is None else "update", good, f"Finished good {good.name} saved")
            messages.success(
                request,
                "Product, selling portions, individual options and bulk packs saved."
                if uses_production
                else "Stock product and selling options saved.",
            )
            return redirect("finished_good_add" if "save_add_new" in request.POST else "inventory")
    else:
        form = FinishedGoodForm(
            instance=obj, business=request.business, ingredient_choices=ingredient_choices
        )
        selected_source = getattr(obj, "source_type", FinishedGood.SOURCE_MADE_IN_HOUSE)
        show_production_fields = uses_production and selected_source != FinishedGood.SOURCE_PURCHASED_FOR_RESALE
        formset = RecipeItemFormSet(
            instance=obj, prefix="recipe_items",
            form_kwargs={"raw_material_choices": ingredient_choices},
        ) if uses_production else None
        production_formset = ProductionMaterialFormSet(
            instance=obj, prefix="production_materials",
            form_kwargs={"raw_material_choices": production_material_choices},
        ) if uses_production else None
        channel_price_formset = FinishedGoodChannelPriceFormSet(
            instance=obj, prefix="channel_prices", form_kwargs={"business": request.business}
        )
        portion_form = ProductPortionProfileForm(
            instance=portion_instance, prefix="portion", business=request.business
        )
        bulk_pack_formset = BulkPackProfileFormSet(
            instance=obj, prefix="bulk_packs", form_kwargs={"business": request.business}
        )
        individual_option_formset = IndividualSaleOptionFormSet(
            instance=obj, prefix="individual_options", form_kwargs={"business": request.business}
        )
        composition_formset = ProductCompositionItemFormSet(
            instance=obj, prefix="composition_items",
            form_kwargs={
                "business": request.business,
                "parent_good": obj,
                "profile_choices": profile_choices,
                "finished_good_choices": composition_good_choices,
                "raw_material_choices": all_raw_choices,
            },
        ) if uses_production else None

    if raw_option_rows is None:
        raw_option_rows = list(RawMaterial.objects.only("id", "usage_unit", "output_grams_per_usage_unit"))
    if good_option_rows is None:
        good_option_rows = list(
            FinishedGood.objects.only("id", "unit")
        )
    raw_material_units = {str(material.pk): material.usage_unit for material in raw_option_rows}
    raw_material_output_yields = {
        str(material.pk): str(material.output_grams_per_usage_unit or 0)
        for material in raw_option_rows
    }
    finished_good_units = {str(good.pk): good.unit for good in good_option_rows}
    return render(request, "inventory/finishedgood_form.html", {
        "form": form,
        "formset": formset,
        "production_formset": production_formset,
        "channel_price_formset": channel_price_formset,
        "portion_form": portion_form,
        "bulk_pack_formset": bulk_pack_formset,
        "individual_option_formset": individual_option_formset,
        "composition_formset": composition_formset,
        "obj": obj,
        "raw_material_units": raw_material_units,
        "raw_material_output_yields": raw_material_output_yields,
        "finished_good_units": finished_good_units,
        "profile_choices": profile_choices,
        "show_production_fields": show_production_fields,
        "bulk_channel_label": vertical_config(request.business).get("commerce_channels", {}).get("distribution", "Bulk / Distribution"),
    })


@login_required
@require_POST
def finished_good_delete(request, pk):
    obj = get_object_or_404(FinishedGood, pk=pk, business=request.business)
    if obj.variants.exists():
        messages.error(request, "This product has linked variants. Reassign or remove those variant links before deleting it.")
    else:
        try:
            obj.delete()
        except ProtectedError:
            messages.error(
                request,
                "This product is linked to production, sales, or other historical records, so it was kept to preserve that history. Unpublish its storefront listing if you want to stop new online orders.",
            )
        else:
            messages.success(request, "Product removed.")
    return redirect("inventory")


@login_required
def stock_history(request, kind, pk):
    from procurement.models import PurchaseOrderItem

    if kind == "raw":
        item = get_object_or_404(
            RawMaterial,
            pk=pk,
            business=request.business,
        )
        movements = item.stock_movements.all()
        factor = item.total_conversion_factor or Decimal("1")
        purchase_unit = item.purchase_unit or item.usage_unit
        usage_unit = item.usage_unit
        name = item.name

        # Raw materials do not have production.
        is_finished_good = False
        total_produced = None
        total_delivered = None

    elif kind == "finished":
        item = get_object_or_404(
            FinishedGood,
            pk=pk,
            business=request.business,
        )
        movements = item.stock_movements.all()
        factor = Decimal("1")
        purchase_unit = item.unit
        usage_unit = item.unit
        name = item.name

        is_finished_good = True
        total_produced = item.total_produced
        total_delivered = item.total_delivered_to_customers

    else:
        return JsonResponse(
            {"error": "Invalid stock history type."},
            status=400,
        )

    period_start = request.GET.get('start')
    period_end = request.GET.get('end')
    if period_start or period_end:
        from sales.customer_activity import ActivityDates
        period = ActivityDates({'start': period_start, 'end': period_end})
        if not period.is_valid():
            return JsonResponse({'error': 'Choose a valid start and end date.'}, status=400)
        period_start, period_end = period.cleaned_data['start'], period.cleaned_data['end']
        movements = movements.filter(occurred_at__date__range=(period_start, period_end))

    days = (
        movements
        .values("occurred_at__date")
        .annotate(
            inflow=Sum(
                "quantity",
                filter=Q(
                    affects_stock=True,
                    quantity__gt=0,
                ),
            ),
            outflow=Sum(
                "quantity",
                filter=Q(
                    affects_stock=True,
                    quantity__lt=0,
                ),
            ),
        )
    )

    # Only finished goods get production data.
    if is_finished_good:
        days = days.annotate(
            production=Sum(
                "quantity",
                filter=Q(
                    movement_type=StockMovement.FG_PRODUCTION,
                ),
            ),
            customer_production=Sum(
                "quantity",
                filter=Q(
                    movement_type=StockMovement.FG_PRODUCTION,
                    affects_stock=False,
                ),
            ),
        )
    else:
        days = days.annotate(
            production=Sum(
                "quantity",
                filter=Q(pk__isnull=True),
            ),
            customer_production=Sum(
                "quantity",
                filter=Q(pk__isnull=True),
            ),
        )

    days = days.order_by("occurred_at__date")

    data = []
    previous_closing = None

    for day in days:
        date = day["occurred_at__date"]

        day_movements = movements.filter(
            occurred_at__date=date,
            affects_stock=True,
        ).order_by("occurred_at")

        first_movement = day_movements.first()
        last_movement = day_movements.last()

        if first_movement:
            opening = first_movement.balance_after - first_movement.quantity
            closing = last_movement.balance_after
            previous_closing = closing
        else:
            # Production/customer-order movements that do not affect
            # physical stock do not change opening or closing stock.
            opening = (
                previous_closing
                if previous_closing is not None
                else item.stock
            )
            closing = opening

        row = {
            "date": date.isoformat(),
            "opening": str(opening),
            "inflow": str(day["inflow"] or Decimal("0")),
            "outflow": str(day["outflow"] or Decimal("0")),
            "closing": str(closing),
            "closing_purchase_units": str(
                (closing / factor).quantize(Decimal("0.01"))
            ),
        }

        if is_finished_good:
            row["production"] = str(
                day["production"] or Decimal("0")
            )
            row["customer_production"] = str(
                day["customer_production"] or Decimal("0")
            )

        data.append(row)

    materials = []
    labels = vertical_config(request.business)
    base_material_info, recipe_warnings, material_links = None, [], {"used_in": [], "base_for": []}
    if is_finished_good:
        from .recipe_ratios import product_relations
        recipe_lines = list(item.recipe_items.select_related("raw_material").order_by("raw_material__name"))
        relations = product_relations(item, recipe_lines)
        relation_by_material = {row["material_id"]: row for row in relations["rows"]}
        if relations["base"]:
            base_material_info = {"name": relations["base"]["name"], "text": relations["base"]["text"]}
        recipe_warnings = relations["warnings"]
        for recipe in recipe_lines:
            relation = relation_by_material.get(recipe.raw_material_id, {})
            materials.append({
                "name": recipe.raw_material.name,
                "category": f"{labels['recipe_label']} {labels['recipe_item_label'].lower()}",
                "qty_per_batch": str(recipe.qty_per_batch),
                "usage_unit": recipe.raw_material.usage_unit,
                "flexible": recipe.flexible_usage,
                "is_base": relation.get("is_base", False),
                "relation": relation.get("relation", ""),
                "per_unit_text": relation.get("per_unit_text", ""),
                "percent_text": relation.get("percent_text", ""),
            })
        for production_input in item.production_materials.select_related("raw_material").order_by("raw_material__name"):
            materials.append({
                "name": production_input.raw_material.name,
                "category": production_input.raw_material.get_category_display(),
                "qty_per_batch": str(production_input.qty_per_batch),
                "usage_unit": production_input.raw_material.usage_unit,
                "flexible": False,
            })

    if not is_finished_good:
        from .recipe_ratios import material_relations
        links = material_relations(item)
        material_links = {
            "base_for": links["base_for"],
            "used_in": [
                {"product": e["product"], "qty_text": e["qty_text"], "is_base": e["is_base"],
                 "relation": e["relation"], "percent_text": e["percent_text"]}
                for e in links["used_in"]
            ],
        }

    purchase_filter = {"raw_material": item} if kind == "raw" else {"finished_good": item}
    arrival_lines = PurchaseOrderItem.objects.filter(
        purchase_order__business=request.business, purchase_order__status="received", **purchase_filter,
    ).select_related("purchase_order", "raw_material", "finished_good").order_by(
        "-purchase_order__received_date", "-purchase_order__date", "-id")
    if period_start and period_end:
        arrival_lines = arrival_lines.filter(purchase_order__received_date__range=(period_start, period_end))
    arrivals = [
        {
            "date": (line.purchase_order.received_date or line.purchase_order.date).isoformat(),
            "supplier": line.purchase_order.supplier or "Unnamed supplier",
            "quantity": str(line.qty),
            "unit": line.stock_unit,
            "unit_cost": str(line.unit_cost),
            "reference": f"PO-{line.purchase_order_id}",
        }
        for line in arrival_lines[:50]
    ]

    from core.quantities import plural_unit
    response = {
        "unit_plural": plural_unit(usage_unit, 2),
        "purchase_unit_plural": plural_unit(purchase_unit, 2),
        "kind": kind,
        "name": name,
        "purchase_unit": purchase_unit,
        "usage_unit": usage_unit,
        "factor": str(factor),
        "stock": str(item.stock or Decimal("0")),
        "units_per_batch": str(item.units_per_batch) if is_finished_good else None,
        "total_produced": (
            str(total_produced)
            if total_produced is not None
            else None
        ),
        "total_delivered_to_customers": (
            str(total_delivered)
            if total_delivered is not None
            else None
        ),
        "materials": materials,
        "base_material": base_material_info,
        "recipe_warnings": recipe_warnings,
        "used_in": material_links["used_in"],
        "base_for": material_links["base_for"],
        "arrivals": arrivals,
        "data": data,
    }

    return JsonResponse(response)


@login_required
@require_http_methods(["GET"])
def product_detail(request, pk):
    from .product_detail import product_context
    if not user_has_permission(request.user, request.business, "inventory", "view"):
        return render(request, "403.html", status=403)
    good = get_object_or_404(FinishedGood.objects.filter(business=request.business).select_related("business", "portion_profile").prefetch_related(
        "channel_prices", "recipe_items__raw_material", "production_materials__raw_material", "market_stock_lots"), pk=pk)
    context = product_context(request, good)
    context.update(history_inline=True, vertical_ui=vertical_config(request.business))
    return render(request, "inventory/product_detail.html", context)
