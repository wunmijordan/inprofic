from decimal import Decimal

from core.forms import ProductChoiceLabelsMixin, SellingPortionEntryMixin
from core.quantities import format_quantity, product_portion
from django import forms
from django.forms import inlineformset_factory
from core.forms import ExistingAwareInlineFormSet
from django.db.models import Q
from .models import Customer, Sale, SaleItem, CustomerProductPrice, ManualInvoice, ManualInvoiceLine
from core.models import CashAccount
from inventory.models import BulkPackProfile, FinishedGood, IndividualSaleOption

INPUT_CLS = "w-full rounded-md border border-[#D9CFB4] bg-white px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#8f172d]/30 focus:border-[#8f172d]"


class StyledModelForm(ProductChoiceLabelsMixin, forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            f.widget.attrs["class"] = INPUT_CLS


class CustomerForm(StyledModelForm):
    class Meta:
        model = Customer
        fields = ["name", "phone", "email", "address", "region", "customer_group", "credit_limit", "payment_terms_days", "active", "notes"]
        widgets = {
            "address": forms.Textarea(attrs={"rows": 2}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["active"].label = "Available for use"
        self.fields["active"].help_text = "Turn this off to archive the customer without removing their history."

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Customer name is required.")
        return name


class SaleForm(StyledModelForm):
    class Meta:
        model = Sale
        fields = ["date", "customer_master", "customer", "service_mode", "table_reference", "transaction_type", "unpaid_description", "payment_method", "account"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}), "unpaid_description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, business=None, **kwargs):
        self.business = business
        super().__init__(*args, **kwargs)
        self.fields["customer_master"].queryset = Customer.objects.filter(active=True).order_by("name")
        self.fields["customer_master"].required = False
        self.fields["customer"].required = False
        self.fields["account"].queryset = CashAccount.objects.filter(active=True).order_by("name")
        self.fields["account"].required = False
        self.fields["transaction_type"].choices = [("paid", "Paid"), ("unpaid", "Unpaid")]
        if business and business.is_wholesale:
            self.fields["customer_master"].required = True
            self.fields["customer_master"].label = "Trade customer"
            self.fields["customer"].required = False
        if not business or not business.is_restaurant:
            self.fields.pop("service_mode")
            self.fields.pop("table_reference")
        else:
            self.fields["service_mode"].required = True
            self.fields["service_mode"].initial = Sale.SERVICE_DINE_IN
            self.fields["table_reference"].required = False
            self.fields["table_reference"].label = "Table / service reference"

    def clean(self):
        cleaned = super().clean()
        master = cleaned.get("customer_master")
        if master:
            cleaned["customer"] = master.name
        elif self.business and self.business.is_wholesale:
            self.add_error("customer_master", "Select the trade customer receiving this stock.")
        elif not (cleaned.get("customer") or "").strip():
            cleaned["customer"] = "Walk-in"
        if cleaned.get("transaction_type") == "unpaid" and not (cleaned.get("unpaid_description") or "").strip():
            self.add_error("unpaid_description", "Add the credit or non-cash reason for this unpaid sale.")
        if cleaned.get("transaction_type") == "paid" and not cleaned.get("account"):
            self.add_error("account", "Select the cash/bank account that received this payment.")
        if self.business and self.business.is_restaurant:
            if (
                cleaned.get("service_mode") == Sale.SERVICE_DINE_IN
                and self.business.restaurant_table_service
                and not (cleaned.get("table_reference") or "").strip()
            ):
                self.add_error("table_reference", "Enter the table number or dine-in reference.")
            if cleaned.get("service_mode") != Sale.SERVICE_DINE_IN:
                cleaned["table_reference"] = (cleaned.get("table_reference") or "").strip()
        return cleaned


class SaleItemForm(SellingPortionEntryMixin, StyledModelForm):
    class Meta:
        model = SaleItem
        fields = ["finished_good", "batch_qty", "piece_qty", "discount"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The Sales form is the only place where physical-store products are
        # sold directly. Only finished goods configured for physical-store
        # shelf stock are therefore valid choices here.
        self.fields["finished_good"].queryset = FinishedGood.objects.filter(
            Q(stock__isnull=False, reorder_level__gt=0)
            | Q(stock__isnull=False, business__vertical__in=("wholesale", "retail"))
            | Q(transferred_market_stock__gt=0),
        ).order_by("name")


SaleItemFormSet = inlineformset_factory(Sale, SaleItem, form=SaleItemForm, formset=ExistingAwareInlineFormSet, extra=1, can_delete=True)


class ManualInvoiceForm(StyledModelForm):
    existing_customer = forms.ModelChoiceField(
        queryset=Customer.objects.none(), required=False,
        empty_label="Enter a customer not on this list",
        label="Existing customer (optional)",
        help_text="Selecting a customer fills this invoice only. It does not change the customer record.",
    )

    class Meta:
        model = ManualInvoice
        fields = ["period_start", "period_end", "customer_name", "customer_phone", "customer_email", "customer_note"]
        widgets = {
            "period_start": forms.DateInput(attrs={"type": "date"}),
            "period_end": forms.DateInput(attrs={"type": "date"}),
            "customer_note": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, business=None, **kwargs):
        self.business = business
        super().__init__(*args, **kwargs)
        self.fields["existing_customer"].queryset = (
            Customer.objects.filter(business=business).order_by("name")
            if business else Customer.objects.none()
        )
        self.fields["existing_customer"].label_from_instance = lambda customer: (
            customer.name if customer.active else f"{customer.name} (archived)"
        )
        if self.instance.customer_master_id:
            self.fields["existing_customer"].initial = self.instance.customer_master_id
        self.fields["customer_name"].required = False

    def clean(self):
        cleaned = super().clean()
        customer = cleaned.get("existing_customer")
        name = (cleaned.get("customer_name") or "").strip()
        if customer:
            name = name or customer.name
            cleaned["customer_phone"] = (cleaned.get("customer_phone") or "").strip() or customer.phone
            cleaned["customer_email"] = (cleaned.get("customer_email") or "").strip() or customer.email
        if not name:
            self.add_error("customer_name", "Enter the customer or bill-to name.")
        cleaned["customer_name"] = name
        return cleaned

    def save(self, commit=True):
        invoice = super().save(commit=False)
        invoice.customer_master = self.cleaned_data.get("existing_customer")
        if commit:
            invoice.save()
            self.save_m2m()
        return invoice


def manual_invoice_product_options(business):
    """Invoice-only selling choices; they snapshot labels without touching stock."""
    goods = (
        FinishedGood.objects.filter(business=business).select_related("portion_profile")
        .prefetch_related("channel_prices").order_by("name", "pk")
    )
    individual_options = IndividualSaleOption.objects.filter(
        business=business, active=True, distribution_enabled=True,
    ).select_related("finished_good").order_by("finished_good__name", "sort_order", "name", "pk")
    bulk_packs = (
        BulkPackProfile.objects.filter(business=business, active=True).select_related("finished_good")
        .order_by("finished_good__name", "sort_order", "name", "pk")
    )

    options = {}

    def add(key, good, unit, factor, price, *, label_suffix="", customer_price_eligible=False):
        unit = (unit or good.unit or "").strip()
        factor_label = format_quantity(factor, good.unit) if factor != 1 else unit
        unit_label = unit if factor == 1 and unit == good.unit else f"{unit} · {factor_label}"
        options[key] = {
            "name": good.name,
            "unit": unit,
            "unit_label": unit_label,
            "price": str(price) if price is not None else "",
            "finished_good_id": str(good.pk),
            "customer_price_eligible": customer_price_eligible,
            "label": f"{good.name} · {unit_label}{label_suffix}",
        }

    for good in goods:
        unit, factor = product_portion(good)
        add(
            f"standard:{good.pk}", good, unit, factor,
            good.explicit_selling_price_for("distribution"), customer_price_eligible=True,
        )
    for option in individual_options:
        unit = option.customer_unit or option.name
        add(
            f"individual:{option.pk}", option.finished_good,
            unit, option.base_quantity, option.distribution_price,
            label_suffix=f" · {option.name}" if option.customer_unit else "",
        )
    for pack in bulk_packs:
        unit = pack.customer_unit or pack.name
        add(
            f"bulk:{pack.pk}", pack.finished_good,
            unit, pack.base_quantity, pack.price,
            label_suffix=f" · {pack.name}" if pack.customer_unit else "",
        )
    return options


def manual_invoice_customer_prices(business):
    """Distribution price agreements keyed for the manual invoice form.

    A manual invoice snapshots the same standard-product price hierarchy as a
    distribution release: a customer's agreement takes precedence over the
    channel price. Package-specific selling options already carry their own
    configured price and intentionally do not use this map.
    """
    if not business:
        return {}
    prices = {}
    for customer_id, good_id, price in CustomerProductPrice.objects.filter(
        business=business, customer__business=business, channel="distribution",
    ).values_list("customer_id", "finished_good_id", "price"):
        prices.setdefault(str(customer_id), {})[str(good_id)] = str(price)
    return prices


class ManualInvoiceLineForm(StyledModelForm):
    product_option = forms.ChoiceField(
        choices=(), required=False, label="Product (optional)",
        help_text="Choose a product and its available selling portion, or leave this blank for a custom line.",
    )

    class Meta:
        model = ManualInvoiceLine
        fields = ["description", "quantity", "unit", "unit_price"]
        widgets = {
            "quantity": forms.NumberInput(attrs={"min": "0.01", "step": "0.01", "data-formset-default": ""}),
            "unit": forms.HiddenInput(),
            "unit_price": forms.NumberInput(attrs={"min": "0", "step": "0.01", "data-formset-default": ""}),
        }

    def __init__(self, *args, business=None, product_options=None, customer_prices=None, customer_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.product_options = product_options if product_options is not None else (
            manual_invoice_product_options(business) if business else {}
        )
        self.customer_prices = customer_prices or {}
        self.customer_id = str(customer_id) if customer_id else ""
        self.fields["product_option"].choices = [("", "Custom line")] + [
            (key, option["label"]) for key, option in self.product_options.items()
        ]
        if self.instance.product_option_key in self.product_options:
            self.fields["product_option"].initial = self.instance.product_option_key
        self.fields["description"].required = False
        self.fields["unit_price"].required = False
        self.fields["quantity"].widget.attrs["class"] = (
            "w-full min-w-0 border-0 bg-transparent px-2.5 py-1.5 text-sm "
            "focus:outline-none"
        )

    def clean(self):
        cleaned = super().clean()
        option = self.product_options.get(cleaned.get("product_option"))
        description = (cleaned.get("description") or "").strip()
        if option:
            cleaned["unit"] = option["unit"]
            cleaned["description"] = description or option["name"]
            if cleaned.get("unit_price") is None:
                price = option["price"]
                if option["customer_price_eligible"]:
                    price = self.customer_prices.get(self.customer_id, {}).get(
                        option["finished_good_id"], price,
                    )
                if price == "":
                    self.add_error("unit_price", "Enter a unit price for this product.")
                else:
                    cleaned["unit_price"] = Decimal(str(price))
        elif not description:
            self.add_error("description", "Enter a description or choose a product.")
        elif cleaned.get("unit_price") is None:
            self.add_error("unit_price", "Enter a unit price for this line.")
        return cleaned

    def clean_quantity(self):
        quantity = self.cleaned_data["quantity"]
        if quantity <= 0:
            raise forms.ValidationError("Enter a quantity greater than zero.")
        return quantity

    def clean_unit_price(self):
        price = self.cleaned_data["unit_price"]
        if price is not None and price < 0:
            raise forms.ValidationError("Unit price cannot be negative.")
        return price

    def save(self, commit=True):
        line = super().save(commit=False)
        option_key = self.cleaned_data.get("product_option") or ""
        option = self.product_options.get(option_key)
        if option:
            line.finished_good_id = option["finished_good_id"]
            line.product_option_key = option_key
            line.follows_customer_price = bool(option["customer_price_eligible"] and self.customer_id)
        else:
            line.finished_good = None
            line.product_option_key = ""
            line.follows_customer_price = False
        if commit:
            line.save()
            self.save_m2m()
        return line


ManualInvoiceLineFormSet = inlineformset_factory(
    ManualInvoice, ManualInvoiceLine, form=ManualInvoiceLineForm,
    formset=ExistingAwareInlineFormSet, extra=0, can_delete=True, min_num=1, validate_min=True,
)


class CustomerProductPriceForm(StyledModelForm):
    class Meta:
        model = CustomerProductPrice
        fields = ["finished_good", "channel", "price"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["finished_good"].queryset = FinishedGood.objects.all().order_by("name")
        self.fields["channel"].required = True
        self.fields["price"].min_value = 0


CustomerProductPriceFormSet = inlineformset_factory(
    Customer, CustomerProductPrice, form=CustomerProductPriceForm,
    formset=ExistingAwareInlineFormSet,
    extra=1, can_delete=True,
)
