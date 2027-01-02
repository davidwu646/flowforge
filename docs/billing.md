# Billing: Pricing, Rating, Tax, Invoices, Credits, and Subscriptions

The `flowforge.billing` package is a standard-library-only billing toolkit for
FlowForge. It is intentionally separate from `flowforge.metering`: metering
records and aggregates usage events, while billing turns usage and pricing
plans into priced lines, discounts, tax, invoices, credits, and subscription
charges.

All monetary values are represented by `Money` and calculated with
`decimal.Decimal`. Floating-point inputs are rejected everywhere; there is no
`float` path in the package. Python 3.12 is required and every public API is
fully type annotated.

## Quick Start

```python
from datetime import date, datetime, timezone
from decimal import Decimal

from flowforge.billing import (
    Invoice,
    Money,
    PricingPlan,
    PricingTier,
    RatingEngine,
    Tax,
    UsageRecord,
)

plan = PricingPlan.tiered(
    "pro",
    "Pro",
    (
        PricingTier("100", "0.10"),
        PricingTier("500", "0.08"),
        PricingTier(None, "0.05"),
    ),
    fixed_fee="29.00",
    included_quantity="10",
)

records = (
    UsageRecord(
        record_id="r1",
        account_id="acct-1",
        metric="requests",
        quantity=Decimal("110"),
        occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    ),
)

result = RatingEngine().rate(
    plan,
    records,
    discounts=(),
    tax=Tax("8.25", "Sales tax"),
)

invoice = Invoice.from_rating(
    result,
    issue_date=date(2026, 1, 1),
    due_days=30,
)
invoice.open()
invoice.pay(Money("20.00", "USD"))
print(invoice.balance)  # $22.22
```

## Money and Currency

`Currency` is an immutable ISO 4217 currency descriptor with `code`,
`minor_units`, and `symbol`. `SUPPORTED_CURRENCIES` is a read-only registry of
supported codes (including zero-decimal currencies such as `JPY`/`KRW` and
three-decimal currencies such as `KWD`/`BHD`). `resolve_currency()` accepts a
`Currency` instance or a case-insensitive registered code.

```python
from decimal import ROUND_HALF_UP, Decimal
from flowforge.billing import Currency, Money, resolve_currency

usd = resolve_currency("usd")           # Currency(code="USD", minor_units=2, symbol="$")
jpy = Currency("JPY", 0, "¥")

Money(Decimal("1.005"), usd, rounding=ROUND_HALF_UP)  # $1.01
Money("1234.5", jpy)                                  # ¥1,234 (half-even)
```

`Money` is immutable and rounds to its currency's minor units on
construction. The default rounding mode is `ROUND_HALF_EVEN`; any decimal
rounding constant in `ROUNDING_MODES` can be passed through `rounding=` or to
operations such as `multiply()`, `divide()`, and `add()`.

Supported operations:

- `add()` / `subtract()` / `+` / `-`, with `CurrencyMismatchError` on mixed currencies.
- `multiply()` / `divide()` / `ratio()` / `*` / `/` using exact decimal scalars.
- `-money`, `+money`, `abs(money)`, comparisons, `Money.zero()`, `Money.total()`.
- `format(symbol=..., include_code=..., grouping=..., decimal_places=...)`.
- `to_dict()`, `to_json()`, `from_dict()`, and `from_json()` using exact decimal strings.

```python
price = Money("1234.56", "USD")
price.format()                              # $1,234.56
price.format(symbol=False, include_code=True)  # USD 1,234.56
price.to_dict()                             # {"amount": "1234.56", "currency": "USD", "minor_units": 2}
```

Floats, booleans, `NaN`, and infinities are rejected by `Money`,
`ensure_decimal()`, and all pricing/tax/rating APIs.

## Pricing Plans

`PricingPlan` combines a fixed recurring fee with either per-unit or graduated
tiered usage pricing:

- `PricingModel.PER_UNIT`: one `unit_price` applies to every chargeable unit.
- `PricingModel.TIERED`: an ordered tuple of `PricingTier` entries. Each
  `up_to` is a cumulative upper bound; the final tier must have `up_to=None`.
  Boundaries must be strictly increasing and greater than zero.
- `fixed_fee`: charged once per calculation (the plan's recurring charge).
- `included_quantity`: free allowance subtracted from usage before pricing.
- `PricingTier.flat_fee`: optional flat fee applied only when that tier receives
  a positive quantity.

Use `PricingPlan.per_unit(...)` or `PricingPlan.tiered(...)` for concise
construction. `calculate(quantity)` returns a `PlanCharge` containing
`fixed_fee`, `usage_charge`, `total`, `included_quantity`,
`chargeable_quantity`, and per-tier `TierCharge` details.

### Tier Boundary Semantics

Tiers are **graduated** and cumulative. For tiers `0-100 @ 0.10`,
`100-500 @ 0.08`, and `500+ @ 0.05`:

| Quantity | Tier 1 | Tier 2 | Tier 3 | Usage charge |
| --- | --- | --- | --- | --- |
| 100 | 100 | 0 | 0 | 10.00 |
| 100.01 | 100 | 0.01 | 0 | 10.00 |
| 500 | 100 | 400 | 0 | 42.00 |
| 600 | 100 | 400 | 100 | 47.00 |

The free allowance is applied before tier allocation. With
`included_quantity=10`, a quantity of 110 has 100 chargeable units, all of
which fall in the first tier. Each tier's amount is rounded to currency
precision before summing, so `PlanCharge.usage_charge` always equals the sum
of `tier_charges`.

## Rating

`UsageRecord` represents one immutable usage measurement (`record_id`,
`account_id`, `metric`, non-negative `quantity`, UTC-normalized `occurred_at`,
and optional `unit`). `RatingEngine` provides:

- `aggregate(records)`: groups records by metric in sorted metric order,
  summing quantities and counting records.
- `rate(plan, records, ...)`: aggregates records, prices each metric with the
  plan, and produces `RatingResult`.
- `rate_aggregated(plan, {"requests": Decimal("110")}, ...)`: prices
  pre-aggregated quantities directly.

All records in one rating call must belong to the same account. A plan's
`included_quantity` is applied independently to each metric line; the fixed
fee is charged once per rating result.

`RatingResult` contains:

- `lines`: fixed fee line (if positive), usage lines, and negative discount lines.
- `charge_lines` / `discount_lines`: filtered views of `lines`.
- `metrics`: per-metric `MetricCharge` with quantity, record count, and charge.
- `subtotal`, `discounts`, `discount_total`, `discounted_subtotal`.
- `tax_breakdown`, `tax_total`, `total`, and `net_total`.

### Discounts and Coupons

Two built-in discount types are provided:

- `PercentageDiscount(percent, label=..., max_amount=...)` where `percent` is
  between 0 and 100.
- `FixedDiscount(amount, label=...)` where `amount` is a non-negative `Money`.

`Coupon(code, discount, expires_at=..., min_subtotal=..., max_uses=...,
used_count=..., active=...)` wraps a discount with eligibility rules. Coupons
are immutable: `redeem()` returns `(updated_coupon, discount_amount)` with
`used_count` incremented. Expiry is inclusive (`now >= expires_at` means
expired). `min_subtotal` is checked against the **pre-discount subtotal**.

Discounts are applied sequentially to the running subtotal in this order:

1. Percentage and fixed discounts in the order supplied.
2. The optional coupon.
3. Tax on the discounted subtotal.

Each discount is clamped so the running subtotal never becomes negative.
`AppliedDiscount` records the kind, label, amount, percentage (when relevant),
and coupon code.

### Tax Order

Tax is always calculated **after** all discounts. With `tax_inclusive=False`
(default), `discounted_subtotal` is the net amount and `total` is
`discounted_subtotal + tax`. With `tax_inclusive=True`, `discounted_subtotal`
is treated as the gross amount, `tax_breakdown` extracts the included tax, and
`total` equals `discounted_subtotal`.

## Tax

`Tax(rate, name="Tax", inclusive=False)` stores a percentage rate between 0 and
100 and supports both tax-exclusive and tax-inclusive conversion:

- `tax_on(net)` and `gross_from_net(net)` for exclusive amounts.
- `net_from_gross(gross)` and `tax_within(gross)` for inclusive amounts.
- `add(net)` and `extract(gross)` return a `TaxBreakdown` with consistent
  `net + tax == gross`.
- `apply(amount, inclusive=...)` uses the configured mode or an explicit
  override.
- `convert(amount, from_inclusive=..., to_inclusive=...)` converts between
  representations.

`TaxTable` maps normalized region codes (for example `US`, `US-CA`, `DE`) to
`Tax` instances. Lookup tries the exact region, then the parent region before
the first hyphen (`US-CA` falls back to `US`), then the optional `default`.
Missing regions raise `TaxRegionNotFoundError`.

```python
from flowforge.billing import Money, Tax, TaxTable

table = TaxTable({"US": "5", "US-CA": "8.25"}, default=Tax("0", "None"))
table.calculate("US-CA", Money("100.00", "USD"))  # tax 8.25, gross 108.25
table.resolve("US-NY").rate                       # Decimal("5")
table.resolve("FR").rate                          # Decimal("0") from default
```

## Invoices

`Invoice` is a mutable aggregate with explicit lifecycle transitions.
`InvoiceLine` holds a description, `Money` amount, optional `tax`, optional
`quantity`/`unit_price`, and a `kind` (`charge`, `discount`, `credit`). Charge
amounts must be non-negative; discount and credit amounts must be non-positive.
`InvoiceLine.from_rating_line()` converts rating lines.

### Statuses and Transitions

```text
draft ──> open ──> paid
  │        ├──> void
  │        └──> uncollectible ──> open
  └──> void
```

- `open()` moves `draft` to `open`; the invoice must have at least one line
  and a non-negative total.
- `pay()` is only allowed on `open` invoices. A full payment moves the invoice
  to `paid` and records `paid_at`.
- `void()` is allowed from `draft` or `open` when no payments have been
  recorded. Void invoices report a zero balance.
- `mark_uncollectible()` is allowed from `open`; `reopen()` returns an
  `uncollectible` invoice to `open`.
- `paid` and `void` are terminal states.

Invalid transitions raise `InvalidInvoiceTransitionError`; operations on the
wrong state (for example paying a draft) raise `InvalidInvoiceStateError`.

### Totals, Payments, and Overdue Detection

`subtotal` is the sum of line amounts, `tax_total` is the sum of line taxes,
and `total = subtotal + tax_total`. `amount_paid` is the sum of recorded
`Payment` objects; `balance` is `total - amount_paid` (or zero for void
invoices). Partial payments keep the invoice `open` and reduce the balance.
Overpayments raise `OverpaymentError` without mutating the invoice.

`is_overdue(as_of=...)` is true only when the invoice is `open`, has a positive
balance, and `as_of` is strictly after `due_date`. `days_overdue()` returns the
number of days past due or zero. Paid, void, draft, and uncollectible invoices
are never reported as overdue.

### Numbering and Dates

`InvoiceNumberGenerator(prefix="INV", width=6, start=1, include_year=True)` is
thread-safe and produces numbers such as `INV-2026-000001` or `INV-000001`
when `include_year=False`. `Invoice` uses an explicit `number` when supplied,
otherwise the provided generator or the module-level
`DEFAULT_INVOICE_NUMBER_GENERATOR`. If `invoice_id` is omitted it defaults to
the invoice number.

`issue_date` defaults to the current UTC date. If `due_date` is omitted it is
`issue_date + due_days` (default 30). A due date before the issue date is
rejected.

`Invoice.from_rating(result, ...)` creates a draft invoice from a
tax-exclusive `RatingResult`, including discount lines and a tax line when
tax is present. Tax-inclusive rating results are rejected because an invoice
represents tax as separate line components.

## Credits

`CreditLedger` is a thread-safe FIFO credit ledger. Each account uses a single
currency; granting a different currency raises `CurrencyMismatchError`.

`grant(account_id, amount, expires_at=..., granted_at=..., lot_id=...,
note=...)` creates a `CreditLot` with `remaining_amount == amount`. Expiry must
be strictly after the grant time.

### FIFO Consumption

`consume(account_id, amount, now=..., allow_partial=False)` consumes from the
earliest unexpired lots ordered by `(granted_at, lot_id)`. Expired lots are
skipped. When the available balance is insufficient:

- default (`allow_partial=False`) raises `InsufficientCreditsError` and leaves
  all lots unchanged;
- `allow_partial=True` consumes everything available and returns a
  `CreditConsumption` with `is_partial=True` and a `shortfall`.

`CreditConsumption.applications` lists each `CreditApplication` (lot ID,
amount, expiry) in FIFO order, and `remaining_balance` is the unexpired balance
after consumption.

### Expiry and Balance

Expiry is inclusive: a lot is expired when `now >= expires_at`. `balance()`
sums unexpired remaining amounts and returns zero for unknown accounts (in
USD unless `currency=` is supplied). `available_lots()` excludes expired and
exhausted lots. `expire(account_id, now=...)` zeroes expired lots and returns
the total expired amount. `has_sufficient()`, `granted_total()`, and
`account_currency()` provide additional queries.

```python
from datetime import datetime, timedelta, timezone
from flowforge.billing import CreditLedger, Money

t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
ledger = CreditLedger(clock=lambda: t0)
ledger.grant("acct-1", Money("10.00", "USD"), expires_at=t0 + timedelta(days=10))
ledger.grant("acct-1", Money("5.00", "USD"))

consumption = ledger.consume("acct-1", Money("12.00", "USD"), now=t0)
print(consumption.remaining_balance)  # $3.00
```

## Subscriptions

`Subscription` is an immutable subscription period with a `PricingPlan`,
`period_start`, `period_end`, `interval` (`monthly`, `quarterly`, `yearly`),
and optional `trial_end`. Use `Subscription.create(...)` to derive the first
period and optional trial:

```python
from datetime import date
from flowforge.billing import PricingPlan, Subscription

sub = Subscription.create(
    "sub-1",
    "acct-1",
    PricingPlan.per_unit("pro", "Pro", "0.10", fixed_fee="29.00"),
    date(2026, 1, 1),
    interval="monthly",
    trial_days=14,
)
sub.period_end       # 2026-02-01
sub.trial_end        # 2026-01-15
sub.is_trialing(date(2026, 1, 10))  # True
```

Calendar month addition clamps to the target month's last day (January 31 plus
one month is February 28, or February 29 in a leap year). `next_period()` /
`renew()` advance the period while preserving the plan and interval.

### Trials

`is_trialing(as_of)` is true for `period_start <= as_of < trial_end`.
`trial_remaining_days()` returns the remaining trial days, and `billing_start`
is `trial_end` when a trial exists, otherwise `period_start`.

### Proration

`prorate_amount(amount, remaining_days, total_days, rounding=...)` computes
`amount * remaining_days / total_days` with exact decimal arithmetic and
rounds once to currency precision.

`Subscription.prorate_change(new_plan, as_of=..., rounding=...)` returns a
`ProrationResult` for the remainder of the current period:

- `remaining_days = (period_end - effective_date).days`, clamped at zero.
- During a trial (`as_of < trial_end`), `old_plan_credit` is zero (the old plan
  has not been billed) and `new_plan_charge` covers days after `trial_end`
  within the current period. `is_trial` is true.
- Outside a trial, `old_plan_credit` prorates the old plan's `fixed_fee` and
  `new_plan_charge` prorates the new plan's `fixed_fee` over the same remaining
  days.
- `net_amount = new_plan_charge - old_plan_credit`. A positive net is an
  `amount_due`; a negative net is a `credit_due`.
- `is_upgrade` / `is_downgrade` compare the plans' recurring fixed fees.

`change_plan(new_plan, as_of=..., rounding=...)` returns
`(updated_subscription, proration_result)` without mutating the original.
Changing plans with different currencies raises `CurrencyMismatchError`; an
`as_of` outside `[period_start, period_end]` raises `ProrationError`.

```python
from datetime import date

enterprise = PricingPlan.per_unit("ent", "Enterprise", "0.10", fixed_fee="100.00")
result = sub.prorate_change(enterprise, as_of=date(2026, 1, 16))
result.old_plan_credit   # prorated credit for the old plan
result.new_plan_charge   # prorated charge for the new plan
result.net_amount        # new charge minus old credit
```

## Structured Errors

All errors derive from `BillingError` (which derives from
`FlowForgeError`) and carry a stable `code`, a human-readable message, and a
`details` mapping:

| Error | When raised |
| --- | --- |
| `BillingValidationError` | General invalid billing input |
| `UnsupportedCurrencyError` | Unknown or malformed currency |
| `CurrencyMismatchError` | Combining amounts in different currencies |
| `InvalidRoundingModeError` | Unknown decimal rounding mode |
| `PricingPlanError` | Invalid plan, tier, quantity, or pricing model |
| `RatingError` | Invalid rating inputs or mixed accounts |
| `InvalidDiscountError` | Invalid discount or coupon definition |
| `CouponError` | Inactive, expired, exhausted, or ineligible coupon |
| `InvalidTaxRateError` | Tax rate outside 0-100 |
| `TaxRegionNotFoundError` | No matching region rate or default |
| `InvoiceValidationError` | Invalid invoice or line input |
| `InvalidInvoiceStateError` | Operation disallowed in current status |
| `InvalidInvoiceTransitionError` | Disallowed status transition |
| `InvoicePaymentError` | Invalid payment input |
| `OverpaymentError` | Payment exceeds the outstanding balance |
| `CreditValidationError` | Invalid credit grant or consumption |
| `InsufficientCreditsError` | Not enough unexpired credits |
| `SubscriptionValidationError` | Invalid period, interval, or trial |
| `ProrationError` | Invalid proration date or result |

## Testing

The billing test suite uses only `unittest` and is split by module:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_billing_*.py'
```
