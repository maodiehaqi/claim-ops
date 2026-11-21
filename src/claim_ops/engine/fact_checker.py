"""Deterministic fact checker for outbound refund drafts.

Ensures every outbound draft strictly matches verified case & evidence facts
and flags any missing, conflicting, or fabricated order IDs, amounts, dates,
or cancellation references.
"""

from __future__ import annotations

import re
from typing import Any

from claim_ops.engine.extractor import (
    CANCEL_REF_TOKEN_RE,
    DAY_MONTH_YEAR_RE,
    GPA_ORDER_RE,
    ISO_DATE_RE,
    MONTH_NAME_DATE_RE,
    STRIPE_INV_RE,
    SUFFIX_AMOUNT_RE,
    SYMBOL_AMOUNT_RE,
    parse_date_to_iso,
)
from claim_ops.models import DisputeCase, EvidenceItem, FactCheckResult

# Additional standalone numeric amount pattern (e.g. "Amount: 20.00")
BARE_DECIMAL_AMOUNT_RE = re.compile(
    r"(?:amount|total|price|refund|charged?)\s*(?:of\s*)?[:\-]?\s*([\$¥￥€£])?\s*(\d+(?:,\d{3})*\.\d{2})\b",
    re.IGNORECASE,
)


def _extract_all_dates_from_text(text: str) -> list[tuple[str, str]]:
    """Return list of (raw_match, iso_yyyy_mm_dd) for all dates found in text."""
    results: list[tuple[str, str]] = []
    seen_spans: list[tuple[int, int]] = []

    for pattern in (ISO_DATE_RE, MONTH_NAME_DATE_RE, DAY_MONTH_YEAR_RE):
        for m in pattern.finditer(text):
            start, end = m.span()
            if any(not (end <= s or start >= e) for s, e in seen_spans):
                continue
            raw = m.group(0)
            iso = parse_date_to_iso(raw)
            if iso:
                seen_spans.append((start, end))
                results.append((raw, iso))
    return results


def _extract_all_amounts_from_text(text: str) -> list[tuple[str, float]]:
    """Return list of (raw_match, float_amount) for all currency amounts in text."""
    results: list[tuple[str, float]] = []
    seen_spans: list[tuple[int, int]] = []

    for pattern, group_idx in (
        (SYMBOL_AMOUNT_RE, 2),
        (SUFFIX_AMOUNT_RE, 1),
        (BARE_DECIMAL_AMOUNT_RE, 2),
    ):
        for m in pattern.finditer(text):
            start, end = m.span()
            if any(not (end <= s or start >= e) for s, e in seen_spans):
                continue
            try:
                val = round(float(m.group(group_idx).replace(",", "")), 2)
                seen_spans.append((start, end))
                results.append((m.group(0).strip(), val))
            except ValueError:
                continue
    return results


class FactChecker:
    """Rule-based verifier comparing draft text against verified DisputeCase & EvidenceItem facts."""

    @staticmethod
    def verify_draft(
        case: DisputeCase,
        draft_body: str,
        evidence: list[EvidenceItem] | None = None,
    ) -> FactCheckResult:
        """Verify that draft_body accurately cites verified case facts with no conflicts."""
        body = draft_body or ""
        body_lower = body.lower()
        ev_list = evidence or []

        checked_fields: dict[str, Any] = {}
        mismatches: list[str] = []

        # --- Collect verified ground truth from case + evidence ---
        verified_order_ids: set[str] = set()
        verified_amounts: set[float] = set()
        verified_dates: set[str] = set()
        verified_cancel_refs: set[str] = set()

        if case.order_id:
            verified_order_ids.add(case.order_id.upper())
        if case.amount is not None:
            verified_amounts.add(round(float(case.amount), 2))
        if case.charge_date:
            iso_cd = parse_date_to_iso(case.charge_date) or case.charge_date
            verified_dates.add(iso_cd)
        if case.cancellation_date:
            iso_cand = parse_date_to_iso(case.cancellation_date) or case.cancellation_date
            verified_dates.add(iso_cand)
        if case.cancellation_ref:
            verified_cancel_refs.add(case.cancellation_ref.upper())
        if case.milestones.refund_approved_amount is not None:
            verified_amounts.add(round(float(case.milestones.refund_approved_amount), 2))

        for ev in ev_list:
            facts = ev.extracted_facts or {}
            ev_oid = facts.get("order_id")
            if isinstance(ev_oid, str) and ev_oid.strip():
                verified_order_ids.add(ev_oid.strip().upper())

            ev_amt = facts.get("amount")
            if ev_amt is not None:
                try:
                    verified_amounts.add(round(float(ev_amt), 2))
                except (TypeError, ValueError):
                    pass

            for d_key in ("date", "charge_date", "cancellation_date"):
                d_val = facts.get(d_key)
                if isinstance(d_val, str) and d_val.strip():
                    iso_d = parse_date_to_iso(d_val)
                    if iso_d:
                        verified_dates.add(iso_d)

            if ev.date:
                iso_ev_d = parse_date_to_iso(ev.date)
                if iso_ev_d:
                    verified_dates.add(iso_ev_d)

            ev_cref = facts.get("cancellation_ref")
            if isinstance(ev_cref, str) and ev_cref.strip():
                verified_cancel_refs.add(ev_cref.strip().upper())

        # --- 1. Check Order ID ---
        if case.order_id:
            present = case.order_id.lower() in body_lower
            checked_fields["order_id"] = {
                "expected": case.order_id,
                "matched": present,
            }
            if not present:
                mismatches.append(f"Draft is missing verified order_id: {case.order_id}")

        found_order_ids: list[str] = []
        for pat in (GPA_ORDER_RE, STRIPE_INV_RE):
            for m in pat.finditer(body):
                oid = m.group(1).upper()
                if oid not in found_order_ids:
                    found_order_ids.append(oid)

        for found_oid in found_order_ids:
            if verified_order_ids and found_oid not in verified_order_ids:
                mismatches.append(
                    f"Conflicting or unverified order ID in draft: {found_oid} "
                    f"(verified: {', '.join(sorted(verified_order_ids))})"
                )

        # --- 2. Check Amount ---
        found_amounts = _extract_all_amounts_from_text(body)
        found_amount_vals = [val for _, val in found_amounts]

        if case.amount is not None:
            expected_amt = round(float(case.amount), 2)
            amt_matched = expected_amt in found_amount_vals
            if not amt_matched:
                # Also accept exact bare decimal string like "20.00"
                formatted = f"{expected_amt:.2f}"
                if re.search(rf"(?<!\d){re.escape(formatted)}(?!\d)", body):
                    amt_matched = True
            checked_fields["amount"] = {
                "expected": expected_amt,
                "currency": case.currency,
                "matched": amt_matched,
            }
            if not amt_matched:
                mismatches.append(
                    f"Draft is missing verified amount: {expected_amt:.2f} {case.currency}"
                )

        for raw_amt, val in found_amounts:
            if verified_amounts and val not in verified_amounts:
                mismatches.append(
                    f"Conflicting or unverified amount in draft: {raw_amt} "
                    f"(verified: {', '.join(f'{a:.2f}' for a in sorted(verified_amounts))})"
                )

        # --- 3. Check Charge Date & Other Dates ---
        found_dates = _extract_all_dates_from_text(body)
        found_iso_dates = {iso for _, iso in found_dates}

        if case.charge_date:
            expected_cd = parse_date_to_iso(case.charge_date) or case.charge_date
            date_matched = expected_cd in found_iso_dates
            checked_fields["charge_date"] = {
                "expected": expected_cd,
                "matched": date_matched,
            }
            if not date_matched:
                mismatches.append(f"Draft is missing verified charge_date: {expected_cd}")

        for raw_date, iso_date in found_dates:
            if verified_dates and iso_date not in verified_dates:
                mismatches.append(
                    f"Conflicting or unverified date in draft: {raw_date} ({iso_date}) "
                    f"(verified: {', '.join(sorted(verified_dates))})"
                )

        # --- 4. Check Cancellation Reference ---
        if case.cancellation_ref:
            cref_present = case.cancellation_ref.lower() in body_lower
            checked_fields["cancellation_ref"] = {
                "expected": case.cancellation_ref,
                "matched": cref_present,
            }
            if not cref_present:
                mismatches.append(
                    f"Draft is missing verified cancellation_ref: {case.cancellation_ref}"
                )

        for m in CANCEL_REF_TOKEN_RE.finditer(body):
            found_cref = m.group(1).upper()
            if verified_cancel_refs and found_cref not in verified_cancel_refs:
                mismatches.append(
                    f"Conflicting or unverified cancellation reference in draft: {found_cref} "
                    f"(verified: {', '.join(sorted(verified_cancel_refs))})"
                )

        return FactCheckResult(
            passed=len(mismatches) == 0,
            checked_fields=checked_fields,
            mismatches=mismatches,
        )
