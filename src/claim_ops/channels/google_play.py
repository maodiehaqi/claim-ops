from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from claim_ops.knowledge.loader import KnowledgeBase
from claim_ops.models import Channel, EmailMessage, PortalRecommendation

_GPA_ORDER_RE = re.compile(
    r"\bGPA\.\d{4}-\d{4}-\d{4}-\d{4,6}(?:\.\.\d+)?\b",
    re.IGNORECASE,
)

_GOOGLE_PLAY_SENDERS = (
    "googleplay-noreply@google.com",
    "payments-noreply@google.com",
)

_ITEM_PATTERNS = (
    re.compile(r"^\s*Item\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(
        r"Your\s+subscription\s+to\s+(.+?)\s+(?:was|has\s+been|is)\s+cancel",
        re.IGNORECASE,
    ),
    re.compile(
        r"Your\s+(.+?)\s+subscription\s+on\s+Google\s+Play",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*(?:App|Merchant|Developer)\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE),
)

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%b %d, %Y %I:%M:%S %p %Z",
    "%b %d, %Y %I:%M %p %Z",
    "%b %d, %Y",
    "%B %d, %Y",
    "%Y/%m/%d",
)


def _parse_utc_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None

    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    for fmt in _DATE_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


class GooglePlayRouter:
    """Detection, extraction, and official portal routing for Google Play disputes."""

    @staticmethod
    def is_google_play_email(email: EmailMessage) -> bool:
        sender_lower = (email.sender or "").lower()
        if any(addr in sender_lower for addr in _GOOGLE_PLAY_SENDERS):
            return True

        combined = f"{email.sender}\n{email.subject}\n{email.body}"
        if GooglePlayRouter.extract_gpa_order_id(combined) is not None:
            return True

        combined_lower = combined.lower()
        if "google play" in combined_lower or "play.google.com" in combined_lower:
            return True

        return False

    @staticmethod
    def extract_gpa_order_id(text: str) -> str | None:
        if not text:
            return None
        match = _GPA_ORDER_RE.search(text)
        if not match:
            return None
        matched = match.group(0)
        return "GPA." + matched[4:]

    @staticmethod
    def identify_merchant(email: EmailMessage, kb: KnowledgeBase) -> tuple[str | None, str]:
        extracted_candidate: str | None = None
        subject_and_body = f"{email.subject}\n{email.body}"

        for pattern in _ITEM_PATTERNS:
            match = pattern.search(subject_and_body)
            if match:
                candidate = match.group(1).strip()
                if candidate:
                    extracted_candidate = candidate
                    merchant_key, merchant_dict = kb.resolve_merchant(candidate)
                    if merchant_key is not None and merchant_dict is not None:
                        return merchant_key, str(merchant_dict.get("display_name") or merchant_key)

        merchant_key, merchant_dict = kb.resolve_merchant(subject_and_body)
        if merchant_key is not None and merchant_dict is not None:
            return merchant_key, str(merchant_dict.get("display_name") or merchant_key)

        if extracted_candidate:
            return None, extracted_candidate

        return None, "Unknown Google Play App"

    @staticmethod
    def recommend_portal(
        charge_date: str | None,
        merchant_key: str | None,
        kb: KnowledgeBase,
        now: datetime | None = None,
    ) -> PortalRecommendation:
        channel_rules = kb.get_channel_rules(Channel.GOOGLE_PLAY)
        rules_list: list[dict[str, Any]] = channel_rules.get("rules", [])
        rule_by_id = {r.get("id"): r for r in rules_list if isinstance(r, dict)}

        within_rule = rule_by_id.get("gp-within-48h", {})
        over_rule = rule_by_id.get("gp-over-48h-or-service-issue", {})

        merchant_dict = kb.get_merchant(merchant_key) if merchant_key else None
        merchant_name = (
            str(merchant_dict.get("display_name"))
            if merchant_dict and merchant_dict.get("display_name")
            else (merchant_key or "Google Play App")
        )
        support_channel = (
            merchant_dict.get("support_channel", {})
            if isinstance(merchant_dict, dict)
            else {}
        )
        merchant_support_email = (
            support_channel.get("email") if isinstance(support_channel, dict) else None
        )
        merchant_portal_url = (
            support_channel.get("portal_url") if isinstance(support_channel, dict) else None
        )

        now_utc = (
            now.replace(tzinfo=timezone.utc)
            if (now is not None and now.tzinfo is None)
            else (now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc))
        )
        charge_dt = _parse_utc_datetime(charge_date)
        within_48h = False
        if charge_dt is not None:
            elapsed = now_utc - charge_dt
            within_48h = elapsed <= timedelta(hours=48)

        default_sub_manage_url = "https://play.google.com/store/account/subscriptions"
        default_policy_url = "https://support.google.com/googleplay/answer/2479637"
        default_verified_at = str(
            kb.get_official_rules().get("last_updated", "2026-11-21")
        )

        if within_48h:
            rule_notes = str(
                within_rule.get(
                    "notes",
                    "需确认先在 Google Play 订阅页取消自动续费；取消续费不会自动触发退款，退款需单独提交。",
                )
            )
            return PortalRecommendation(
                channel=Channel.GOOGLE_PLAY,
                merchant=merchant_name,
                merchant_key=merchant_key,
                handler=str(within_rule.get("handler", "Google Play 平台退款")),
                action_type=str(within_rule.get("action_type", "web_form")),
                support_email=None,
                portal_url=str(
                    within_rule.get(
                        "portal_url",
                        "https://support.google.com/googleplay/workflow/9813244",
                    )
                ),
                subscription_manage_url=str(
                    within_rule.get("subscription_manage_url", default_sub_manage_url)
                ),
                policy_url=str(within_rule.get("policy_url", default_policy_url)),
                verified_at=str(within_rule.get("verified_at", default_verified_at)),
                notes=rule_notes,
            )

        gp_appeal_url = str(
            over_rule.get("portal_url", "https://support.google.com/googleplay/answer/7205930")
        )
        notes_parts: list[str] = [
            "取消自动续费与申请退款是两步独立操作：请先在 Google Play 订阅页确认已取消续费，取消续费不会自动触发历史扣款退款。"
        ]
        if over_rule.get("notes"):
            notes_parts.append(str(over_rule["notes"]))
        if merchant_dict and merchant_dict.get("notes"):
            notes_parts.append(str(merchant_dict["notes"]))
        if merchant_portal_url and merchant_portal_url != gp_appeal_url:
            notes_parts.append(f"Google Play 开发者联系与申诉说明：{gp_appeal_url}")

        return PortalRecommendation(
            channel=Channel.GOOGLE_PLAY,
            merchant=merchant_name,
            merchant_key=merchant_key,
            handler=str(
                over_rule.get(
                    "handler",
                    "应用开发者支持（附 GPA 订单号） / Google Play 政策申诉",
                )
            ),
            action_type=str(over_rule.get("action_type", "email_or_form")),
            support_email=merchant_support_email,
            portal_url=str(merchant_portal_url or gp_appeal_url),
            subscription_manage_url=str(
                over_rule.get("subscription_manage_url", default_sub_manage_url)
            ),
            policy_url=str(over_rule.get("policy_url", default_policy_url)),
            verified_at=str(over_rule.get("verified_at", default_verified_at)),
            notes=" ".join(notes_parts),
        )
