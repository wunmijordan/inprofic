"""Current customer-pricing support for manual reference invoices."""

from inventory.models import FinishedGoodChannelPrice

from .models import CustomerProductPrice, ManualInvoiceLine


def refresh_manual_invoice_customer_prices(invoice):
    """Apply the current Distribution agreement to linked standard-product lines.

    Manual invoices do not affect stock, sales, receivables, payments, or the
    audit trail. Their standard product lines therefore remain editable
    references to the saved customer's live Distribution agreement. Individual
    and bulk portions retain their own explicit package price.
    """
    if not invoice.customer_master_id:
        return
    lines = list(
        ManualInvoiceLine.objects.filter(
            invoice=invoice, follows_customer_price=True, finished_good__isnull=False,
        ).select_related("finished_good")
    )
    if not lines:
        return
    product_ids = {line.finished_good_id for line in lines}
    customer_prices = dict(
        CustomerProductPrice.objects.filter(
            business=invoice.business, customer=invoice.customer_master,
            channel="distribution", finished_good_id__in=product_ids,
        ).values_list("finished_good_id", "price")
    )
    channel_prices = dict(
        FinishedGoodChannelPrice.objects.filter(
            finished_good__business=invoice.business, channel="distribution",
            finished_good_id__in=product_ids,
        ).values_list("finished_good_id", "price")
    )
    changed = []
    for line in lines:
        price = customer_prices.get(line.finished_good_id, channel_prices.get(line.finished_good_id))
        if price is not None and line.unit_price != price:
            line.unit_price = price
            changed.append(line)
    if changed:
        ManualInvoiceLine.objects.bulk_update(changed, ["unit_price"])
