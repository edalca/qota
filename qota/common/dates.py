# Copyright (c) 2026, Edwin Carrillo and contributors
# For license information, please see license.txt

"""Institutional local timezone and calendar utilities shared across Qota modules."""

from __future__ import annotations

import calendar
from datetime import date, datetime

from frappe.utils import add_days, cint, getdate, now_datetime


def local_now() -> datetime:
	"""Return the current naive datetime in the institutional site timezone."""
	return now_datetime()


def local_today() -> date:
	"""Return the current date in the institutional site timezone."""
	return getdate(local_now())


def format_period_mm_yyyy(date_val: date | datetime | str) -> str:
	"""Format a date/datetime value into uniform MM-YYYY period notation."""
	dt = getdate(date_val)
	return f"{dt.month:02d}-{dt.year:04d}"


def add_months_anchored(
	base_date: date | datetime | str,
	months: int,
	anchor_day: int | None = None,
) -> date:
	"""Advance base_date by whole months while anchoring the day-of-month without drift.

	For example, anchoring day 31 from Jan 31 advances to Feb 28/29 (+1) and Mar 31 (+2).
	"""
	dt = getdate(base_date)
	day_anchor = cint(anchor_day) if anchor_day is not None else dt.day
	day_anchor = max(1, min(31, day_anchor))

	total_months = (dt.year * 12 + (dt.month - 1)) + cint(months)
	target_year, target_month_idx = divmod(total_months, 12)
	target_month = target_month_idx + 1
	max_day = calendar.monthrange(target_year, target_month)[1]
	return date(target_year, target_month, min(day_anchor, max_day))


def real_period_days(period_start: date | datetime | str, period_end: date | datetime | str) -> int:
	"""Return the exact elapsed calendar days for half-open interval [period_start, period_end)."""
	start_dt = getdate(period_start)
	end_dt = getdate(period_end)
	if end_dt < start_dt:
		raise ValueError("period_end cannot be earlier than period_start.")
	return (end_dt - start_dt).days


def compute_down_payment_expiration(
	base_dt: datetime | date | str,
	validity_days: int,
) -> datetime:
	"""Compute down payment reservation expiration in institutional calendar days.

	0 days expires at 23:59:59 of the same local calendar day.
	N days expires at 23:59:59 of base_date + N calendar days.
	"""
	days = cint(validity_days)
	if days < 0:
		raise ValueError("validity_days cannot be negative.")
	target_date = add_days(getdate(base_dt), days)
	return datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59)


compute_validity_expiration = compute_down_payment_expiration
