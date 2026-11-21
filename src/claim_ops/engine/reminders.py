"""Follow-up and refund settlement reminder planner."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from claim_ops.models import DisputeCase, FollowupReminder


def add_business_days(start: datetime, business_days: int) -> datetime:
    """Return a datetime advanced by the given number of business days (Mon-Fri)."""
    current = start
    remaining = max(0, business_days)
    while remaining > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:  # 0=Mon .. 4=Fri
            remaining -= 1
    return current


def _to_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReminderPlanner:
    """Builds scheduled follow-up and settlement check reminders for a DisputeCase."""

    @staticmethod
    def build_settlement_reminder(
        case: DisputeCase,
        now: datetime | None = None,
    ) -> FollowupReminder:
        """Create a +7 business day reminder to verify actual refund settlement."""
        base = now or datetime.now(timezone.utc)
        due = add_business_days(base, 7)
        order_label = case.order_id or case.merchant or case.id
        return FollowupReminder(
            id=f"rem-{uuid4().hex[:10]}",
            case_id=case.id,
            title=f"核查退款实际到账（{order_label}，+7 个工作日）",
            due_at=_to_iso_utc(due),
            status="scheduled",
            preauth_enabled=False,
            preauth_used=False,
            idempotency_key=f"settlement:{case.id}:check",
            thread_id=case.primary_thread_id,
            recipient=case.support_recipient,
        )

    @staticmethod
    def build_initial_reminders(
        case: DisputeCase,
        now: datetime | None = None,
    ) -> list[FollowupReminder]:
        """Create initial follow-up reminder (+3 days) and settlement reminder (+7 business days if refund approved)."""
        base = now or datetime.now(timezone.utc)
        order_label = case.order_id or case.merchant or case.id

        reminders: list[FollowupReminder] = [
            FollowupReminder(
                id=f"rem-{uuid4().hex[:10]}",
                case_id=case.id,
                title=f"跟进客服回复（{order_label}，+3 天）",
                due_at=_to_iso_utc(base + timedelta(days=3)),
                status="scheduled",
                preauth_enabled=False,
                preauth_used=False,
                idempotency_key=f"followup:{case.id}:initial-check",
                thread_id=case.primary_thread_id,
                recipient=case.support_recipient,
            )
        ]

        if case.milestones.refund_approved in ("full", "partial"):
            reminders.append(ReminderPlanner.build_settlement_reminder(case, now=base))

        return reminders
