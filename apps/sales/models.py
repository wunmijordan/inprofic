from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from core.models import BusinessOwnedModel, TimestampedModel


class Customer(BusinessOwnedModel):
    """Master record for a business customer.

    Orders and sales retain their historical customer-name snapshot so old
    documents remain readable even if the master record is later edited.
    """
    name = models.CharField(max_length=160)
    phone = models.CharField(max_length=40, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    address = models.TextField(blank=True, default="")
    region = models.CharField(max_length=100, blank=True, default="")
    customer_group = models.CharField("area", max_length=100, blank=True, default="")
    credit_limit = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    payment_terms_days = models.PositiveIntegerField(default=0, help_text="Expected payment period in days for credit sales.")
    active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["business", "name"], name="unique_customer_per_business")
        ]
        indexes = [
            models.Index(fields=["business", "active", "name"], name="customer_biz_active_idx"),
        ]

    def __str__(self):
        return self.name

    @property
    def outstanding_balance(self):
        total = Decimal("0")
        # Customer list pages attach only the relevant open sales to this
        # attribute. Honour that prefetch when present; callers elsewhere keep
        # the existing scoped-query fallback and therefore unchanged behaviour.
        sales = getattr(self, "_open_sales_for_balance", None)
        if sales is None:
            sales = self.sales_records.filter(
                source__in=("distribution_order", "online_order"),
                transaction_type__in=("unpaid", "partial"),
            ).prefetch_related("items__finished_good", return_prefetch("items__distribution_returns"),
                models.Prefetch("payments", queryset=CustomerPayment.raw_objects.filter(business_id=self.business_id)))
        for sale in sales:
            total += max(
                Decimal("0"),
                sale.net_total - sum((payment.amount for payment in sale.payments.all()), Decimal("0")),
            )
        return total


class CustomerProductPrice(BusinessOwnedModel):
    """Customer-specific selling price for a finished good and sales channel.

    This is an override layer above FinishedGood channel pricing. Orders snapshot
    the resolved price into OrderItem/SaleItem so later price changes do not alter
    historical documents or analytics unless an explicit audited period correction is applied.
    """
    CHANNEL_CHOICES = [
        ("distribution", "Distribution"),
        ("online", "Online"),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="product_prices")
    finished_good = models.ForeignKey("inventory.FinishedGood", on_delete=models.PROTECT, related_name="customer_prices")
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    price = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering = ["finished_good__name", "channel"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "customer", "finished_good", "channel"],
                name="unique_customer_product_price",
            )
        ]

    def clean(self):
        if self.customer_id and self.finished_good_id:
            if self.customer.business_id != self.finished_good.business_id:
                raise ValidationError("Customer and finished good must belong to the same business.")
        if self.channel not in {"distribution", "online"}:
            raise ValidationError("Customer-specific prices are only available for Distribution and Online channels.")
        if self.price is not None and self.price < 0:
            raise ValidationError("Agreed price cannot be negative.")

    def __str__(self):
        return f"{self.customer.name} — {self.finished_good.name} — {self.get_channel_display()} — {self.price}"


class ManualInvoice(BusinessOwnedModel):
    """A saved reference invoice that is deliberately outside live operations.

    These documents allow staff to invoice work that was not captured in the
    operational record at the time.  They never create a Sale, stock movement,
    receipt, customer balance, or audit event.
    """
    invoice_number = models.PositiveBigIntegerField(editable=False)
    period_start = models.DateField()
    period_end = models.DateField()
    customer_name = models.CharField(max_length=160)
    customer_phone = models.CharField(max_length=40, blank=True, default="")
    customer_email = models.EmailField(blank=True, default="")
    customer_note = models.TextField(blank=True, default="")
    customer_master = models.ForeignKey(
        Customer, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="manual_reference_invoices",
        help_text="Optional saved customer used for current Distribution pricing.",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["business", "invoice_number"], name="unique_manual_invoice_number_per_business"),
        ]
        indexes = [
            models.Index(fields=["business", "period_start", "period_end"], name="manual_invoice_period_idx"),
        ]

    def clean(self):
        super().clean()
        if self.period_start and self.period_end and self.period_start > self.period_end:
            raise ValidationError({"period_end": "The end date must be on or after the start date."})

    def save(self, *args, **kwargs):
        if not self.pk and not self.invoice_number:
            # Locking the tenant row keeps this compact sequence reliable without
            # adding a second operational sequence model.
            with transaction.atomic():
                self.business.__class__.objects.select_for_update().get(pk=self.business_id)
                latest = (
                    type(self).raw_objects.filter(business_id=self.business_id)
                    .order_by("-invoice_number")
                    .values_list("invoice_number", flat=True)
                    .first()
                )
                self.invoice_number = (latest or 0) + 1
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)

    @property
    def reference(self):
        return f"MDI-{self.invoice_number:06d}"

    @property
    def total(self):
        return sum((line.line_total for line in self.lines.all()), Decimal("0"))

    def __str__(self):
        return f"{self.reference} — {self.customer_name}"


class ManualInvoiceLine(TimestampedModel):
    invoice = models.ForeignKey(ManualInvoice, on_delete=models.CASCADE, related_name="lines")
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=14, decimal_places=2)
    unit = models.CharField(max_length=60, blank=True, default="")
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    finished_good = models.ForeignKey(
        "inventory.FinishedGood", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="manual_invoice_lines",
    )
    product_option_key = models.CharField(max_length=80, blank=True, default="")
    follows_customer_price = models.BooleanField(default=False)

    class Meta:
        ordering = ["id"]

    @property
    def line_total(self):
        return (self.quantity * self.unit_price).quantize(Decimal(".01"))

    def __str__(self):
        return f"{self.invoice.reference} — {self.description}"


class Sale(BusinessOwnedModel):
    """A completed stock/sales event. Physical-store rows may be paid or
    unpaid product issues; Distribution/Online rows may remain receivables
    until Finance records one or more CustomerPayment entries."""
    ledger_date_field = "date"

    PAYMENT_CHOICES = [("Cash", "Cash"), ("Card", "Card"), ("Transfer", "Transfer")]
    TRANSACTION_CHOICES = [("paid", "Paid"), ("partial", "Partially Paid"), ("unpaid", "Unpaid")]
    SOURCE_CHOICES = [("walkin", "Physical Store"), ("distribution_order", "Distribution Order"), ("online_order", "Online Order")]
    SERVICE_DINE_IN = "dine_in"
    SERVICE_TAKEAWAY = "takeaway"
    SERVICE_DELIVERY = "delivery"
    SERVICE_MODE_CHOICES = [
        (SERVICE_DINE_IN, "Dine-in"),
        (SERVICE_TAKEAWAY, "Takeaway / pickup"),
        (SERVICE_DELIVERY, "Delivery"),
    ]

    date = models.DateField()
    customer = models.CharField(max_length=120, blank=True, default="Walk-in")
    customer_master = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL, related_name="sales_records")
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_CHOICES, default="paid", help_text="Payment state. Physical-store unpaid sales are non-cash issues; customer-order sales are receivables until Finance records payment.")
    unpaid_description = models.CharField(max_length=255, blank=True, default="", help_text="Reason for physical-store unpaid issue, or receivable note for customer orders.")
    account = models.ForeignKey("core.CashAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="sales")
    payment_method = models.CharField(
        max_length=10, choices=PAYMENT_CHOICES, default="Cash", blank=True,
        help_text="Payment method actually received. May be blank while a sale remains an unpaid receivable.",
    )
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default="walkin")
    linked_order = models.ForeignKey(
        "production.Order", null=True, blank=True, on_delete=models.SET_NULL,
        help_text="Set automatically if this sale was created from a completed distribution or online order.",
    )
    service_mode = models.CharField(
        max_length=12, choices=SERVICE_MODE_CHOICES, blank=True, default="",
        help_text="Restaurant service context. Leave blank when restaurant service details do not apply.",
    )
    table_reference = models.CharField(
        max_length=40, blank=True, default="",
        help_text="Optional restaurant table number, tab name, or service reference.",
    )

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["business", "transaction_type", "source"], name="sale_biz_state_src_idx"),
            models.Index(fields=["business", "date"], name="sale_biz_date_idx"),
            models.Index(fields=["customer_master", "source", "transaction_type"], name="sale_customer_state_idx"),
        ]

    def clean(self):
        super().clean()
        if self.transaction_type == "paid" and not (self.payment_method or "").strip():
            raise ValidationError({"payment_method": "Select the payment method received for a paid sale."})

    def __str__(self):
        return f"Sale #{self.id} — {self.customer}"

    @property
    def total(self):
        return sum((i.line_total for i in self.items.all()), Decimal("0"))

    @property
    def return_credit(self):
        return sum((item.return_credit for item in self.items.all()), Decimal("0"))

    @property
    def net_total(self):
        """Original invoice less recorded returns; cash receipts stay unchanged."""
        return max(Decimal("0"), sum((item.net_line_total for item in self.items.all()), Decimal("0")))

    @property
    def received_value(self):
        paid = sum((payment.amount for payment in self.payments.all()), Decimal("0"))
        # Legacy paid-at-creation sales have a cash entry without a payment row.
        if self.transaction_type == "paid" and not paid:
            paid = self.total
        return min(self.net_total, max(Decimal("0"), paid))

    @property
    def display_source(self):
        if self.source == "walkin" and self.business.is_restaurant:
            return "Restaurant POS"
        if self.source == "distribution_order" and self.business.is_wholesale:
            return "Wholesale"
        if self.source == "walkin" and self.business.is_retail:
            return "Retail POS"
        return self.get_source_display()


class SaleItem(TimestampedModel):
    sale = models.ForeignKey(Sale, related_name="items", on_delete=models.CASCADE)
    finished_good = models.ForeignKey("inventory.FinishedGood", on_delete=models.PROTECT)
    batch_qty = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    piece_qty = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    units_per_batch_snapshot = models.DecimalField(max_digits=20, decimal_places=4, null=True, blank=True, editable=False)
    quantity_snapshot_source = models.CharField(max_length=30, default="sale", editable=False)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0, blank=True)
    price_unit_quantity = models.DecimalField(max_digits=20, decimal_places=6, default=1,
        help_text="Base stock units covered by the saved selling price.")
    price_unit = models.CharField(max_length=100, blank=True, default="")
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0,
        help_text="Snapshot of the product's selling price at sale time — set automatically.")
    commercial_quantity = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text="Optional customer-facing quantity snapshot for commerce portion/bulk sales.",
    )
    commercial_unit = models.CharField(
        max_length=100, blank=True, default="",
        help_text="Customer-facing unit snapshot for commerce portion/bulk sales.",
    )
    commercial_unit_price = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text="Exact customer-facing unit price snapshot for commerce portion/bulk sales.",
    )
    product_option_label = models.CharField(max_length=60, blank=True, default="")
    product_option_value = models.CharField(max_length=80, blank=True, default="")
    commerce_addon_name = models.CharField(max_length=120, blank=True, default="")
    unit_cost = models.DecimalField(max_digits=16, decimal_places=6, null=True, blank=True,
        help_text="Product cost per unit captured at the time of sale.")
    production_batch = models.ForeignKey("production.ProductionBatch", null=True, blank=True, on_delete=models.SET_NULL, related_name="sale_items")

    def __str__(self):
        return f"{self.sale.customer} — {self.finished_good.name} x{self.total_units}"

    def save(self, *args, **kwargs):
        if self.units_per_batch_snapshot is None:
            self.units_per_batch_snapshot = self.finished_good.units_per_batch or Decimal("1")
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"units_per_batch_snapshot", "quantity_snapshot_source"}
        return super().save(*args, **kwargs)

    @property
    def total_units(self):
        upb = self.units_per_batch_snapshot or self.finished_good.units_per_batch or Decimal("1")
        return self.batch_qty * upb + self.piece_qty

    @property
    def line_total(self):
        if self.commercial_quantity is not None and self.commercial_unit_price is not None:
            return self.commercial_quantity * self.commercial_unit_price
        amount = self.total_units * ((self.price or Decimal("0")) - (self.discount or Decimal("0"))) / self.price_unit_quantity
        return amount.quantize(Decimal("0.01")) if self.price_unit else amount

    @property
    def returned_units(self):
        from inventory.models import DistributionReturn
        cached = getattr(self, "_prefetched_objects_cache", {}).get("distribution_returns")
        rows = cached if cached is not None else DistributionReturn.raw_objects.filter(
            business_id=self.sale.business_id, sale_item_id=self.pk)
        return min(self.total_units, sum((row.quantity for row in rows if row.business_id == self.sale.business_id), Decimal("0")))

    @property
    def net_units(self):
        return max(Decimal("0"), self.total_units - self.returned_units)

    @property
    def net_line_total(self):
        return self.line_total - self.return_credit

    @property
    def return_credit(self):
        if self.total_units <= 0:
            return Decimal("0")
        credit = self.line_total * self.returned_units / self.total_units
        return credit.quantize(Decimal("0.01")) if self.price_unit else credit


class CustomerPayment(BusinessOwnedModel):
    ledger_date_field = "date"
    date = models.DateField()
    customer = models.CharField(max_length=120)
    customer_master = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    payment_method = models.CharField(max_length=10, choices=Sale.PAYMENT_CHOICES, default="Cash")
    reference = models.CharField(max_length=80, blank=True, default="")
    notes = models.CharField(max_length=255, blank=True, default="")
    sale = models.ForeignKey(Sale, null=True, blank=True, on_delete=models.PROTECT, related_name="payments")
    account = models.ForeignKey("core.CashAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="customer_payments")
    class Meta:
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["business", "date"], name="custpay_biz_date_idx"),
        ]


def return_prefetch(path="distribution_returns"):
    """Lifetime credits for verified sale items, independent of the active ledger.

    Prefetch restricts these children to its parent items; the explicit tenant
    equality also rejects any malformed cross-business relationship.
    """
    from inventory.models import DistributionReturn
    return models.Prefetch(path, queryset=DistributionReturn.raw_objects.filter(
        business_id=models.F("sale_item__sale__business_id")))
