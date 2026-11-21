"""Core dispute lifecycle workflow engine for ClaimOps."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from claim_ops.ai.service import AIService
from claim_ops.channels.google_play import GooglePlayRouter
from claim_ops.channels.stripe import StripeRouter
from claim_ops.db import Database
from claim_ops.engine.chargeback import ChargebackBuilder
from claim_ops.engine.dispatch import DispatchService, OutboundGuard
from claim_ops.engine.extractor import (
    classify_support_reply_rules,
    extract_email_facts,
    parse_user_description,
)
from claim_ops.engine.fact_checker import FactChecker
from claim_ops.knowledge.loader import KnowledgeBase
from claim_ops.mail.base import MailProvider
from claim_ops.models import (
    CaseEvent,
    CaseStatus,
    Channel,
    DisputeCase,
    DisputeType,
    DraftMessage,
    EmailMessage,
    EvidenceItem,
    FollowupReminder,
    InterventionReason,
    InterventionRecord,
    OrderCandidate,
    PortalRecommendation,
    SupportIntent,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _future_iso(*, hours: int = 72) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _extract_email_address(sender: str | None) -> str:
    if not sender:
        return ""
    m = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", sender)
    return m.group(1) if m else sender.strip()


def _snippet(text: str | None, max_len: int = 240) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3] + "..."


def _format_amount(amount: float | None, currency: str = "USD") -> str:
    if amount is None:
        return "N/A"
    symbol = "$" if currency.upper() == "USD" else ""
    return f"{symbol}{amount:.2f} {currency.upper()}"


def _render_initial_draft_rules(
    case: DisputeCase,
    portal: PortalRecommendation,
    channel_type: str,
) -> tuple[str, str]:
    """Deterministic rule-based initial refund request draft grounded in verified case facts."""
    merchant = case.merchant or portal.merchant or "Support Team"
    order_ref = case.order_id or "N/A"
    amount_str = _format_amount(case.amount, case.currency)
    charge_date = case.charge_date or "N/A"

    reason_map = {
        DisputeType.CHARGED_AFTER_CANCEL: (
            "I was charged after canceling my subscription."
        ),
        DisputeType.DUPLICATE_CHARGE: (
            "I was charged multiple times / billed in duplicate for the same subscription."
        ),
        DisputeType.SERVICE_UNAVAILABLE: (
            "The paid subscription service was unavailable and not delivered as promised."
        ),
        DisputeType.UNAUTHORIZED_OR_OTHER: (
            "I am disputing an unexpected subscription charge on my account."
        ),
    }
    reason_line = reason_map.get(
        case.dispute_type, reason_map[DisputeType.CHARGED_AFTER_CANCEL]
    )

    subject = f"Refund Request - {merchant} ({amount_str}, {order_ref})"

    lines = [
        f"Hello {merchant} Support,",
        "",
        f"I am writing to request a full refund for a recent subscription charge. {reason_line}",
        "",
        "Verified Order & Billing Details:",
        f"- Merchant / Product: {merchant}",
        f"- Order / Invoice ID: {order_ref}",
        f"- Amount Charged: {amount_str}",
        f"- Charge Date: {charge_date}",
    ]
    if case.cancellation_ref:
        lines.append(f"- Cancellation Reference: {case.cancellation_ref}")
    if case.cancellation_date:
        lines.append(f"- Cancellation Date: {case.cancellation_date}")

    lines.extend(
        [
            "",
            "Please confirm that recurring billing is canceled and issue a full refund of "
            f"{amount_str} back to the original payment method.",
            "",
            "Thank you for your prompt assistance.",
        ]
    )
    if channel_type == "web_form":
        lines.extend(["", f"(Prepared for official portal submission: {portal.portal_url})"])

    return subject, "\n".join(lines)


def _render_reply_draft_rules(
    case: DisputeCase,
    intent: SupportIntent,
    reply_msg: EmailMessage,
    portal: PortalRecommendation,
    analysis: dict[str, Any],
) -> tuple[str, str]:
    """Deterministic rule-based next-round reply draft grounded strictly in verified facts."""
    merchant = case.merchant or portal.merchant or "Support Team"
    order_ref = case.order_id or "N/A"
    amount_str = _format_amount(case.amount, case.currency)
    base_subject = reply_msg.subject or f"Refund Request - {merchant} ({order_ref})"
    subject = base_subject if base_subject.lower().startswith("re:") else f"Re: {base_subject}"

    if intent == SupportIntent.REQUEST_EVIDENCE:
        lines = [
            f"Hello {merchant} Support,",
            "",
            "Thank you for your reply. Below are the verified details you requested:",
            f"- Order / Invoice ID: {order_ref}",
            f"- Amount Charged: {amount_str}",
            f"- Charge Date: {case.charge_date or 'N/A'}",
        ]
        if case.cancellation_ref:
            lines.append(f"- Cancellation Reference: {case.cancellation_ref}")
        if case.cancellation_date:
            lines.append(f"- Cancellation Date: {case.cancellation_date}")
        lines.extend(
            [
                "",
                f"As confirmed above, the charge of {amount_str} is eligible for a full refund. "
                "Please proceed with the full refund and confirm once processed.",
                "",
                "Best regards,",
            ]
        )
        return subject, "\n".join(lines)

    if intent == SupportIntent.REDIRECT:
        target = analysis.get("redirect_target") or portal.handler
        lines = [
            f"Hello {target},",
            "",
            "I am following up regarding a refund request that was redirected to your team.",
            f"- Merchant: {merchant}",
            f"- Order / Invoice ID: {order_ref}",
            f"- Amount Charged: {amount_str}",
            f"- Charge Date: {case.charge_date or 'N/A'}",
        ]
        if case.cancellation_ref:
            lines.append(f"- Cancellation Reference: {case.cancellation_ref}")
        if case.cancellation_date:
            lines.append(f"- Cancellation Date: {case.cancellation_date}")
        lines.extend(
            [
                "",
                f"Please review this verified evidence and process a full refund of {amount_str}.",
                "",
                "Best regards,",
            ]
        )
        return f"Refund Request (Redirected) - {merchant} ({order_ref})", "\n".join(lines)

    if intent == SupportIntent.PARTIAL_REFUND_OFFER:
        offered = analysis.get("offered_amount")
        offered_str = (
            _format_amount(offered, case.currency) if offered is not None else "a partial refund"
        )
        lines = [
            f"Hello {merchant} Support,",
            "",
            f"Thank you for offering {offered_str}. However, because the subscription was "
            f"canceled prior to the charge ({case.cancellation_date or 'see record'}, "
            f"Ref: {case.cancellation_ref or 'on file'}), I am requesting a full refund of "
            f"{amount_str} for order/invoice {order_ref} charged on {case.charge_date or 'N/A'}.",
            "",
            "Please confirm if you can approve the full refund to the original payment method.",
            "",
            "Best regards,",
        ]
        return subject, "\n".join(lines)

    if intent == SupportIntent.REFUSAL:
        lines = [
            f"Hello {merchant} Support,",
            "",
            "I respectfully request a supervisor review of this refund decision based on the "
            "following verified records:",
            f"- Order / Invoice ID: {order_ref}",
            f"- Amount Charged: {amount_str}",
            f"- Charge Date: {case.charge_date or 'N/A'}",
        ]
        if case.cancellation_ref:
            lines.append(f"- Cancellation Reference: {case.cancellation_ref}")
        if case.cancellation_date:
            lines.append(f"- Cancellation Date: {case.cancellation_date}")
        lines.extend(
            [
                "",
                "If this cannot be resolved directly, I will need to escalate the dispute "
                "through the platform or my card issuer with the complete evidence record.",
                "",
                "Best regards,",
            ]
        )
        return subject, "\n".join(lines)

    # Default / OTHER
    lines = [
        f"Hello {merchant} Support,",
        "",
        f"Thank you for your update regarding order/invoice {order_ref} ({amount_str}, "
        f"charged on {case.charge_date or 'N/A'}). Could you please confirm the current status "
        "of my full refund request?",
        "",
        "Best regards,",
    ]
    return subject, "\n".join(lines)


class DisputeWorkflow:
    """End-to-end subscription refund dispute orchestration engine."""

    def __init__(
        self,
        db: Database,
        mail: MailProvider,
        kb: KnowledgeBase,
        ai_service: AIService | None = None,
    ) -> None:
        self.db = db
        self.mail = mail
        self.kb = kb
        self.ai_service = ai_service
        self.guard = OutboundGuard()
        self.dispatch = DispatchService(db=db, mail=mail, guard=self.guard)
        self.chargeback = ChargebackBuilder()

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _require_case(self, case_id: str) -> DisputeCase:
        case = self.db.get_case(case_id)
        if case is None:
            raise ValueError(f"Dispute case not found: {case_id}")
        return case

    def _log_event(
        self,
        case_id: str,
        event_type: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> CaseEvent:
        event = CaseEvent(
            id=f"evt-{uuid.uuid4().hex[:12]}",
            case_id=case_id,
            event_type=event_type,
            summary=summary,
            details=details or {},
            created_at=_utc_now(),
        )
        return self.db.add_event(event)

    def _add_intervention_if_not_open(
        self,
        case_id: str,
        reason: InterventionReason,
        reason_label: str,
        detail: str,
        required_action: str,
        *,
        resolved: bool = False,
        user_choice: str | None = None,
    ) -> InterventionRecord:
        if not resolved:
            for existing in self.db.list_interventions(case_id):
                if existing.reason == reason and not existing.resolved:
                    return existing
        now = _utc_now()
        record = InterventionRecord(
            id=f"int-{uuid.uuid4().hex[:12]}",
            case_id=case_id,
            reason=reason,
            reason_label=reason_label,
            detail=detail,
            required_action=required_action,
            resolved=resolved,
            user_choice=user_choice,
            created_at=now,
            resolved_at=now if resolved else None,
        )
        return self.db.add_intervention(record)

    def _resolve_open_interventions(
        self,
        case_id: str,
        reasons: tuple[InterventionReason, ...],
        user_choice: str,
    ) -> list[str]:
        resolved_ids: list[str] = []
        for rec in self.db.list_interventions(case_id):
            if rec.reason in reasons and not rec.resolved:
                updated = self.db.resolve_intervention(rec.id, user_choice)
                if updated is not None:
                    resolved_ids.append(updated.id)
        return resolved_ids

    def _email_to_evidence(
        self,
        case_id: str,
        msg: EmailMessage,
        category: str,
        facts: dict[str, Any] | None = None,
    ) -> EvidenceItem:
        permalink = msg.permalink or self.mail.get_permalink(msg.id)
        extracted = dict(facts or {})
        # Ensure enum values in extracted_facts are JSON-serializable strings
        for k, v in list(extracted.items()):
            if hasattr(v, "value"):
                extracted[k] = v.value
        is_sensitive = bool(
            extracted.get("is_sensitive")
            or self.guard.is_sensitive_attachment(msg.attachments)
        )
        item = EvidenceItem(
            id=f"ev-{uuid.uuid4().hex[:12]}",
            case_id=case_id,
            email_id=msg.id,
            thread_id=msg.thread_id,
            permalink=permalink,
            subject=msg.subject,
            sender=msg.sender,
            date=msg.date,
            category=category,
            snippet=_snippet(msg.body),
            extracted_facts=extracted,
            attachments=list(msg.attachments),
            is_sensitive=is_sensitive,
        )
        return self.db.add_evidence(item)

    def _enrich_email_facts(self, msg: EmailMessage) -> dict[str, Any]:
        facts = extract_email_facts(msg, self.kb)
        if GooglePlayRouter.is_google_play_email(msg):
            facts["channel"] = Channel.GOOGLE_PLAY
            gpa = GooglePlayRouter.extract_gpa_order_id(
                f"{msg.subject}\n{msg.body}"
            )
            if gpa:
                facts["order_id"] = gpa
            m_key, m_name = GooglePlayRouter.identify_merchant(msg, self.kb)
            if m_key:
                facts["merchant_key"] = m_key
            if m_name and m_name != "Unknown Google Play App":
                facts["merchant"] = m_name
        elif StripeRouter.is_stripe_email(msg):
            facts["channel"] = Channel.STRIPE
            m_key, m_name = StripeRouter.identify_merchant(msg, self.kb)
            if m_key:
                facts["merchant_key"] = m_key
            if m_name:
                facts["merchant"] = m_name
        return facts

    def _is_message_relevant_to_target(
        self,
        msg: EmailMessage,
        facts: dict[str, Any],
        *,
        merchant_key: str | None,
        merchant_hints: list[str],
        order_id_hint: str | None,
        channel_hints: list[str],
    ) -> bool:
        combined_lower = f"{msg.sender}\n{msg.subject}\n{msg.body}".lower()

        if order_id_hint and order_id_hint.lower() in combined_lower:
            return True

        if merchant_key:
            if facts.get("merchant_key") == merchant_key:
                return True
            for hint in merchant_hints:
                if hint and hint.lower() in combined_lower:
                    return True
            return False

        if merchant_hints:
            for hint in merchant_hints:
                if hint and hint.lower() in combined_lower:
                    return True
            return False

        if channel_hints:
            ch = facts.get("channel")
            ch_val = ch.value if hasattr(ch, "value") else str(ch)
            if ch_val in channel_hints:
                return True

        return True

    def _search_mailbox_dedup(self, queries: list[str], max_results: int = 20) -> list[EmailMessage]:
        seen: dict[str, EmailMessage] = {}
        for q in queries:
            q_clean = (q or "").strip()
            if not q_clean:
                continue
            for msg in self.mail.search(q_clean, max_results=max_results):
                if msg.id not in seen:
                    seen[msg.id] = msg
        return list(seen.values())

    def _ensure_initial_followup(self, case: DisputeCase) -> FollowupReminder:
        existing = self.db.list_followups(case.id)
        if existing:
            return existing[0]
        reminder = FollowupReminder(
            id=f"fu-{uuid.uuid4().hex[:12]}",
            case_id=case.id,
            title=f"跟进 {case.merchant or '商家'} 退款进度（72 小时节点）",
            due_at=_future_iso(hours=72),
            status="scheduled",
            preauth_enabled=False,
            preauth_used=False,
            idempotency_key=f"initial-reminder:{case.id}",
            thread_id=case.primary_thread_id,
            recipient=case.support_recipient,
        )
        return self.db.save_followup(reminder)

    # ------------------------------------------------------------------
    # 1. Case Creation & Disambiguation
    # ------------------------------------------------------------------

    def create_case_from_description(
        self,
        description: str,
        ai_enabled: bool = False,
    ) -> DisputeCase:
        """Create a dispute case from user description, searching mailbox for evidence."""
        now = _utc_now()
        case_id = f"case-{uuid.uuid4().hex[:10]}"
        parsed = parse_user_description(description, self.kb)

        merchant_key: str | None = parsed.get("merchant_key")
        merchant_name: str = parsed.get("merchant_name") or ""
        merchant_hints: list[str] = list(parsed.get("merchant_hints") or [])
        channel_hints: list[str] = list(parsed.get("channel_hints") or [])
        order_id_hint: str | None = parsed.get("order_id_hint")
        dispute_type: DisputeType = parsed.get("dispute_type") or DisputeType.CHARGED_AFTER_CANCEL
        default_channel: Channel = parsed.get("channel") or Channel.UNKNOWN
        search_queries: list[str] = list(parsed.get("search_keywords") or [])

        ai_fallback_notice: str | None = None
        if ai_enabled and self.ai_service is not None:
            ai_res = self.ai_service.understand_dispute(description)
            if ai_res.ok:
                ai_data = ai_res.data
                for kw in ai_data.get("search_keywords") or []:
                    if kw not in search_queries:
                        search_queries.append(kw)
                if not merchant_name and ai_data.get("merchant_hint"):
                    merchant_name = str(ai_data["merchant_hint"])
                    merchant_hints.append(merchant_name)
            elif ai_res.fallback_triggered:
                ai_fallback_notice = (
                    ai_res.error_message
                    or "AI understanding unavailable; fell back to rule-based extraction."
                )

        # Build comprehensive rule-based search queries
        for item in [order_id_hint, merchant_name, *merchant_hints]:
            if item and item not in search_queries:
                search_queries.append(item)
        if merchant_key:
            _, m_dict = self.kb.resolve_merchant(merchant_key)
            if m_dict:
                for alias in m_dict.get("aliases", []):
                    if alias not in search_queries:
                        search_queries.append(alias)
        if not search_queries:
            search_queries = ["receipt", "invoice", "cancel", "Google Play", "Stripe"]

        all_msgs = self._search_mailbox_dedup(search_queries)

        # Enrich & filter relevant messages
        receipt_entries: list[tuple[EmailMessage, dict[str, Any]]] = []
        cancel_entries: list[tuple[EmailMessage, dict[str, Any]]] = []
        for msg in all_msgs:
            facts = self._enrich_email_facts(msg)
            if not self._is_message_relevant_to_target(
                msg,
                facts,
                merchant_key=merchant_key,
                merchant_hints=merchant_hints,
                order_id_hint=order_id_hint,
                channel_hints=channel_hints,
            ):
                continue
            cat = facts.get("category")
            if cat == "cancellation":
                cancel_entries.append((msg, facts))
            elif cat in ("receipt", "charge") or (
                facts.get("order_id") and cat not in ("support_inbound", "support_outbound")
            ):
                receipt_entries.append((msg, facts))

        # If user explicitly supplied an order_id_hint that uniquely matches one receipt, narrow to it
        if order_id_hint and len(receipt_entries) > 1:
            exact = [
                pair
                for pair in receipt_entries
                if (pair[1].get("order_id") or "").lower() == order_id_hint.lower()
            ]
            if len(exact) == 1:
                receipt_entries = exact

        # Ambiguity detection: >= 2 distinct order IDs OR conflicting amount/date on candidate receipts
        distinct_orders = {
            (facts.get("order_id") or "").upper()
            for _, facts in receipt_entries
            if facts.get("order_id")
        }
        distinct_amount_date = {
            (facts.get("amount"), facts.get("date"))
            for _, facts in receipt_entries
        }
        is_ambiguous = len(distinct_orders) >= 2 or (
            len(receipt_entries) >= 2 and len(distinct_amount_date) >= 2
        )

        if is_ambiguous:
            first_facts = receipt_entries[0][1]
            case = DisputeCase(
                id=case_id,
                title=f"{merchant_name or first_facts.get('merchant') or 'Subscription'} 退款争议（待确认订单）",
                user_description=description,
                channel=first_facts.get("channel") or default_channel,
                merchant=merchant_name or first_facts.get("merchant") or "",
                merchant_key=merchant_key or first_facts.get("merchant_key"),
                currency=first_facts.get("currency") or parsed.get("currency") or "USD",
                dispute_type=dispute_type,
                status=CaseStatus.NEEDS_DISAMBIGUATION,
                ai_enabled=ai_enabled,
                ai_fallback_notice=ai_fallback_notice,
                created_at=now,
                updated_at=now,
            )
            case = self.db.save_case(case)

            candidates: list[OrderCandidate] = []
            for idx, (msg, facts) in enumerate(receipt_entries, start=1):
                conflicts = [
                    f"存在 {len(receipt_entries)} 笔候选扣款记录，订单号/日期存在歧义，需用户确认目标订单。"
                ]
                match_reasons = [f"命中邮件主题：{msg.subject}"]
                if facts.get("order_id"):
                    match_reasons.append(f"订单/发票号：{facts['order_id']}")
                candidates.append(
                    OrderCandidate(
                        id=f"cand-{uuid.uuid4().hex[:10]}-{idx}",
                        case_id=case.id,
                        channel=facts.get("channel") or default_channel,
                        merchant=facts.get("merchant") or merchant_name or "Unknown Merchant",
                        merchant_key=facts.get("merchant_key") or merchant_key,
                        order_id=facts.get("order_id") or f"UNKNOWN-{idx}",
                        amount=float(facts["amount"]) if facts.get("amount") is not None else 0.0,
                        currency=facts.get("currency") or "USD",
                        charge_date=facts.get("date") or msg.date[:10],
                        source_email_id=msg.id,
                        source_permalink=msg.permalink or self.mail.get_permalink(msg.id),
                        match_reasons=match_reasons,
                        conflicts=conflicts,
                        selected=False,
                    )
                )
            self.db.save_candidates(case.id, candidates)

            self._add_intervention_if_not_open(
                case_id=case.id,
                reason=InterventionReason.ORDER_DISAMBIGUATION,
                reason_label="疑似多笔订单/金额日期冲突，需人工确认目标订单",
                detail=(
                    f"邮箱中检索到 {len(candidates)} 笔与「{case.merchant}」相关的扣款/收据记录"
                    f"（订单号：{', '.join(c.order_id for c in candidates)}），已暂停外发草稿，等待您选定目标订单。"
                ),
                required_action="请从候选订单列表中选择本次需要维权退款的确切订单。",
            )
            self._log_event(
                case.id,
                "needs_disambiguation",
                f"检测到 {len(candidates)} 笔候选订单，等待用户确认。",
                {"candidate_order_ids": [c.order_id for c in candidates]},
            )
            return case

        # Unambiguous case (1 matching order, or 0 found)
        primary_msg: EmailMessage | None = None
        primary_facts: dict[str, Any] = {}
        if receipt_entries:
            primary_msg, primary_facts = receipt_entries[0]

        resolved_channel = primary_facts.get("channel") or default_channel
        resolved_merchant = primary_facts.get("merchant") or merchant_name or ""
        resolved_merchant_key = primary_facts.get("merchant_key") or merchant_key
        resolved_order_id = primary_facts.get("order_id") or order_id_hint
        resolved_amount = (
            primary_facts.get("amount")
            if primary_facts.get("amount") is not None
            else parsed.get("amount")
        )
        resolved_currency = primary_facts.get("currency") or parsed.get("currency") or "USD"
        resolved_charge_date = primary_facts.get("date")

        case = DisputeCase(
            id=case_id,
            title=f"{resolved_merchant or 'Subscription'} 退款争议 ({resolved_order_id or '待补充'})",
            user_description=description,
            channel=resolved_channel,
            merchant=resolved_merchant,
            merchant_key=resolved_merchant_key,
            order_id=resolved_order_id,
            amount=resolved_amount,
            currency=resolved_currency,
            charge_date=resolved_charge_date,
            dispute_type=dispute_type,
            status=CaseStatus.EVIDENCE_READY,
            ai_enabled=ai_enabled,
            ai_fallback_notice=ai_fallback_notice,
            created_at=now,
            updated_at=now,
        )
        case = self.db.save_case(case)

        # Attach receipt evidence
        if primary_msg is not None:
            self._email_to_evidence(
                case.id,
                primary_msg,
                category=primary_facts.get("category") or "receipt",
                facts=primary_facts,
            )

        # Attach cancellation evidence if found in mailbox
        if cancel_entries:
            cancel_msg, cancel_facts = cancel_entries[0]
            cancel_ev = self._email_to_evidence(
                case.id,
                cancel_msg,
                category="cancellation",
                facts=cancel_facts,
            )
            milestones = case.milestones.model_copy(
                update={
                    "renewal_canceled": "confirmed",
                    "renewal_canceled_at": cancel_facts.get("cancellation_date")
                    or cancel_facts.get("date")
                    or now,
                    "renewal_evidence_id": cancel_ev.id,
                }
            )
            case = case.model_copy(
                update={
                    "cancellation_ref": cancel_facts.get("cancellation_ref"),
                    "cancellation_date": cancel_facts.get("cancellation_date")
                    or cancel_facts.get("date"),
                    "milestones": milestones,
                    "updated_at": _utc_now(),
                }
            )
            case = self.db.save_case(case)

        self._ensure_initial_followup(case)
        self._log_event(
            case.id,
            "case_created",
            f"已创建案件并提取证据（订单：{case.order_id or '无'}，状态：{case.status.value}）。",
            {
                "channel": case.channel.value,
                "merchant": case.merchant,
                "order_id": case.order_id,
                "cancellation_ref": case.cancellation_ref,
                "ai_fallback_notice": case.ai_fallback_notice,
            },
        )
        return case

    def confirm_candidate_order(self, case_id: str, candidate_id: str) -> DisputeCase:
        """Select one disambiguated order candidate, attach evidence, and unlock drafting."""
        case = self._require_case(case_id)
        selected = self.db.select_candidate(case_id, candidate_id)
        if selected is None:
            raise ValueError(f"Candidate '{candidate_id}' not found for case '{case_id}'.")

        now = _utc_now()
        case = case.model_copy(
            update={
                "channel": selected.channel,
                "merchant": selected.merchant,
                "merchant_key": selected.merchant_key or case.merchant_key,
                "order_id": selected.order_id,
                "amount": selected.amount,
                "currency": selected.currency,
                "charge_date": selected.charge_date,
                "title": f"{selected.merchant} 退款争议 ({selected.order_id})",
                "status": CaseStatus.EVIDENCE_READY,
                "updated_at": now,
            }
        )

        # Attach source email evidence
        source_msg = self.mail.get_message(selected.source_email_id)
        if source_msg is not None:
            facts = self._enrich_email_facts(source_msg)
            self._email_to_evidence(
                case.id,
                source_msg,
                category=facts.get("category") or "receipt",
                facts=facts,
            )

        # Also check mailbox for any cancellation email belonging to this merchant
        if case.merchant or case.merchant_key:
            queries = [q for q in [case.merchant, case.merchant_key, "cancel"] if q]
            for msg in self._search_mailbox_dedup(queries):
                facts = self._enrich_email_facts(msg)
                if facts.get("category") == "cancellation" and (
                    (case.merchant_key and facts.get("merchant_key") == case.merchant_key)
                    or (case.merchant and case.merchant.lower() in f"{msg.subject}\n{msg.body}".lower())
                ):
                    cancel_ev = self._email_to_evidence(
                        case.id, msg, category="cancellation", facts=facts
                    )
                    milestones = case.milestones.model_copy(
                        update={
                            "renewal_canceled": "confirmed",
                            "renewal_canceled_at": facts.get("cancellation_date")
                            or facts.get("date")
                            or now,
                            "renewal_evidence_id": cancel_ev.id,
                        }
                    )
                    case = case.model_copy(
                        update={
                            "cancellation_ref": facts.get("cancellation_ref"),
                            "cancellation_date": facts.get("cancellation_date")
                            or facts.get("date"),
                            "milestones": milestones,
                        }
                    )
                    break

        case = self.db.save_case(case)
        self._resolve_open_interventions(
            case.id,
            (InterventionReason.ORDER_DISAMBIGUATION,),
            user_choice=f"selected:{selected.id}:{selected.order_id}",
        )
        self._ensure_initial_followup(case)
        self._log_event(
            case.id,
            "candidate_order_confirmed",
            f"用户已确认目标订单 {selected.order_id}（{selected.currency} {selected.amount:.2f}）。",
            {"candidate_id": selected.id, "order_id": selected.order_id},
        )
        return case

    # ------------------------------------------------------------------
    # 2. Portal Routing & Initial Outbound Draft / Confirm / Send
    # ------------------------------------------------------------------

    def get_portal_recommendation(self, case_id: str) -> PortalRecommendation:
        """Route the case to the official Google Play or Stripe merchant portal."""
        case = self._require_case(case_id)
        if case.channel == Channel.GOOGLE_PLAY:
            return GooglePlayRouter.recommend_portal(
                charge_date=case.charge_date,
                merchant_key=case.merchant_key,
                kb=self.kb,
            )
        return StripeRouter.recommend_portal(
            merchant_key=case.merchant_key,
            merchant_name=case.merchant or "Merchant",
            kb=self.kb,
        )

    def prepare_initial_draft(
        self,
        case_id: str,
        channel_type: str | None = None,
    ) -> DraftMessage:
        """Generate a fact-checked initial outbound draft requiring user confirmation."""
        case = self._require_case(case_id)
        if case.status == CaseStatus.NEEDS_DISAMBIGUATION:
            raise ValueError(
                "Case is in NEEDS_DISAMBIGUATION state. Confirm a candidate order first."
            )

        portal = self.get_portal_recommendation(case_id)
        evidence = self.db.get_evidence(case_id)
        resolved_channel_type = channel_type or (
            "web_form" if portal.action_type == "web_form" else "email"
        )
        recipient = case.support_recipient or portal.support_email or portal.portal_url

        generated_by = "rules"
        subject = ""
        body = ""

        if case.ai_enabled and self.ai_service is not None:
            ai_res = self.ai_service.draft_next_reply(case, None, evidence, portal)
            if ai_res.ok and ai_res.data.get("body"):
                subject = str(ai_res.data.get("subject") or "").strip()
                body = str(ai_res.data.get("body") or "").strip()
                generated_by = "ai"
            else:
                if ai_res.fallback_triggered:
                    case = case.model_copy(
                        update={
                            "ai_fallback_notice": ai_res.error_message
                            or "AI drafting failed; fell back to rule-based template.",
                            "updated_at": _utc_now(),
                        }
                    )
                generated_by = "rules_fallback"

        if not body:
            rule_subject, rule_body = _render_initial_draft_rules(
                case, portal, resolved_channel_type
            )
            subject = subject or rule_subject
            body = rule_body

        fact_check = FactChecker.verify_draft(case, body, evidence)

        draft = DraftMessage(
            id=f"draft-{uuid.uuid4().hex[:10]}",
            case_id=case.id,
            channel_type=resolved_channel_type,
            recipient=recipient,
            subject=subject,
            body=body,
            attachments=[],
            thread_id=case.primary_thread_id,
            fact_check=fact_check,
            status="pending_confirmation",
            requires_confirmation=True,
            confirmation_reason=InterventionReason.FIRST_OUTBOUND_CONTACT.value,
            idempotency_key=f"initial:{case.id}:{case.order_id or 'none'}:{recipient}",
            generated_by=generated_by,
            created_at=_utc_now(),
        )
        draft = self.db.save_draft(draft)

        self._add_intervention_if_not_open(
            case_id=case.id,
            reason=InterventionReason.FIRST_OUTBOUND_CONTACT,
            reason_label="首次对外联系商家/平台前需用户确认",
            detail=(
                f"准备向 {recipient} 发送首次退款申请草稿（主题：{draft.subject}），"
                f"事实核查结果：{'通过' if fact_check.passed else '存在差异，请核对'}。"
            ),
            required_action="请预览收件人、主题、正文与事实核查结果，确认无误后再发送。",
        )

        case = case.model_copy(
            update={
                "status": CaseStatus.AWAITING_FIRST_SEND_CONFIRM,
                "updated_at": _utc_now(),
            }
        )
        self.db.save_case(case)

        self._log_event(
            case.id,
            "initial_draft_prepared",
            f"已生成首次外发草稿（{generated_by}），等待用户确认发送。",
            {
                "draft_id": draft.id,
                "recipient": draft.recipient,
                "fact_check_passed": fact_check.passed,
            },
        )
        return draft

    def confirm_and_send_draft(
        self,
        case_id: str,
        draft_id: str,
        user_confirmed: bool = True,
    ) -> dict[str, Any]:
        """Confirm and send a draft via DispatchService (idempotent & confirmation-gated)."""
        case = self._require_case(case_id)
        if case.status == CaseStatus.NEEDS_DISAMBIGUATION:
            raise ValueError(
                "Case is in NEEDS_DISAMBIGUATION state. Confirm a candidate order first."
            )

        draft = self.db.get_draft(draft_id)
        if draft is None or draft.case_id != case_id:
            raise ValueError(f"Draft '{draft_id}' not found for case '{case_id}'.")

        evidence = self.db.get_evidence(case_id)
        has_sent_before = bool(
            case.primary_thread_id
            or any(ev.category == "support_outbound" for ev in evidence)
        )
        has_sensitive = self.guard.is_sensitive_attachment(draft.attachments)

        result = self.dispatch.send_draft(
            case,
            draft,
            user_confirmed=user_confirmed,
            has_sent_before=has_sent_before,
            has_sensitive_evidence=has_sensitive,
        )

        if result.get("ambiguous_outcome"):
            self._log_event(
                case.id,
                "send_uncertain_blocked",
                result.get("error") or "发信结果不明确，已保留原子占位并拒绝盲目重试，请人工核对已发送邮件。",
                {
                    "draft_id": draft.id,
                    "send_state": result.get("send_state"),
                    "message_id": result.get("message_id"),
                    "requires_manual_reconcile": True,
                },
            )
            if not result.get("sent"):
                return result

        if result.get("deduplicated") or not result.get("sent"):
            return result

        sent_msg: EmailMessage = result["message"]
        self._resolve_open_interventions(
            case.id,
            (
                InterventionReason.FIRST_OUTBOUND_CONTACT,
                InterventionReason.RECIPIENT_CHANGE,
                InterventionReason.SENSITIVE_MATERIAL,
            ),
            user_choice=f"confirmed_send:{draft.id}",
        )

        self._email_to_evidence(
            case.id,
            sent_msg,
            category="support_outbound",
            facts={"draft_id": draft.id, "recipient": draft.recipient},
        )

        case = case.model_copy(
            update={
                "primary_thread_id": case.primary_thread_id or sent_msg.thread_id,
                "support_recipient": draft.recipient,
                "status": CaseStatus.AWAITING_REPLY,
                "updated_at": _utc_now(),
            }
        )
        self.db.save_case(case)

        self._log_event(
            case.id,
            "draft_sent",
            f"已向 {draft.recipient} 发送邮件（message_id={sent_msg.id}）。",
            {
                "draft_id": draft.id,
                "message_id": sent_msg.id,
                "thread_id": sent_msg.thread_id,
                "recipient": draft.recipient,
            },
        )
        return result

    # ------------------------------------------------------------------
    # 3. One-Time Pre-Authorized Routine Follow-up
    # ------------------------------------------------------------------

    def authorize_one_time_followup(
        self,
        case_id: str,
        due_at: str | None = None,
    ) -> FollowupReminder:
        """Record user pre-authorization for a single routine follow-up in the original thread."""
        case = self._require_case(case_id)
        self._add_intervention_if_not_open(
            case_id=case.id,
            reason=InterventionReason.PREAUTH_FOLLOWUP,
            reason_label="授权一次性例行催促（仅原线程原收件人）",
            detail=(
                f"用户已预先授权在原邮件线程（{case.primary_thread_id or '待建立'}）向原收件人"
                f"（{case.support_recipient or '待确认'}）最多发送一次例行催促邮件。"
            ),
            required_action="授权后系统最多执行一次例行催促，执行完毕后自动失效。",
            resolved=True,
            user_choice="authorized_one_time_followup",
        )

        # Reuse existing unused preauth followup if present, else create new one
        for existing in self.db.list_followups(case.id):
            if existing.preauth_enabled and not existing.preauth_used and existing.status == "scheduled":
                updated = existing.model_copy(
                    update={
                        "due_at": due_at or existing.due_at,
                        "thread_id": case.primary_thread_id or existing.thread_id,
                        "recipient": case.support_recipient or existing.recipient,
                    }
                )
                return self.db.save_followup(updated)

        followup = FollowupReminder(
            id=f"fu-{uuid.uuid4().hex[:12]}",
            case_id=case.id,
            title=f"一次性预授权例行催促 - {case.merchant or case.id}",
            due_at=due_at or _future_iso(hours=72),
            status="scheduled",
            preauth_enabled=True,
            preauth_used=False,
            idempotency_key=f"preauth-followup:{case.id}:{case.primary_thread_id or 'main'}",
            thread_id=case.primary_thread_id,
            recipient=case.support_recipient,
        )
        followup = self.db.save_followup(followup)

        self._log_event(
            case.id,
            "preauth_followup_authorized",
            "用户已授权一次性原线程例行催促。",
            {
                "followup_id": followup.id,
                "due_at": followup.due_at,
                "thread_id": followup.thread_id,
                "recipient": followup.recipient,
            },
        )
        return followup

    def execute_preauthorized_followup(self, case_id: str) -> dict[str, Any]:
        """Execute the one-time pre-authorized follow-up strictly AT MOST ONCE."""
        case = self._require_case(case_id)
        followups = self.db.list_followups(case_id)
        preauth_list = [f for f in followups if f.preauth_enabled]
        if not preauth_list:
            return {
                "sent": False,
                "already_executed": False,
                "error": "No pre-authorized one-time follow-up found for this case.",
            }

        # Pick the most recent preauth followup
        target = preauth_list[-1]
        result = self.dispatch.execute_preauthorized_followup(case, target)

        if result.get("ambiguous_outcome"):
            self._log_event(
                case.id,
                "followup_uncertain_blocked",
                result.get("error") or "催办发信结果不明确，已保留原子占位并拒绝盲目重试，请人工核对已发送邮件。",
                {
                    "followup_id": target.id,
                    "send_state": result.get("send_state"),
                    "message_id": result.get("message_id"),
                    "requires_manual_reconcile": True,
                },
            )

        if result.get("sent"):
            sent_msg: EmailMessage = result["message"]
            self._email_to_evidence(
                case.id,
                sent_msg,
                category="support_outbound",
                facts={"followup_id": target.id, "preauthorized": True},
            )
            self._log_event(
                case.id,
                "preauth_followup_executed",
                f"已执行一次性预授权例行催促（message_id={sent_msg.id}），后续重复调用将被拦截。",
                {
                    "followup_id": target.id,
                    "message_id": sent_msg.id,
                    "thread_id": sent_msg.thread_id,
                },
            )
        return result

    # ------------------------------------------------------------------
    # 4. Inbound Support Reply Sync, Auto Back-Search & AI Fallback
    # ------------------------------------------------------------------

    def _auto_back_search_evidence(
        self,
        case: DisputeCase,
        existing_evidence: list[EvidenceItem],
        extra_queries: list[str] | None = None,
    ) -> tuple[DisputeCase, list[EvidenceItem], dict[str, Any]]:
        """Automatically search mailbox for missing evidence (e.g. cancellation/receipt) without manual intervention."""
        existing_email_ids = {ev.email_id for ev in existing_evidence}
        queries: list[str] = []
        for q in [
            case.merchant,
            case.merchant_key,
            case.order_id,
            "cancel",
            "cancellation",
            "receipt",
            "invoice",
            *(extra_queries or []),
        ]:
            if q and q not in queries:
                queries.append(q)

        merchant_hints = [h for h in [case.merchant, case.merchant_key] if h]
        if case.merchant_key:
            _, m_dict = self.kb.resolve_merchant(case.merchant_key)
            if m_dict:
                merchant_hints.extend(m_dict.get("aliases", []))

        candidates = self._search_mailbox_dedup(queries)
        newly_added: list[EvidenceItem] = []
        updated_fields: list[str] = []
        now = _utc_now()

        for msg in candidates:
            if msg.id in existing_email_ids:
                continue
            facts = self._enrich_email_facts(msg)
            if facts.get("category") in ("support_inbound", "support_outbound"):
                continue
            if not self._is_message_relevant_to_target(
                msg,
                facts,
                merchant_key=case.merchant_key,
                merchant_hints=merchant_hints,
                order_id_hint=case.order_id,
                channel_hints=[case.channel.value] if case.channel != Channel.UNKNOWN else [],
            ):
                continue

            ev = self._email_to_evidence(
                case.id,
                msg,
                category=facts.get("category") or "receipt",
                facts=facts,
            )
            newly_added.append(ev)
            existing_email_ids.add(msg.id)

            case_updates: dict[str, Any] = {}
            if facts.get("cancellation_ref") and not case.cancellation_ref:
                case_updates["cancellation_ref"] = facts["cancellation_ref"]
                updated_fields.append("cancellation_ref")
            if (facts.get("cancellation_date") or (facts.get("category") == "cancellation" and facts.get("date"))) and not case.cancellation_date:
                case_updates["cancellation_date"] = facts.get("cancellation_date") or facts.get("date")
                updated_fields.append("cancellation_date")
            if facts.get("category") == "cancellation" and case.milestones.renewal_canceled != "confirmed":
                case_updates["milestones"] = case.milestones.model_copy(
                    update={
                        "renewal_canceled": "confirmed",
                        "renewal_canceled_at": facts.get("cancellation_date")
                        or facts.get("date")
                        or now,
                        "renewal_evidence_id": ev.id,
                    }
                )
                updated_fields.append("milestones.renewal_canceled")
            if facts.get("order_id") and not case.order_id:
                case_updates["order_id"] = facts["order_id"]
                updated_fields.append("order_id")

            if case_updates:
                case_updates["updated_at"] = now
                case = case.model_copy(update=case_updates)
                case = self.db.save_case(case)

        back_search_info = {
            "triggered": True,
            "queries": queries,
            "new_evidence_count": len(newly_added),
            "new_email_ids": [ev.email_id for ev in newly_added],
            "updated_fields": updated_fields,
        }
        self._log_event(
            case.id,
            "auto_back_search",
            f"客服索要补充材料，已自动回查邮箱并新增 {len(newly_added)} 条证据（无需人工介入）。",
            back_search_info,
        )
        all_evidence = self.db.get_evidence(case.id)
        return case, all_evidence, back_search_info

    def sync_and_process_reply(
        self,
        case_id: str,
        message: EmailMessage,
        simulate_ai_failure: str | None = None,
    ) -> dict[str, Any]:
        """Process an inbound support reply with deduplication, AI fallback, and auto back-search."""
        case = self._require_case(case_id)

        # 1. Strict message deduplication
        if self.db.is_message_processed(case_id, message.id):
            return {
                "processed": False,
                "deduplicated": True,
                "case_id": case_id,
                "message_id": message.id,
            }

        now = _utc_now()
        # 2. Record inbound reply as evidence
        inbound_ev = self._email_to_evidence(
            case.id,
            message,
            category="support_inbound",
            facts={"sender": message.sender, "subject": message.subject},
        )
        evidence = self.db.get_evidence(case.id)

        case = case.model_copy(
            update={
                "primary_thread_id": case.primary_thread_id or message.thread_id,
                "status": CaseStatus.REPLY_RECEIVED,
                "updated_at": now,
            }
        )
        case = self.db.save_case(case)

        # 3. Analyze support reply (AI with seamless fallback to deterministic rules)
        ai_fallback_triggered = False
        analysis: dict[str, Any] = {}
        extra_search_queries: list[str] = []

        if case.ai_enabled and self.ai_service is not None:
            ai_res = self.ai_service.analyze_support_reply(
                case,
                message,
                evidence,
                simulate_failure=simulate_ai_failure,
            )
            if ai_res.ok:
                analysis = dict(ai_res.data)
                extra_search_queries = list(analysis.get("search_queries") or [])
            else:
                ai_fallback_triggered = True
                notice = (
                    ai_res.error_message
                    or "AI reply analysis failed; seamlessly fell back to local rule engine."
                )
                case = case.model_copy(
                    update={"ai_fallback_notice": notice, "updated_at": _utc_now()}
                )
                case = self.db.save_case(case)
                self._log_event(
                    case.id,
                    "ai_fallback",
                    f"云端 AI 分析失败，已自动降级至本地规则引擎：{notice}",
                    {"error_code": ai_res.error_code, "message_id": message.id},
                )
                analysis = classify_support_reply_rules(message)
        else:
            analysis = classify_support_reply_rules(message)

        raw_intent = analysis.get("intent", SupportIntent.OTHER)
        intent = (
            raw_intent
            if isinstance(raw_intent, SupportIntent)
            else SupportIntent(str(raw_intent))
        )
        analysis["intent"] = intent.value

        # 4. Auto Evidence Back-Search when support requests more evidence
        back_search_info: dict[str, Any] = {"triggered": False, "new_evidence_count": 0}
        if intent == SupportIntent.REQUEST_EVIDENCE:
            case, evidence, back_search_info = self._auto_back_search_evidence(
                case, evidence, extra_queries=extra_search_queries
            )

        # 5. Next-round action & draft generation by intent
        portal = self.get_portal_recommendation(case.id)
        draft: DraftMessage | None = None
        reply_sender_email = _extract_email_address(message.sender)
        default_recipient = case.support_recipient or reply_sender_email or portal.support_email or portal.portal_url

        if intent == SupportIntent.PROMISE_REFUND:
            offered = analysis.get("offered_amount")
            milestones = case.milestones.model_copy(
                update={
                    "refund_approved": "full",
                    "refund_approved_amount": offered if offered is not None else case.amount,
                    "refund_approved_at": now,
                    "refund_approved_evidence_id": inbound_ev.id,
                }
            )
            case = case.model_copy(
                update={
                    "milestones": milestones,
                    "status": CaseStatus.AWAITING_REPLY,
                    "updated_at": _utc_now(),
                }
            )
            case = self.db.save_case(case)

            # Create settlement check reminder (5-10 business days -> 10 days)
            settlement_reminder = FollowupReminder(
                id=f"fu-{uuid.uuid4().hex[:12]}",
                case_id=case.id,
                title=f"核查 {case.merchant or '商家'} 退款是否实际到账（5-10 个工作日）",
                due_at=_future_iso(hours=240),
                status="scheduled",
                preauth_enabled=False,
                preauth_used=False,
                idempotency_key=f"settlement-check:{case.id}:{message.id}",
                thread_id=case.primary_thread_id,
                recipient=case.support_recipient,
            )
            self.db.save_followup(settlement_reminder)
        else:
            # Determine recipient & confirmation requirement
            target_recipient = default_recipient
            requires_confirm = False
            confirm_reason = ""

            if intent == SupportIntent.REDIRECT:
                redirect_target = analysis.get("redirect_target")
                if redirect_target and "@" in str(redirect_target):
                    target_recipient = _extract_email_address(str(redirect_target))
                elif portal.support_email and portal.support_email.lower() != default_recipient.lower():
                    target_recipient = portal.support_email
                requires_confirm = True
                confirm_reason = InterventionReason.RECIPIENT_CHANGE.value
                self._add_intervention_if_not_open(
                    case_id=case.id,
                    reason=InterventionReason.RECIPIENT_CHANGE,
                    reason_label="客服转介至新收件人/处理方，需用户确认",
                    detail=(
                        f"客服要求转介处理（目标：{redirect_target or target_recipient}），"
                        "变更收件人前必须经用户确认。"
                    ),
                    required_action="请确认新的收件人/官方渠道与草稿内容后再发送。",
                )
                case = case.model_copy(
                    update={"status": CaseStatus.AWAITING_USER_DECISION, "updated_at": _utc_now()}
                )
                case = self.db.save_case(case)

            elif intent == SupportIntent.PARTIAL_REFUND_OFFER:
                offered = analysis.get("offered_amount")
                milestones = case.milestones.model_copy(
                    update={
                        "refund_approved": "partial",
                        "refund_approved_amount": offered,
                        "refund_approved_at": now,
                        "refund_approved_evidence_id": inbound_ev.id,
                    }
                )
                case = case.model_copy(
                    update={
                        "milestones": milestones,
                        "status": CaseStatus.AWAITING_USER_DECISION,
                        "updated_at": _utc_now(),
                    }
                )
                case = self.db.save_case(case)
                requires_confirm = True
                confirm_reason = InterventionReason.PARTIAL_REFUND_DECISION.value
                self._add_intervention_if_not_open(
                    case_id=case.id,
                    reason=InterventionReason.PARTIAL_REFUND_DECISION,
                    reason_label="客服提出部分退款/代金券方案，需用户决策",
                    detail=(
                        f"客服提出部分退款方案（金额：{offered if offered is not None else '见邮件原文'}），"
                        f"争议总额为 {_format_amount(case.amount, case.currency)}。"
                    ),
                    required_action="请选择接受部分退款方案，或确认发送坚持全额退款的反驳草稿。",
                )

            elif intent == SupportIntent.REFUSAL:
                milestones = case.milestones.model_copy(
                    update={
                        "refund_approved": "denied",
                        "refund_approved_at": now,
                        "refund_approved_evidence_id": inbound_ev.id,
                    }
                )
                case = case.model_copy(
                    update={
                        "milestones": milestones,
                        "status": CaseStatus.AWAITING_USER_DECISION,
                        "updated_at": _utc_now(),
                    }
                )
                case = self.db.save_case(case)
                requires_confirm = True
                confirm_reason = InterventionReason.CHARGEBACK_ESCALATION.value
                self._add_intervention_if_not_open(
                    case_id=case.id,
                    reason=InterventionReason.CHARGEBACK_ESCALATION,
                    reason_label="客服拒绝退款，需用户决定升级路径",
                    detail=(
                        "客服拒绝了本次退款申请。可选择：1) 发送附完整时间戳的书面主管复核申诉；"
                        "2) 准备并确认升级至发卡行拒付（Chargeback）。"
                    ),
                    required_action="请选择发送升级申诉邮件，或生成银行拒付证据包并确认升级。",
                )

            elif intent == SupportIntent.REQUEST_EVIDENCE:
                if "sensitive_payment_info" in (analysis.get("requested_items") or []):
                    requires_confirm = True
                    confirm_reason = InterventionReason.SENSITIVE_MATERIAL.value
                    self._add_intervention_if_not_open(
                        case_id=case.id,
                        reason=InterventionReason.SENSITIVE_MATERIAL,
                        reason_label="客服索要敏感支付/身份材料，需用户确认",
                        detail="客服回复中提及可能需要银行卡/账单/身份证明等敏感材料，系统绝不会自动附带敏感信息。",
                        required_action="请确认是否仅发送非敏感订单凭证，或手动提供脱敏材料。",
                    )

            # Generate next-round draft (AI if enabled & healthy, else deterministic rules)
            generated_by = "rules_fallback" if ai_fallback_triggered else "rules"
            draft_subject = ""
            draft_body = ""

            if case.ai_enabled and self.ai_service is not None and not ai_fallback_triggered:
                ai_draft_res = self.ai_service.draft_next_reply(
                    case,
                    message,
                    evidence,
                    portal,
                    simulate_failure=simulate_ai_failure,
                )
                if ai_draft_res.ok and ai_draft_res.data.get("body"):
                    draft_subject = str(ai_draft_res.data.get("subject") or "").strip()
                    draft_body = str(ai_draft_res.data.get("body") or "").strip()
                    generated_by = "ai"
                elif ai_draft_res.fallback_triggered:
                    ai_fallback_triggered = True
                    notice = (
                        ai_draft_res.error_message
                        or "AI draft generation failed; fell back to rule engine."
                    )
                    case = case.model_copy(
                        update={"ai_fallback_notice": notice, "updated_at": _utc_now()}
                    )
                    case = self.db.save_case(case)
                    generated_by = "rules_fallback"

            if not draft_body:
                rule_subj, rule_body = _render_reply_draft_rules(
                    case, intent, message, portal, analysis
                )
                draft_subject = draft_subject or rule_subj
                draft_body = rule_body

            fact_check = FactChecker.verify_draft(case, draft_body, evidence)
            draft = DraftMessage(
                id=f"draft-{uuid.uuid4().hex[:10]}",
                case_id=case.id,
                channel_type="email",
                recipient=target_recipient,
                subject=draft_subject,
                body=draft_body,
                attachments=[],
                thread_id=(
                    None
                    if intent == SupportIntent.REDIRECT
                    else (message.thread_id or case.primary_thread_id)
                ),
                fact_check=fact_check,
                status="pending_confirmation" if requires_confirm else "draft",
                requires_confirmation=requires_confirm,
                confirmation_reason=confirm_reason,
                idempotency_key=f"reply:{case.id}:{message.id}:{target_recipient}",
                generated_by=generated_by,
                created_at=_utc_now(),
            )
            draft = self.db.save_draft(draft)

        # 6. Mark message processed for strict deduplication
        self.db.mark_message_processed(case_id, message.id)
        self._log_event(
            case.id,
            "reply_processed",
            f"已处理客服回复（意图：{intent.value}，message_id={message.id}）。",
            {
                "message_id": message.id,
                "intent": intent.value,
                "draft_id": draft.id if draft else None,
                "auto_back_search_added": back_search_info.get("new_evidence_count", 0),
                "ai_fallback_triggered": ai_fallback_triggered,
            },
        )

        return {
            "processed": True,
            "deduplicated": False,
            "case_id": case.id,
            "message_id": message.id,
            "intent": intent.value,
            "analysis": analysis,
            "auto_back_search": back_search_info,
            "draft": draft,
            "ai_fallback_triggered": ai_fallback_triggered,
            "ai_fallback_notice": case.ai_fallback_notice,
            "case": case,
        }

    # ------------------------------------------------------------------
    # 5. Milestones, Chargeback Escalation & Summary
    # ------------------------------------------------------------------

    def update_milestones(self, case_id: str, **kwargs: Any) -> DisputeCase:
        """Separately update renewal_canceled, refund_approved, and refund_settled milestones."""
        case = self._require_case(case_id)
        now = _utc_now()
        updates: dict[str, Any] = {}

        allowed = {
            "renewal_canceled",
            "renewal_canceled_at",
            "renewal_evidence_id",
            "refund_approved",
            "refund_approved_amount",
            "refund_approved_at",
            "refund_approved_evidence_id",
            "refund_settled",
            "refund_settled_at",
            "refund_settled_evidence_id",
        }
        for key, value in kwargs.items():
            if key in allowed and value is not None:
                updates[key] = value

        if (
            updates.get("renewal_canceled") == "confirmed"
            and "renewal_canceled_at" not in updates
            and not case.milestones.renewal_canceled_at
        ):
            updates["renewal_canceled_at"] = now
        if (
            updates.get("refund_approved") in ("full", "partial", "denied")
            and "refund_approved_at" not in updates
            and not case.milestones.refund_approved_at
        ):
            updates["refund_approved_at"] = now
        if (
            updates.get("refund_settled") == "settled"
            and "refund_settled_at" not in updates
            and not case.milestones.refund_settled_at
        ):
            updates["refund_settled_at"] = now

        new_milestones = case.milestones.model_copy(update=updates)
        new_status = case.status
        if new_milestones.refund_settled == "settled" and new_milestones.renewal_canceled in (
            "confirmed",
            "not_applicable",
        ):
            new_status = CaseStatus.RESOLVED

        case = case.model_copy(
            update={
                "milestones": new_milestones,
                "status": new_status,
                "updated_at": now,
            }
        )
        case = self.db.save_case(case)
        self._log_event(
            case.id,
            "milestones_updated",
            (
                f"里程碑更新：取消续费={new_milestones.renewal_canceled}，"
                f"退款获批={new_milestones.refund_approved}，"
                f"实际到账={new_milestones.refund_settled}。"
            ),
            updates,
        )
        return case

    def prepare_chargeback_pack(self, case_id: str) -> dict[str, Any]:
        """Build a bank-ready Chargeback evidence pack and request explicit user confirmation."""
        case = self._require_case(case_id)
        evidence = self.db.get_evidence(case_id)
        portal = self.get_portal_recommendation(case_id)
        return self.chargeback.request_chargeback_confirmation(
            db=self.db,
            case=case,
            evidence=evidence,
            portal=portal,
        )

    def confirm_chargeback_escalation(
        self,
        case_id: str,
        user_confirmed: bool = False,
        bank_name: str | None = None,
    ) -> DisputeCase:
        """Confirm or decline Chargeback escalation."""
        return self.chargeback.confirm_chargeback_escalation(
            db=self.db,
            case_id=case_id,
            user_confirmed=user_confirmed,
            bank_name=bank_name,
        )

    def sync_thread(
        self,
        case_id: str,
        thread_id: str | None = None,
        simulate_ai_failure: str | None = None,
    ) -> dict[str, Any]:
        """Poll the configured MailProvider (e.g. real GmailProvider) for new replies in a case thread.

        Skips outbound/SENT messages, already-attached evidence emails, and already-processed
        message IDs, feeding only newly arrived inbound support replies into sync_and_process_reply().
        """
        case = self._require_case(case_id)
        target_thread_id = thread_id or case.primary_thread_id
        if not target_thread_id:
            return {
                "synced": False,
                "thread_id": None,
                "fetched_count": 0,
                "new_replies_processed": 0,
                "skipped_count": 0,
                "results": [],
                "detail": "Case has no primary_thread_id yet; send initial contact or specify thread_id first.",
            }

        thread_messages = self.mail.get_thread(target_thread_id)
        existing_evidence = self.db.get_evidence(case_id)
        known_evidence_ids = {ev.email_id for ev in existing_evidence}
        sent_draft_ids = {
            d.sent_message_id for d in self.db.list_drafts(case_id) if d.sent_message_id
        }

        processed_results: list[dict[str, Any]] = []
        skipped = 0

        for msg in thread_messages:
            labels_upper = {lbl.upper() for lbl in (msg.labels or [])}
            is_outbound = (
                "SENT" in labels_upper
                or msg.sender.strip().lower() == "me"
                or msg.id in sent_draft_ids
            )
            if (
                is_outbound
                or msg.id in known_evidence_ids
                or self.db.is_message_processed(case_id, msg.id)
            ):
                skipped += 1
                continue

            res = self.sync_and_process_reply(
                case_id=case_id,
                message=msg,
                simulate_ai_failure=simulate_ai_failure,
            )
            processed_results.append(res)
            known_evidence_ids.add(msg.id)

        if processed_results:
            self._log_event(
                case.id,
                "thread_synced",
                f"已从邮箱线程 {target_thread_id} 同步并处理 {len(processed_results)} 封新客服回信。",
                {
                    "thread_id": target_thread_id,
                    "fetched_count": len(thread_messages),
                    "new_replies_processed": len(processed_results),
                    "skipped_count": skipped,
                },
            )

        return {
            "synced": True,
            "thread_id": target_thread_id,
            "fetched_count": len(thread_messages),
            "new_replies_processed": len(processed_results),
            "skipped_count": skipped,
            "results": processed_results,
        }

    def sync_all_active_threads(
        self,
        simulate_ai_failure: str | None = None,
    ) -> list[dict[str, Any]]:
        """Poll all non-resolved cases that have an established primary_thread_id."""
        reports: list[dict[str, Any]] = []
        for case in self.db.list_cases():
            if case.status in (CaseStatus.RESOLVED, CaseStatus.ESCALATED_CHARGEBACK):
                continue
            if not case.primary_thread_id:
                continue
            try:
                report = self.sync_thread(case.id, simulate_ai_failure=simulate_ai_failure)
                reports.append({"case_id": case.id, **report})
            except Exception as exc:
                reports.append(
                    {
                        "case_id": case.id,
                        "synced": False,
                        "thread_id": case.primary_thread_id,
                        "fetched_count": 0,
                        "new_replies_processed": 0,
                        "skipped_count": 0,
                        "results": [],
                        "error": str(exc),
                    }
                )
        return reports

    @staticmethod
    def _parse_utc_timestamp(raw: str | None) -> datetime | None:
        if not raw:
            return None
        text = raw.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    def _has_received_support_reply(self, case: DisputeCase) -> bool:
        if case.status in (
            CaseStatus.REPLY_RECEIVED,
            CaseStatus.AWAITING_USER_DECISION,
            CaseStatus.RESOLVED,
            CaseStatus.ESCALATED_CHARGEBACK,
        ):
            return True
        evidence = self.db.get_evidence(case.id)
        return any(ev.category == "support_inbound" for ev in evidence)

    def execute_due_preauthorized_followups(
        self,
        now: datetime | None = None,
        skip_case_ids: set[str] | None = None,
        synced_threads_by_case: dict[str, str] | None = None,
        eligible_followup_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Execute due, explicitly pre-authorized one-time follow-ups across active cases.

        Safety invariants:
        - NEVER sends if preauth_enabled is False (unauthorized).
        - NEVER sends if due_at > now (not yet due).
        - NEVER sends if an inbound support reply has already been received (cancels reminder instead).
        - NEVER sends if the case's thread sync failed in the current cycle (unknown whether a reply arrived).
        - When synced_threads_by_case is provided (allowlist from this cycle's sync phase),
          ONLY executes for cases whose CURRENT primary_thread_id was successfully synced in this cycle.
        - When eligible_followup_ids is provided (snapshot taken BEFORE this cycle's sync phase),
          ONLY executes follow-ups that were already authorized before the sync started
          (newly authorized follow-ups wait for the next cycle's fresh thread sync).
        - Strictly at-most-once via atomic persistent reservation in DispatchService.
        """
        current_time = now or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        skipped_sync_set = set(skip_case_ids or ())

        results: list[dict[str, Any]] = []
        for case in self.db.list_cases():
            if case.status in (CaseStatus.RESOLVED, CaseStatus.ESCALATED_CHARGEBACK):
                continue
            if not case.primary_thread_id or not case.support_recipient:
                continue

            followups = self.db.list_followups(case.id)
            for fu in followups:
                if not fu.preauth_enabled or fu.preauth_used or fu.status != "scheduled":
                    continue

                if eligible_followup_ids is not None and fu.id not in eligible_followup_ids:
                    results.append(
                        {
                            "case_id": case.id,
                            "followup_id": fu.id,
                            "sent": False,
                            "skipped_reason": "authorized_after_sync_snapshot",
                        }
                    )
                    continue

                if case.id in skipped_sync_set:
                    self._log_event(
                        case.id,
                        "preauth_followup_skipped_sync_error",
                        "本轮 Gmail 线程同步失败，无法确认客服是否已回信，已跳过本轮到期催办。",
                        {"followup_id": fu.id},
                    )
                    results.append(
                        {
                            "case_id": case.id,
                            "followup_id": fu.id,
                            "sent": False,
                            "skipped_reason": "sync_failed_this_cycle",
                        }
                    )
                    continue

                # Strict allowlist: only allow follow-up if this exact current thread
                # was successfully synced during the current poller cycle.
                if synced_threads_by_case is not None:
                    synced_tid = synced_threads_by_case.get(case.id)
                    if not synced_tid:
                        results.append(
                            {
                                "case_id": case.id,
                                "followup_id": fu.id,
                                "sent": False,
                                "skipped_reason": "not_synced_this_cycle",
                            }
                        )
                        continue
                    if synced_tid != case.primary_thread_id:
                        results.append(
                            {
                                "case_id": case.id,
                                "followup_id": fu.id,
                                "sent": False,
                                "skipped_reason": "thread_changed_since_sync",
                            }
                        )
                        continue

                # If support already replied, do NOT send automatic follow-up; cancel it cleanly.
                if self._has_received_support_reply(case):
                    canceled = fu.model_copy(update={"status": "canceled"})
                    self.db.save_followup(canceled)
                    self._log_event(
                        case.id,
                        "preauth_followup_skipped_reply_received",
                        "检测到已收到客服回信，自动取消原计划的一次性催办，不再外发。",
                        {"followup_id": fu.id},
                    )
                    results.append(
                        {
                            "case_id": case.id,
                            "followup_id": fu.id,
                            "sent": False,
                            "skipped_reason": "reply_already_received",
                        }
                    )
                    continue

                due_dt = self._parse_utc_timestamp(fu.due_at)
                if due_dt is None or due_dt > current_time:
                    continue

                try:
                    res = self.execute_preauthorized_followup(case.id)
                    results.append({"case_id": case.id, "followup_id": fu.id, **res})
                except Exception as exc:
                    results.append(
                        {
                            "case_id": case.id,
                            "followup_id": fu.id,
                            "sent": False,
                            "error": str(exc),
                        }
                    )
        return results

    def get_case_summary(self, case_id: str) -> dict[str, Any]:
        """Return complete case state, portal, candidates, evidence, drafts, followups, interventions, and events."""
        case = self._require_case(case_id)
        portal = self.get_portal_recommendation(case_id)
        candidates = self.db.get_candidates(case_id)
        evidence = self.db.get_evidence(case_id)
        drafts = self.db.list_drafts(case_id)
        followups = self.db.list_followups(case_id)
        interventions = self.db.list_interventions(case_id)
        events = self.db.list_events(case_id)

        unresolved_count = sum(1 for item in interventions if not item.resolved)
        return {
            "case": case,
            "portal": portal,
            "candidates": candidates,
            "evidence": evidence,
            "drafts": drafts,
            "followups": followups,
            "interventions": interventions,
            "interventions_total": len(interventions),
            "interventions_unresolved": unresolved_count,
            "events": events,
        }
