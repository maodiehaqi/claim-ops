"""Deterministic rule-based template generator for refund requests and follow-ups."""

from __future__ import annotations

from typing import Any

from claim_ops.models import (
    Channel,
    DisputeCase,
    DisputeType,
    EvidenceItem,
    PortalRecommendation,
    SupportIntent,
)

_CURRENCY_PREFIX = {
    "USD": "$",
    "CNY": "¥",
    "EUR": "€",
    "GBP": "£",
}

_DISPUTE_REASON_EN = {
    DisputeType.CHARGED_AFTER_CANCEL: (
        "My subscription was canceled prior to the renewal date, yet my payment method was still charged."
    ),
    DisputeType.DUPLICATE_CHARGE: (
        "I was charged multiple times for the same subscription billing cycle (duplicate charge)."
    ),
    DisputeType.SERVICE_UNAVAILABLE: (
        "The paid subscription service has been unavailable / unusable during the billed period."
    ),
    DisputeType.UNAUTHORIZED_OR_OTHER: (
        "I did not authorize this renewal charge and am requesting a review and full refund."
    ),
}

_DISPUTE_REASON_ZH = {
    DisputeType.CHARGED_AFTER_CANCEL: "已提前取消订阅但仍被自动扣费",
    DisputeType.DUPLICATE_CHARGE: "同一订阅周期发生重复扣款",
    DisputeType.SERVICE_UNAVAILABLE: "付费服务不可用/故障",
    DisputeType.UNAUTHORIZED_OR_OTHER: "未授权或异常续费扣款",
}


def _format_amount(amount: float | None, currency: str) -> str:
    if amount is None:
        return f"[Amount pending] {currency}"
    prefix = _CURRENCY_PREFIX.get((currency or "USD").upper(), "")
    return f"{prefix}{float(amount):.2f} {(currency or 'USD').upper()}"


def _channel_label(channel: Channel) -> str:
    if channel == Channel.GOOGLE_PLAY:
        return "Google Play"
    if channel == Channel.STRIPE:
        return "Stripe"
    return "Subscription Billing"


def _resolve_cancellation_info(
    case: DisputeCase,
    evidence: list[EvidenceItem] | None,
) -> tuple[str | None, str | None]:
    """Return (cancellation_ref, cancellation_date) from case or evidence items."""
    cref = case.cancellation_ref
    cdate = case.cancellation_date
    for ev in evidence or []:
        facts = ev.extracted_facts or {}
        if not cref and facts.get("cancellation_ref"):
            cref = str(facts["cancellation_ref"])
        if not cdate and facts.get("cancellation_date"):
            cdate = str(facts["cancellation_date"])
    return cref, cdate


class RuleTemplateGenerator:
    """Rule-only generator for initial claims, web form copy, follow-up replies, and nudges."""

    @staticmethod
    def generate_initial_draft(
        case: DisputeCase,
        portal: PortalRecommendation,
        evidence: list[EvidenceItem] | None = None,
    ) -> tuple[str, str, str]:
        """Generate (subject, body, channel_type) for the initial outbound dispute contact."""
        merchant = case.merchant or portal.merchant or "Merchant"
        order_id = case.order_id or "[Order ID pending]"
        amount_str = _format_amount(case.amount, case.currency)
        charge_date = case.charge_date or "[Charge date pending]"
        channel_str = _channel_label(case.channel)
        cref, cdate = _resolve_cancellation_info(case, evidence)

        channel_type = (
            "web_form"
            if portal.action_type == "web_form" or not portal.support_email
            else "email"
        )

        reason_en = _DISPUTE_REASON_EN.get(
            case.dispute_type, _DISPUTE_REASON_EN[DisputeType.CHARGED_AFTER_CANCEL]
        )

        subject = f"Refund Request - {merchant} Charge ({amount_str}, {order_id})"

        detail_lines = [
            f"- Merchant / Service: {merchant}",
            f"- Billing Channel: {channel_str}",
            f"- Order / Invoice ID: {order_id}",
            f"- Amount Charged: {amount_str}",
            f"- Charge Date: {charge_date}",
        ]
        if cref:
            detail_lines.append(f"- Cancellation Reference: {cref}")
        if cdate:
            detail_lines.append(f"- Cancellation Date: {cdate}")

        details_block = "\n".join(detail_lines)

        body = (
            f"Hello {merchant} Support Team,\n\n"
            f"I am writing to request a full refund for a recent subscription charge.\n\n"
            f"Summary of Issue:\n"
            f"{reason_en}\n\n"
            f"Verified Order & Billing Details:\n"
            f"{details_block}\n\n"
            f"Requested Resolution:\n"
            f"1. Please confirm that automatic renewal for this subscription is fully canceled and no further charges will occur.\n"
            f"2. Please issue a full refund of {amount_str} for order {order_id} back to my original payment method.\n\n"
            f"Please let me know if you need any additional details from my receipt or cancellation confirmation.\n\n"
            f"Thank you for your assistance,\n"
            f"Customer"
        )

        return subject, body, channel_type

    @staticmethod
    def generate_form_copy(
        case: DisputeCase,
        portal: PortalRecommendation,
    ) -> str:
        """Generate structured copy-paste text for web refund portals (e.g. Google Play / Help Center)."""
        merchant = case.merchant or portal.merchant or "Merchant"
        order_id = case.order_id or "[Order ID pending]"
        amount_str = _format_amount(case.amount, case.currency)
        charge_date = case.charge_date or "[Charge date pending]"
        channel_str = _channel_label(case.channel)
        reason_en = _DISPUTE_REASON_EN.get(
            case.dispute_type, _DISPUTE_REASON_EN[DisputeType.CHARGED_AFTER_CANCEL]
        )
        reason_zh = _DISPUTE_REASON_ZH.get(
            case.dispute_type, _DISPUTE_REASON_ZH[DisputeType.CHARGED_AFTER_CANCEL]
        )

        lines = [
            f"=== Web Form Submission Copy / 网页表单粘贴文本 ===",
            f"Recommended Portal: {portal.portal_url}",
            f"Handler: {portal.handler}",
            "",
            f"Merchant: {merchant}",
            f"Billing Channel: {channel_str}",
            f"Order / Invoice ID: {order_id}",
            f"Amount Charged: {amount_str}",
            f"Charge Date: {charge_date}",
        ]
        if case.cancellation_ref:
            lines.append(f"Cancellation Reference: {case.cancellation_ref}")
        if case.cancellation_date:
            lines.append(f"Cancellation Date: {case.cancellation_date}")

        lines.extend(
            [
                "",
                f"Reason (EN): {reason_en} Please confirm auto-renewal is canceled and process a full refund of {amount_str} for {order_id}.",
                f"Reason (ZH): {reason_zh}，请确认已关闭自动续费并原路全额退回订单 {order_id} 的扣款 {amount_str}。",
            ]
        )
        return "\n".join(lines)

    @staticmethod
    def generate_followup_draft(
        case: DisputeCase,
        reply_analysis: dict[str, Any],
        portal: PortalRecommendation,
        evidence: list[EvidenceItem] | None = None,
    ) -> tuple[str, str]:
        """Generate (subject, body) for the next-round reply based on support reply analysis."""
        merchant = case.merchant or portal.merchant or "Merchant"
        order_id = case.order_id or "[Order ID pending]"
        amount_str = _format_amount(case.amount, case.currency)
        charge_date = case.charge_date or "[Charge date pending]"
        cref, cdate = _resolve_cancellation_info(case, evidence)

        raw_intent = reply_analysis.get("intent", SupportIntent.OTHER)
        if isinstance(raw_intent, str):
            try:
                intent = SupportIntent(raw_intent)
            except ValueError:
                intent = SupportIntent.OTHER
        else:
            intent = raw_intent

        subject = f"Re: Refund Request - {merchant} Charge ({amount_str}, {order_id})"

        verified_lines = [
            f"- Order / Invoice ID: {order_id}",
            f"- Amount Charged: {amount_str}",
            f"- Charge Date: {charge_date}",
        ]
        if cref:
            verified_lines.append(f"- Cancellation Reference: {cref}")
        if cdate:
            verified_lines.append(f"- Cancellation Date: {cdate}")
        verified_block = "\n".join(verified_lines)

        if intent == SupportIntent.REQUEST_EVIDENCE:
            body = (
                f"Hello {merchant} Support Team,\n\n"
                f"Thank you for your prompt response. Below are the requested verification details from my billing and cancellation records:\n\n"
                f"{verified_block}\n\n"
                f"As confirmed by the records above, please proceed with issuing a full refund of {amount_str} for order {order_id} "
                f"to my original payment method, and confirm that no further renewal charges will be billed.\n\n"
                f"Thank you for your help,\n"
                f"Customer"
            )
        elif intent == SupportIntent.REFUSAL:
            timeline_note = (
                f"My cancellation confirmation ({cref or 'on file'}) shows the subscription was canceled on {cdate}, "
                f"prior to the charge on {charge_date}."
                if cdate
                else f"This charge of {amount_str} on {charge_date} for order {order_id} was billed in error."
            )
            body = (
                f"Hello {merchant} Support Team,\n\n"
                f"Thank you for reviewing my request. However, I respectfully ask for a supervisor review of this decision.\n\n"
                f"{timeline_note}\n\n"
                f"Verified Details:\n"
                f"{verified_block}\n\n"
                f"Given these verified records, I kindly request a full refund of {amount_str} for order {order_id} "
                f"before I consider escalating this dispute through my card issuer.\n\n"
                f"Best regards,\n"
                f"Customer"
            )
        elif intent == SupportIntent.REDIRECT:
            target = reply_analysis.get("redirect_target") or portal.handler
            body = (
                f"Hello {target} Support Team,\n\n"
                f"I was directed to contact you regarding a refund for my {merchant} subscription charge.\n\n"
                f"Verified Order & Cancellation Details:\n"
                f"{verified_block}\n\n"
                f"Please confirm that the subscription renewal is canceled and process a full refund of {amount_str} "
                f"for order {order_id} to my original payment method.\n\n"
                f"Thank you,\n"
                f"Customer"
            )
        elif intent == SupportIntent.PARTIAL_REFUND_OFFER:
            body = (
                f"Hello {merchant} Support Team,\n\n"
                f"Thank you for your offer. Because I did not intend to renew this subscription and have verified billing records below, "
                f"I would like to request a full refund of {amount_str} for order {order_id} rather than a partial refund or credit.\n\n"
                f"Verified Details:\n"
                f"{verified_block}\n\n"
                f"Please let me know if you can approve the full refund to my original payment method.\n\n"
                f"Best regards,\n"
                f"Customer"
            )
        else:
            body = (
                f"Hello {merchant} Support Team,\n\n"
                f"Thank you for your reply. I am following up on my refund request with the verified details below:\n\n"
                f"{verified_block}\n\n"
                f"Please confirm the status of my full refund of {amount_str} for order {order_id} "
                f"and confirm that automatic renewal is canceled.\n\n"
                f"Best regards,\n"
                f"Customer"
            )

        return subject, body

    @staticmethod
    def generate_nudge_draft(case: DisputeCase) -> tuple[str, str]:
        """Generate (subject, body) for a one-time pre-authorized polite follow-up nudge."""
        merchant = case.merchant or "Merchant"
        order_id = case.order_id or "[Order ID pending]"
        amount_str = _format_amount(case.amount, case.currency)
        charge_date = case.charge_date or "[Charge date pending]"

        subject = f"Re: Refund Request - {merchant} Charge ({amount_str}, {order_id})"

        extra_cancel = ""
        if case.cancellation_ref:
            extra_cancel = f"\n- Cancellation Reference: {case.cancellation_ref}"
        if case.cancellation_date:
            extra_cancel += f"\n- Cancellation Date: {case.cancellation_date}"

        body = (
            f"Hello {merchant} Support Team,\n\n"
            f"I am writing to gently follow up on my previous refund request regarding the charge below, "
            f"as I have not yet received an update:\n\n"
            f"- Order / Invoice ID: {order_id}\n"
            f"- Amount Charged: {amount_str}\n"
            f"- Charge Date: {charge_date}"
            f"{extra_cancel}\n\n"
            f"Could you please share an update on the refund of {amount_str} and confirm that auto-renewal is canceled?\n\n"
            f"Thank you for your time,\n"
            f"Customer"
        )

        return subject, body
