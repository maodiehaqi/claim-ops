"""Outbound confirmation gates, idempotent dispatch, and one-time pre-authorized follow-up."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from claim_ops.db import Database
from claim_ops.mail.base import MailProvider
from claim_ops.models import (
    DisputeCase,
    DraftMessage,
    FollowupReminder,
    InterventionReason,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_email(addr: str | None) -> str:
    if not addr:
        return ""
    raw = addr.strip()
    if "<" in raw and ">" in raw:
        raw = raw.split("<", 1)[1].split(">", 1)[0]
    return raw.strip().lower()


class OutboundGuard:
    """Programmatic confirmation gate for all outbound communication.

    LLMs and automated rules NEVER send outbound emails directly; every send
    must pass through these programmatic checks.
    """

    SENSITIVE_KEYWORDS: tuple[str, ...] = (
        "bank",
        "statement",
        "card",
        "visa",
        "mastercard",
        "passport",
        "id_card",
        "identity",
        "ssn",
        "billing_statement",
        "chargeback",
        "银行",
        "账单",
        "流水",
        "卡号",
        "身份证",
        "证件",
    )

    def is_sensitive_attachment(self, attachments: list[str] | None) -> bool:
        if not attachments:
            return False
        for item in attachments:
            lowered = str(item).lower()
            if any(kw in lowered for kw in self.SENSITIVE_KEYWORDS):
                return True
        return False

    def evaluate_confirmation_requirement(
        self,
        case: DisputeCase,
        draft: DraftMessage,
        *,
        has_sent_before: bool = False,
        has_sensitive_evidence: bool = False,
    ) -> tuple[bool, InterventionReason | None, str]:
        """Determine whether sending this draft requires explicit user confirmation."""
        prior_recipient = _normalize_email(case.support_recipient)
        draft_recipient = _normalize_email(draft.recipient)

        # 1. First outbound contact ALWAYS requires explicit user confirmation.
        if not has_sent_before and not case.primary_thread_id:
            return (
                True,
                InterventionReason.FIRST_OUTBOUND_CONTACT,
                "First outbound contact to support requires user confirmation with full preview.",
            )

        # 2. Recipient change ALWAYS requires explicit user confirmation.
        if prior_recipient and draft_recipient and prior_recipient != draft_recipient:
            return (
                True,
                InterventionReason.RECIPIENT_CHANGE,
                f"Recipient changed from '{case.support_recipient}' to '{draft.recipient}'; user confirmation required.",
            )

        # 3. Attaching sensitive material ALWAYS requires explicit user confirmation.
        if has_sensitive_evidence or self.is_sensitive_attachment(draft.attachments):
            return (
                True,
                InterventionReason.SENSITIVE_MATERIAL,
                "Draft includes sensitive attachments or material; user confirmation required.",
            )

        # 4. Respect explicit confirmation flag on draft.
        if draft.requires_confirmation:
            reason_enum: InterventionReason | None = None
            if draft.confirmation_reason:
                try:
                    reason_enum = InterventionReason(draft.confirmation_reason)
                except ValueError:
                    reason_enum = None
            return (
                True,
                reason_enum or InterventionReason.FIRST_OUTBOUND_CONTACT,
                draft.confirmation_reason or "Draft is marked as requiring user confirmation.",
            )

        return (False, None, "")

    def build_preview(
        self,
        draft: DraftMessage,
        reason: InterventionReason | None = None,
    ) -> dict[str, Any]:
        """Build a full user-reviewable preview of an outbound draft."""
        fact_check_data = (
            draft.fact_check.model_dump()
            if hasattr(draft.fact_check, "model_dump")
            else draft.fact_check
        )
        return {
            "draft_id": draft.id,
            "case_id": draft.case_id,
            "channel_type": draft.channel_type,
            "recipient": draft.recipient,
            "subject": draft.subject,
            "body": draft.body,
            "attachments": list(draft.attachments),
            "thread_id": draft.thread_id,
            "fact_check": fact_check_data,
            "requires_confirmation": draft.requires_confirmation,
            "confirmation_reason": (
                reason.value if reason is not None else draft.confirmation_reason
            ),
            "idempotency_key": draft.idempotency_key,
            "generated_by": draft.generated_by,
        }


class DispatchService:
    """Idempotent outbound dispatch with confirmation gates and one-time follow-up."""

    def __init__(
        self,
        db: Database,
        mail: MailProvider,
        guard: OutboundGuard | None = None,
    ) -> None:
        self.db = db
        self.mail = mail
        self.guard = guard or OutboundGuard()

    def send_draft(
        self,
        case: DisputeCase,
        draft: DraftMessage,
        *,
        user_confirmed: bool = False,
        has_sent_before: bool = False,
        has_sensitive_evidence: bool = False,
    ) -> dict[str, Any]:
        """Send a draft email with strict idempotency and confirmation gating."""
        # 1. Strict idempotency check BEFORE calling mail.send_email()
        if self.db.has_sent_key(draft.idempotency_key):
            existing_id = self.db.get_sent_message_id(draft.idempotency_key) or draft.sent_message_id
            return {
                "sent": False,
                "deduplicated": True,
                "message_id": existing_id,
                "draft_id": draft.id,
            }

        # 2. Programmatic confirmation gate
        requires_confirm, reason, detail = self.guard.evaluate_confirmation_requirement(
            case,
            draft,
            has_sent_before=has_sent_before,
            has_sensitive_evidence=has_sensitive_evidence,
        )
        preview = self.guard.build_preview(draft, reason)

        if requires_confirm and not user_confirmed:
            return {
                "sent": False,
                "deduplicated": False,
                "requires_confirmation": True,
                "reason": reason.value if reason is not None else draft.confirmation_reason,
                "detail": detail,
                "preview": preview,
                "draft_id": draft.id,
            }

        # 3. Perform outbound send
        sent_msg = self.mail.send_email(
            to=draft.recipient,
            subject=draft.subject,
            body=draft.body,
            thread_id=draft.thread_id,
            attachments=list(draft.attachments),
        )

        # 4. Record idempotency key & persist sent draft state
        self.db.record_sent_key(draft.idempotency_key, sent_msg.id)
        updated_draft = draft.model_copy(
            update={
                "status": "sent",
                "sent_message_id": sent_msg.id,
                "thread_id": sent_msg.thread_id,
                "sent_at": sent_msg.date or _utc_now(),
            }
        )
        self.db.save_draft(updated_draft)

        return {
            "sent": True,
            "deduplicated": False,
            "requires_confirmation": False,
            "message_id": sent_msg.id,
            "thread_id": sent_msg.thread_id,
            "message": sent_msg,
            "draft": updated_draft,
            "draft_id": updated_draft.id,
            "preview": preview,
        }

    def execute_preauthorized_followup(
        self,
        case: DisputeCase,
        followup: FollowupReminder,
        *,
        subject: str | None = None,
        body: str | None = None,
    ) -> dict[str, Any]:
        """Execute a one-time pre-authorized routine follow-up AT MOST ONCE.

        Sends only in the original thread_id to the original support recipient.
        Any retry or second invocation returns {"sent": False, "already_executed": True}.
        """
        # 1. Strict one-time & idempotency guard
        if (
            followup.preauth_used
            or followup.status == "executed"
            or self.db.has_sent_key(followup.idempotency_key)
        ):
            existing_id = self.db.get_sent_message_id(followup.idempotency_key)
            return {
                "sent": False,
                "already_executed": True,
                "deduplicated": True,
                "message_id": existing_id,
                "followup_id": followup.id,
            }

        # 2. Must have explicit pre-authorization enabled
        if not followup.preauth_enabled:
            return {
                "sent": False,
                "already_executed": False,
                "requires_confirmation": True,
                "error": "One-time routine follow-up is not pre-authorized by the user.",
                "followup_id": followup.id,
            }

        # 3. Must stay on original thread_id and original recipient
        recipient = followup.recipient or case.support_recipient
        thread_id = followup.thread_id or case.primary_thread_id
        if not recipient or not thread_id:
            return {
                "sent": False,
                "already_executed": False,
                "error": "Cannot execute routine follow-up without an established original thread_id and recipient.",
                "followup_id": followup.id,
            }

        if (
            case.support_recipient
            and _normalize_email(recipient) != _normalize_email(case.support_recipient)
        ):
            return {
                "sent": False,
                "already_executed": False,
                "requires_confirmation": True,
                "reason": InterventionReason.RECIPIENT_CHANGE.value,
                "error": "Follow-up recipient differs from original support recipient; user confirmation required.",
                "followup_id": followup.id,
            }

        # 4. Build default routine follow-up message
        order_ref = case.order_id or case.id
        merchant_name = case.merchant or "Support Team"
        amount_str = (
            f"{case.currency} {case.amount:.2f}"
            if case.amount is not None
            else "the disputed charge"
        )
        final_subject = subject or (
            f"Re: Refund Request Follow-up - {merchant_name} ({order_ref})"
        )
        final_body = body or (
            f"Hello {merchant_name} Support,\n\n"
            f"I am following up on my previous refund request regarding order/invoice "
            f"{order_ref} ({amount_str}, charged on {case.charge_date or 'N/A'}).\n"
            f"Could you please share an update on the refund review status?\n\n"
            f"Thank you for your assistance.\n"
        )

        # 5. Send in original thread to original recipient (no attachments)
        sent_msg = self.mail.send_email(
            to=recipient,
            subject=final_subject,
            body=final_body,
            thread_id=thread_id,
            attachments=[],
        )

        # 6. Mark as used/executed & record idempotency key
        now = _utc_now()
        self.db.record_sent_key(followup.idempotency_key, sent_msg.id)
        updated_followup = followup.model_copy(
            update={
                "preauth_used": True,
                "status": "executed",
                "thread_id": sent_msg.thread_id,
                "recipient": recipient,
                "executed_at": now,
            }
        )
        self.db.save_followup(updated_followup)

        return {
            "sent": True,
            "already_executed": False,
            "deduplicated": False,
            "message_id": sent_msg.id,
            "thread_id": sent_msg.thread_id,
            "message": sent_msg,
            "followup": updated_followup,
            "followup_id": updated_followup.id,
        }
