from __future__ import annotations

import re
from email.utils import parseaddr
from typing import TYPE_CHECKING

from claim_ops.models import Channel, EmailMessage, PortalRecommendation

if TYPE_CHECKING:
    from claim_ops.knowledge.loader import KnowledgeBase


class StripeRouter:
    """Detect Stripe-processed billing emails, identify the underlying merchant,
    and recommend the merchant's direct cancellation/refund portal."""

    _STRIPE_LITERAL_MARKERS = (
        "powered by stripe",
        "processed by stripe",
        "receipts@stripe.com",
        "invoice+statements@",
        "stripe receipt",
        "stripe invoice",
    )

    _STRIPE_WORD_RE = re.compile(r"\bstripe\b", re.IGNORECASE)
    _INV_ID_RE = re.compile(r"\b(INV-[A-Z0-9][A-Z0-9-]*)\b", re.IGNORECASE)
    _STRIPE_INVOICE_OBJ_RE = re.compile(r"\b(in_[A-Za-z0-9]{4,})\b")
    _STRIPE_CHARGE_OBJ_RE = re.compile(r"\b(ch_[A-Za-z0-9]{4,})\b")

    _LABELED_INVOICE_PATTERNS = (
        re.compile(
            r"(?:Invoice\s*(?:Number|No\.?|ID)|Stripe\s+Invoice|Stripe\s+Receipt|发票号|账单号)\s*[:：#]\s*#?([A-Za-z0-9][A-Za-z0-9_-]{2,})",
            re.IGNORECASE,
        ),
        re.compile(
            r"\bInvoice\s*#\s*([A-Za-z0-9][A-Za-z0-9_-]{2,})",
            re.IGNORECASE,
        ),
    )

    _LABELED_RECEIPT_PATTERNS = (
        re.compile(
            r"(?:Receipt\s*(?:Number|No\.?|ID)|收据号)\s*[:：#]\s*#?([A-Za-z0-9][A-Za-z0-9_-]{2,})",
            re.IGNORECASE,
        ),
        re.compile(
            r"\bReceipt\s*#\s*([A-Za-z0-9][A-Za-z0-9_-]{2,})",
            re.IGNORECASE,
        ),
    )

    _SUBJECT_FROM_RE = re.compile(
        r"(?:Your\s+)?(?:receipt|invoice|payment|statement)\s+from\s+([^(\[\n\r#]+)",
        re.IGNORECASE,
    )
    _BODY_FROM_RE = re.compile(
        r"(?:^|\n)\s*(?:Receipt|Invoice|Payment)\s+from\s+([^\n\r]+)",
        re.IGNORECASE,
    )
    _BODY_MERCHANT_LABEL_RE = re.compile(
        r"(?:^|\n)\s*(?:Merchant|Vendor|Billed\s+by|Sold\s+by)\s*[:：]\s*([^\n\r]+)",
        re.IGNORECASE,
    )

    _GENERIC_NAMES = frozenset(
        {
            "stripe",
            "stripe, inc",
            "stripe, inc.",
            "stripe inc",
            "stripe inc.",
            "stripe receipts",
            "stripe billing",
            "stripe support",
            "billing",
            "receipts",
            "receipt",
            "invoice",
            "invoices",
            "payments",
            "payment",
            "no-reply",
            "noreply",
            "support",
            "notifications",
            "accounts",
        }
    )

    _GENERIC_DOMAINS = frozenset(
        {
            "stripe.com",
            "gmail.com",
            "googlemail.com",
            "outlook.com",
            "hotmail.com",
            "live.com",
            "yahoo.com",
            "icloud.com",
            "me.com",
            "protonmail.com",
            "proton.me",
            "qq.com",
            "163.com",
        }
    )

    _ACTION_TYPE_MAP = {
        "email": "email",
        "email_and_portal": "email_or_form",
        "portal": "web_form",
    }

    @classmethod
    def is_stripe_email(cls, email: EmailMessage) -> bool:
        """Return True if the email appears to be a Stripe receipt/invoice or
        contains Stripe billing markers or invoice/charge IDs."""
        attachments_text = " ".join(email.attachments or [])
        combined = f"{email.sender}\n{email.subject}\n{email.body}\n{attachments_text}"
        lowered = combined.lower()

        if any(marker in lowered for marker in cls._STRIPE_LITERAL_MARKERS):
            return True
        if cls._STRIPE_WORD_RE.search(combined):
            return True
        if cls._INV_ID_RE.search(combined):
            return True
        if cls._STRIPE_INVOICE_OBJ_RE.search(combined):
            return True
        if cls._STRIPE_CHARGE_OBJ_RE.search(combined):
            return True
        return False

    @classmethod
    def extract_invoice_id(cls, text: str) -> str | None:
        """Extract a Stripe invoice/receipt/charge identifier from text."""
        if not text:
            return None

        match = cls._INV_ID_RE.search(text)
        if match:
            return match.group(1).rstrip("-.,;:)")

        for pattern in cls._LABELED_INVOICE_PATTERNS:
            match = pattern.search(text)
            if match:
                return match.group(1).rstrip("-.,;:)")

        match = cls._STRIPE_INVOICE_OBJ_RE.search(text)
        if match:
            return match.group(1)

        match = cls._STRIPE_CHARGE_OBJ_RE.search(text)
        if match:
            return match.group(1)

        for pattern in cls._LABELED_RECEIPT_PATTERNS:
            match = pattern.search(text)
            if match:
                return match.group(1).rstrip("-.,;:)")

        return None

    @classmethod
    def _clean_merchant_name(cls, raw: str) -> str:
        cleaned = raw.strip()
        cleaned = re.sub(
            r"\s*(?:via|powered\s+by|processed\s+by)\s+stripe.*$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\s*\([^)]*stripe[^)]*\)\s*$", "", cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.strip(" \t\r\n.,;:-_–—|")
        return cleaned

    @classmethod
    def _is_generic_or_stripe(cls, name: str) -> bool:
        normalized = name.strip().lower().rstrip(".")
        if not normalized:
            return True
        if normalized in cls._GENERIC_NAMES:
            return True
        if normalized.startswith("stripe ") or normalized == "stripe":
            return True
        return False

    @classmethod
    def _extract_sender_candidates(cls, sender: str) -> tuple[str | None, str | None]:
        """Return (display_name, domain_label) from an email sender header,
        filtering out Stripe and generic mail providers."""
        display_name, addr = parseaddr(sender or "")
        clean_display = cls._clean_merchant_name(display_name)
        if cls._is_generic_or_stripe(clean_display):
            clean_display = None

        domain_label: str | None = None
        if "@" in addr:
            domain = addr.split("@", 1)[1].strip().lower()
            parts = domain.split(".")
            root_domain = ".".join(parts[-2:]) if len(parts) >= 2 else domain
            if root_domain not in cls._GENERIC_DOMAINS and domain not in cls._GENERIC_DOMAINS:
                stem = parts[-2] if len(parts) >= 2 else parts[0]
                if stem and stem not in cls._GENERIC_NAMES:
                    domain_label = stem.capitalize()

        return clean_display, domain_label

    @classmethod
    def identify_merchant(
        cls,
        email: EmailMessage,
        kb: KnowledgeBase,
    ) -> tuple[str | None, str]:
        """Identify the actual underlying merchant behind a Stripe email.

        Resolves against ``kb.resolve_merchant()`` using subject, body
        ("Receipt from ..."), and sender name/domain. Never returns "Stripe"
        when an underlying merchant name is present.
        """
        subject = email.subject or ""
        body = email.body or ""
        sender = email.sender or ""

        extracted_names: list[str] = []

        for pattern, source in (
            (cls._SUBJECT_FROM_RE, subject),
            (cls._BODY_FROM_RE, body),
            (cls._BODY_MERCHANT_LABEL_RE, body),
        ):
            match = pattern.search(source)
            if match:
                candidate = cls._clean_merchant_name(match.group(1))
                if candidate and not cls._is_generic_or_stripe(candidate):
                    extracted_names.append(candidate)

        sender_display, sender_domain = cls._extract_sender_candidates(sender)
        if sender_display:
            extracted_names.append(sender_display)
        if sender_domain:
            extracted_names.append(sender_domain)

        # 1. Try resolving high-signal extracted snippets against the knowledge base
        kb_search_order: list[str] = [
            *extracted_names,
            subject,
            sender,
            body,
        ]
        for text in kb_search_order:
            if not text:
                continue
            merchant_key, merchant_info = kb.resolve_merchant(text)
            if merchant_key:
                display = (
                    merchant_info.get("display_name")
                    if isinstance(merchant_info, dict)
                    else None
                )
                return merchant_key, display or merchant_key

        # 2. Fall back to the best non-Stripe merchant name extracted from the email
        if extracted_names:
            return None, extracted_names[0]

        return None, "Unknown Stripe Merchant"

    @classmethod
    def recommend_portal(
        cls,
        merchant_key: str | None,
        merchant_name: str,
        kb: KnowledgeBase,
    ) -> PortalRecommendation:
        """Recommend the merchant's direct cancellation/refund portal, or fall
        back to Stripe's official charge-lookup portal for unknown merchants."""
        rules = kb.get_official_rules()
        stripe_rules = rules.get("channels", {}).get("stripe", {})
        merchants = rules.get("merchants", {})

        default_lookup_url = stripe_rules.get(
            "general_lookup_url",
            "https://support.stripe.com/charge-lookup",
        )
        default_policy_url = stripe_rules.get(
            "policy_url",
            "https://support.stripe.com/questions/unknown-charge-from-stripe",
        )
        default_verified_at = (
            stripe_rules.get("verified_at")
            or rules.get("last_updated")
            or ""
        )
        processor_note = stripe_rules.get(
            "processor_role",
            "Stripe 是支付处理通道，通常不直接向消费者裁决或发放退款。遇到 Stripe 扣款争议，应直接通过实际收款商家的订阅管理页取消续费并联系其官方客服。",
        )

        resolved_key: str | None = None
        merchant_entry: dict | None = None

        if merchant_key and merchant_key in merchants:
            resolved_key = merchant_key
            merchant_entry = merchants[merchant_key]
        elif merchant_name:
            r_key, r_entry = kb.resolve_merchant(merchant_name)
            if r_key and isinstance(r_entry, dict):
                resolved_key = r_key
                merchant_entry = r_entry

        if merchant_entry is not None:
            display_name = (
                merchant_entry.get("display_name")
                or merchant_name
                or resolved_key
                or "Unknown Stripe Merchant"
            )
            support_channel = merchant_entry.get("support_channel", {})
            support_email = support_channel.get("email")
            channel_type = support_channel.get("type", "")
            action_type = cls._ACTION_TYPE_MAP.get(
                channel_type,
                "email_or_form" if support_email else "web_form",
            )
            subscription_manage_url = merchant_entry.get("subscription_manage_url")
            portal_url = (
                support_channel.get("portal_url")
                or subscription_manage_url
                or default_lookup_url
            )
            policy_url = merchant_entry.get("refund_policy_url") or default_policy_url
            verified_at = merchant_entry.get("verified_at") or default_verified_at
            merchant_notes = merchant_entry.get("notes", "")
            combined_notes = (
                f"{processor_note} {merchant_notes}".strip()
                if merchant_notes
                else processor_note
            )

            return PortalRecommendation(
                channel=Channel.STRIPE,
                merchant=display_name,
                merchant_key=resolved_key,
                handler=f"{display_name} 官方客服（Stripe 仅为支付通道，取消续费与退款由商家直接处理）",
                action_type=action_type,
                support_email=support_email,
                portal_url=portal_url,
                subscription_manage_url=subscription_manage_url,
                policy_url=policy_url,
                verified_at=verified_at,
                notes=combined_notes,
            )

        fallback_merchant = (
            merchant_name.strip()
            if merchant_name and not cls._is_generic_or_stripe(merchant_name)
            else "Unknown Stripe Merchant"
        )
        return PortalRecommendation(
            channel=Channel.STRIPE,
            merchant=fallback_merchant,
            merchant_key=None,
            handler="Stripe 官方扣款查询入口（请先确认实际收款商家并联系商家直接处理退款）",
            action_type="web_form",
            support_email=None,
            portal_url=default_lookup_url,
            subscription_manage_url=None,
            policy_url=default_policy_url,
            verified_at=default_verified_at,
            notes=processor_note,
        )
