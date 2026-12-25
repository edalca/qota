# QOTA

QOTA is a service administration, billing and collections application for
community water boards and other service providers. It connects the
subscriber's contract and service history with the amounts billed, the
payments received and the funds held in cash or bank accounts.

## Main features

### Service Management

Register subscribers and premises, assign services by contract and maintain
their activation dates, plans, meters and status history. Manage service
categories, benefits, incidents, suspensions and reconnections.

### Billing

Set billing calendars, reading windows and rates. Combine fixed and metered
services on a monthly bill, apply discounts, issue connection and other
charges, review missing periods and correct historical billing.

### Collections

Track outstanding obligations, record cash, bank deposit and card payments,
and apply advances and available credit. Manage repayment agreements and
review account statements, overdue balances and daily collections.

### Treasury

Optionally manage cash sessions, main cash and bank balances, transfers,
income, expenses and fund advances. Reconcile cash counts and bank statements
and review outstanding settlements and differences.

## Requirements

- A Frappe v16 Bench with Python 3.14 or later and a MariaDB site.
- Bench workers, Redis and the scheduler for background processing.
- wkhtmltopdf for the standard PDF print formats.

QOTA runs on Frappe alone. No additional Frappe application is required.

## Basic installation with Bench

From your Bench directory, replace `example.localhost` with your site name.

```bash
bench get-app https://github.com/edalca/qota.git --branch version-16
bench --site example.localhost install-app qota
bench build --app qota
bench compile-po-to-mo --app qota
```

## License

QOTA is distributed under the [MIT License](license.txt).
