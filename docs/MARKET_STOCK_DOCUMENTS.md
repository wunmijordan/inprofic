# Market Stock invoices and outflow documents

Open **Stock Distribution → Where stock went** and click a customer or another
destination. Customer names open Sales activity. Physical Store sales, Online
guests, Physical Store transfers and staff/gifting recipients open their own
activity view. Choose **From** and **To** before creating the document.

**Invoice this period** uses every selected sale, including sales beyond the
visible activity page. It uses saved selling quantities, prices and discounts,
with receipts and return credits through the selected end date. Product lines
within each sale combine production-batch allocations, retaining saved quantities,
prices and return credits. Dates include the weekday and full month; a one-day
period shows one date. Sale references and dates are omitted from the product body. Payments and
returns recorded after that date do not change the earlier period's payment
status. The activity page uses the same cutoff.

**Include earlier outstanding balances** is unchecked by default. When checked,
the invoice brings forward the unpaid balance entering the period on earlier
sales for that customer or destination, then applies payments and return credits
recorded during the selected period. Fully settled earlier invoices are omitted.
Earlier balances are identified separately from sales in the selected period.

Invoices reuse the storefront receipt document, including its business logo,
contact details, typography, product layout and print styling. Use **Download /
print invoice** to print or save a PDF. Physical Store transfers use **Stock
transfer**, and staff/gifting withdrawals use **Stock issue**, with payment shown
as **Not applicable**. These documents do not create a sale, cash receipt or tax
clearance record. Period documents retain the active business and ledger scope and are
available only to users permitted to view the corresponding records.

## Manual reference invoices

Use **Stock Distribution → Reference invoices → Build invoice** when the work to
invoice was not entered into the current Market Stock records. Choose any saved
customer to copy their details into this invoice, or type a new bill-to name;
neither action changes the live customer list. Enter a single date or a From/To
period, then choose a product and its available selling portion or enter a
custom line. Quantity uses the selected selling unit, including its configured
packaging factor. For a standard product, a selected customer's Distribution
price is used before the Distribution channel price; explicit individual and
bulk selling-portion prices remain attached to those portions. Standard-product
lines linked to a saved customer use that customer's current Distribution price,
so a later price update is reflected when the reference is opened or printed.
The issued document is retained in the Reference invoices list and opens in a
scrollable document window above the refreshed list. It prints with the same
storefront invoice layout as period invoices. It is otherwise a document snapshot:
creating it does not release or adjust stock, create a Sale, change customer
receivables, record a payment, send an e-invoice, or add an audit event. The
customer-facing printout contains only the normal invoice details, period, lines
and total.

## Corrections

**Edit** on a standalone Market Stock customer, Online or direct Physical Store
sale uses the existing release-correction workflow. Inventory, Sales and Finance
edit access are required. The correction requires a reason and preserves the
release date and actual receipts. Existing product prices remain saved unless
the customer changes; new products use the destination channel's configured
price. Returns and submitted e-invoices protect the original sale lines.

**Edit issue** on a Market Stock staff/gifting outflow requires Inventory edit
access and a correction reason. Product, quantity, recipient, purpose and note
can be corrected; the issue date remains fixed. The original adjustment remains
as reversed history, compensating movements restore its batch allocation, and a
replacement issue records the corrected withdrawal and cost. No sale or cash
receipt is created. Insufficient stock, changed records and written-off source
batches block the correction without changing stock. Reversed issues are omitted
from active issue totals, so Finance records the inventory cost once.
