"""Deterministic rule-based extractor and support reply classifier.

Works 100% offline without any AI API key or external network dependency.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from claim_ops.models import Channel, DisputeType, EmailMessage, SupportIntent

if TYPE_CHECKING:
    from claim_ops.knowledge.loader import KnowledgeBase

# --- Regex patterns ---

GPA_ORDER_RE = re.compile(r"\b(GPA\.\d{4}-\d{4}-\d{4}-\d{4,6})\b", re.IGNORECASE)
STRIPE_INV_RE = re.compile(r"\b(INV-[A-Z0-9][A-Z0-9-]{3,})\b", re.IGNORECASE)
GENERIC_INVOICE_RE = re.compile(
    r"(?:Invoice\s*(?:Number|No\.?|ID|#)|Order\s*(?:number|ID|#))\s*[:#]?\s*([A-Z0-9][A-Z0-9._-]{4,})",
    re.IGNORECASE,
)
RECEIPT_NUM_RE = re.compile(
    r"Receipt\s*(?:Number|No\.?|ID|#)\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{3,})",
    re.IGNORECASE,
)

CANCEL_REF_LABELED_RE = re.compile(
    r"Cancellation\s+(?:Reference|Ref\.?|ID|Number|Code)\s*[:#]?\s*([A-Z0-9][A-Z0-9_-]{3,})",
    re.IGNORECASE,
)
CANCEL_REF_TOKEN_RE = re.compile(
    r"\b((?:GP-)?CANCEL-[A-Z0-9][A-Z0-9-]{2,})\b",
    re.IGNORECASE,
)

CURRENCY_SYMBOL_MAP = {
    "$": "USD",
    "¥": "CNY",
    "￥": "CNY",
    "€": "EUR",
    "£": "GBP",
}

LABELED_AMOUNT_RE = re.compile(
    r"(?:Amount\s+paid|Total|Price|Amount\s+charged|Refund(?:\s+of)?)\s*[:\-]?\s*"
    r"(?:([\$¥￥€£])\s*|(USD|CNY|RMB|EUR|GBP)\s+)?"
    r"(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s*"
    r"(USD|CNY|RMB|EUR|GBP|美元|美金|人民币|元|欧元|英镑)?",
    re.IGNORECASE,
)

SYMBOL_AMOUNT_RE = re.compile(
    r"([\$¥￥€£])\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s*(USD|CNY|RMB|EUR|GBP)?",
    re.IGNORECASE,
)

SUFFIX_AMOUNT_RE = re.compile(
    r"\b(\d+(?:,\d{3})*(?:\.\d{1,2})?)\s*(USD|CNY|RMB|EUR|GBP|美元|美金|人民币|元|欧元|英镑)\b",
    re.IGNORECASE,
)

# Date patterns
ISO_DATE_RE = re.compile(r"\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b")
MONTH_NAME_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)
DAY_MONTH_YEAR_RE = re.compile(
    r"\b(\d{1,2})\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(\d{4})\b",
    re.IGNORECASE,
)

MONTH_MAP = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

# Sensitive info patterns (full PAN, CVV, bank account, national ID/SSN/passport)
FULL_CARD_RE = re.compile(r"(?<!\d)(?:\d{4}[-\s]?){3}\d{4}(?!\d)")
CVV_RE = re.compile(r"\b(?:cvv|cvc|security\s+code)\s*[:#]?\s*\d{3,4}\b", re.IGNORECASE)
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
CN_ID_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")
SENSITIVE_KEYWORD_RE = re.compile(
    r"(?:bank\s+account\s+number|routing\s+number|iban\s*[:#]?\s*[A-Z]{2}\d{2}|"
    r"passport\s+(?:number|no\.?)|national\s+id|social\s+security|身份证号|银行卡号|完整卡号)",
    re.IGNORECASE,
)

_FALLBACK_MERCHANT_KEYWORDS = [
    ("anthropic_claude", "Claude (Anthropic)", ["claude", "anthropic", "claude pro"]),
    ("cursor", "Cursor (Anysphere)", ["cursor", "anysphere", "cursor pro"]),
    ("notion", "Notion", ["notion", "notion plus", "makenotion"]),
    ("openai", "OpenAI (ChatGPT Plus)", ["openai", "chatgpt", "chatgpt plus"]),
    ("duolingo", "Duolingo", ["duolingo", "super duolingo"]),
]


def _normalize_currency(symbol: str | None, code: str | None) -> str:
    if code:
        upper = code.upper()
        if upper in ("USD", "CNY", "EUR", "GBP"):
            return upper
        if upper == "RMB":
            return "CNY"
        if code in ("美元", "美金"):
            return "USD"
        if code in ("人民币", "元"):
            return "CNY"
        if code == "欧元":
            return "EUR"
        if code == "英镑":
            return "GBP"
    if symbol and symbol in CURRENCY_SYMBOL_MAP:
        return CURRENCY_SYMBOL_MAP[symbol]
    return "USD"


def parse_date_to_iso(text: str) -> str | None:
    """Parse the first recognizable date in text into YYYY-MM-DD."""
    if not text:
        return None

    m = ISO_DATE_RE.search(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"

    m = MONTH_NAME_DATE_RE.search(text)
    if m:
        month_num = MONTH_MAP.get(m.group(1).lower())
        day = int(m.group(2))
        year = int(m.group(3))
        if month_num and 1 <= day <= 31 and 1990 <= year <= 2100:
            return f"{year:04d}-{month_num:02d}-{day:02d}"

    m = DAY_MONTH_YEAR_RE.search(text)
    if m:
        day = int(m.group(1))
        month_num = MONTH_MAP.get(m.group(2).lower())
        year = int(m.group(3))
        if month_num and 1 <= day <= 31 and 1990 <= year <= 2100:
            return f"{year:04d}-{month_num:02d}-{day:02d}"

    return None


def _extract_amount_and_currency(text: str, prefer_labeled: bool = True) -> tuple[float | None, str]:
    """Extract numeric amount and normalized currency code from text."""
    if not text:
        return None, "USD"

    if prefer_labeled:
        m = LABELED_AMOUNT_RE.search(text)
        if m:
            sym, prefix_code, num_str, suffix_code = m.groups()
            try:
                val = float(num_str.replace(",", ""))
                curr = _normalize_currency(sym, suffix_code or prefix_code)
                return val, curr
            except ValueError:
                pass

    m = SYMBOL_AMOUNT_RE.search(text)
    if m:
        sym, num_str, suffix_code = m.groups()
        try:
            val = float(num_str.replace(",", ""))
            curr = _normalize_currency(sym, suffix_code)
            return val, curr
        except ValueError:
            pass

    m = SUFFIX_AMOUNT_RE.search(text)
    if m:
        num_str, suffix_code = m.groups()
        try:
            val = float(num_str.replace(",", ""))
            curr = _normalize_currency(None, suffix_code)
            return val, curr
        except ValueError:
            pass

    return None, "USD"


def _extract_order_id(text: str) -> str | None:
    if not text:
        return None
    m = GPA_ORDER_RE.search(text)
    if m:
        return m.group(1).upper()
    m = STRIPE_INV_RE.search(text)
    if m:
        return m.group(1).upper()
    m = GENERIC_INVOICE_RE.search(text)
    if m:
        candidate = m.group(1).strip(".,;)")
        if len(candidate) >= 4:
            return candidate
    m = RECEIPT_NUM_RE.search(text)
    if m:
        return m.group(1).strip(".,;)")
    return None


def _extract_cancellation_ref(text: str) -> str | None:
    if not text:
        return None
    m = CANCEL_REF_LABELED_RE.search(text)
    if m:
        return m.group(1).strip(".,;)")
    m = CANCEL_REF_TOKEN_RE.search(text)
    if m:
        return m.group(1).upper()
    return None


def _resolve_merchant_safe(text: str, kb: KnowledgeBase | None) -> tuple[str | None, str | None, list[str]]:
    """Resolve merchant key, display name, and aliases using kb or built-in fallback."""
    if kb is not None and hasattr(kb, "resolve_merchant"):
        merchant_key, merchant_info = kb.resolve_merchant(text)
        if merchant_key and isinstance(merchant_info, dict):
            display_name = merchant_info.get("display_name") or merchant_key
            aliases = list(merchant_info.get("aliases") or [])
            return merchant_key, display_name, aliases

    lower = text.lower()
    for key, display_name, aliases in _FALLBACK_MERCHANT_KEYWORDS:
        for alias in aliases:
            if alias in lower:
                return key, display_name, aliases
    return None, None, []


def _detect_sensitive_content(text: str) -> bool:
    """Return True if text contains full card numbers, CVV, bank account, or ID numbers.

    Standard receipts with masked last-4 digits (e.g. 'Visa ending in 4242') return False.
    """
    if not text:
        return False

    # Mask out GPA order IDs before checking for 16-digit card numbers
    scrubbed = GPA_ORDER_RE.sub(" ", text)

    if FULL_CARD_RE.search(scrubbed):
        return True
    if CVV_RE.search(scrubbed):
        return True
    if SSN_RE.search(scrubbed):
        return True
    if CN_ID_RE.search(scrubbed):
        return True
    if SENSITIVE_KEYWORD_RE.search(scrubbed):
        return True
    return False


def parse_user_description(text: str, kb: KnowledgeBase | None = None) -> dict[str, Any]:
    """Parse a user's natural-language dispute description into structured hints.

    Returns a dict with:
      - merchant_hints: list[str]
      - merchant_key: str | None
      - merchant_name: str | None
      - channel_hints: list[str]
      - channel: Channel
      - dispute_type: DisputeType
      - amount: float | None
      - currency: str
      - order_id_hint: str | None
      - search_keywords: list[str]
    """
    raw = text or ""
    lower = raw.lower()

    merchant_key, merchant_name, aliases = _resolve_merchant_safe(raw, kb)
    merchant_hints: list[str] = []
    if merchant_name:
        merchant_hints.append(merchant_name)
    if merchant_key and merchant_key not in merchant_hints:
        merchant_hints.append(merchant_key)
    for alias in aliases:
        if alias in lower and alias not in merchant_hints:
            merchant_hints.append(alias)

    # Channel hints
    channel_hints: list[str] = []
    gp_markers = (
        "google play", "googleplay", "play store", "play商店", "谷歌商店",
        "谷歌play", "gpa.", "安卓订阅", "android订阅",
    )
    stripe_markers = ("stripe", "invoice", "inv-", "网页订阅", "网页版", "官网订阅")

    if any(marker in lower for marker in gp_markers) or re.search(r"\bgp\b", lower):
        channel_hints.append(Channel.GOOGLE_PLAY.value)
    if any(marker in lower for marker in stripe_markers):
        channel_hints.append(Channel.STRIPE.value)

    if len(channel_hints) == 1:
        channel = Channel(channel_hints[0])
    elif Channel.GOOGLE_PLAY.value in channel_hints and "gpa." in lower:
        channel = Channel.GOOGLE_PLAY
    elif Channel.STRIPE.value in channel_hints and "inv-" in lower:
        channel = Channel.STRIPE
    elif channel_hints:
        channel = Channel(channel_hints[0])
    else:
        channel = Channel.UNKNOWN

    # Dispute type classification
    duplicate_markers = (
        "重复", "扣了两次", "两次扣款", "两笔", "双倍", "duplicate",
        "charged twice", "double charge", "billed twice", "two charges",
    )
    cancel_markers = (
        "取消后", "已取消", "退订后", "取消续费", "关了自动续费", "关闭续费",
        "忘记取消", "自动续费", "canceled", "cancelled", "after cancel",
        "still charged", "auto-renew", "auto renew", "unsubscribed",
    )
    unavailable_markers = (
        "不可用", "用不了", "无法使用", "宕机", "故障", "登不上",
        "service unavailable", "not working", "outage", "broken", "can't access",
    )
    unauth_markers = (
        "未授权", "盗刷", "不知情", "没买过", "陌生扣款",
        "unauthorized", "unauthorised", "fraud", "unknown charge", "didn't authorize",
    )

    if any(m in lower for m in duplicate_markers):
        dispute_type = DisputeType.DUPLICATE_CHARGE
    elif any(m in lower for m in cancel_markers):
        dispute_type = DisputeType.CHARGED_AFTER_CANCEL
    elif any(m in lower for m in unavailable_markers):
        dispute_type = DisputeType.SERVICE_UNAVAILABLE
    elif any(m in lower for m in unauth_markers):
        dispute_type = DisputeType.UNAUTHORIZED_OR_OTHER
    else:
        dispute_type = DisputeType.CHARGED_AFTER_CANCEL

    amount, currency = _extract_amount_and_currency(raw, prefer_labeled=False)
    order_id_hint = _extract_order_id(raw)

    # Build Gmail search keywords (deduplicated, preserving order)
    keywords: list[str] = []
    if order_id_hint:
        keywords.append(order_id_hint)
    if merchant_name:
        # Use primary brand token (e.g., "Claude", "Cursor", "Notion")
        primary_brand = merchant_name.split("(")[0].strip()
        if primary_brand:
            keywords.append(primary_brand)
    for alias in aliases[:2]:
        if alias not in [k.lower() for k in keywords]:
            keywords.append(alias)
    if Channel.GOOGLE_PLAY.value in channel_hints:
        keywords.append("Google Play")
    if Channel.STRIPE.value in channel_hints:
        keywords.append("Stripe")
    if not keywords:
        # Fallback: extract English capitalized words / tokens from description
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9.]{2,}", raw)
        for tok in tokens[:3]:
            if tok.lower() not in {"usd", "cny", "eur", "the", "and", "for", "was"}:
                keywords.append(tok)

    deduped_keywords: list[str] = []
    seen_kw: set[str] = set()
    for kw in keywords:
        kl = kw.lower().strip()
        if kl and kl not in seen_kw:
            seen_kw.add(kl)
            deduped_keywords.append(kw.strip())

    return {
        "merchant_hints": merchant_hints,
        "merchant_key": merchant_key,
        "merchant_name": merchant_name,
        "channel_hints": channel_hints,
        "channel": channel,
        "dispute_type": dispute_type,
        "amount": amount,
        "currency": currency,
        "order_id_hint": order_id_hint,
        "search_keywords": deduped_keywords,
    }


def _classify_email_category(email: EmailMessage) -> str:
    """Classify an email into receipt | cancellation | support_inbound | support_outbound | bank_notice."""
    labels_lower = {lbl.lower() for lbl in (email.labels or [])}
    sender_lower = (email.sender or "").lower()
    subject_lower = (email.subject or "").lower()
    body_lower = (email.body or "").lower()
    combined = f"{subject_lower}\n{body_lower}"

    if "sent" in labels_lower:
        return "support_outbound"

    # Bank / card issuer notice
    bank_markers = (
        "chargeback", "card dispute", "bank statement", "credit card alert",
        "发卡行", "银行账单", "信用卡通知", "拒付", "争议受理",
    )
    if any(m in combined for m in bank_markers) and "receipt" not in labels_lower:
        return "bank_notice"

    # Support inbound reply (Re: thread or explicit support team conversation)
    is_reply_subject = subject_lower.startswith("re:") or "refund request" in subject_lower
    is_support_sender = any(
        tok in sender_lower
        for tok in ("support@", "team@", "help@", "care@", "billing team", "support <")
    )
    has_support_greeting = any(
        phrase in body_lower
        for phrase in (
            "thank you for reaching out",
            "thanks for contacting",
            "thank you for contacting",
            "thank you for sending your",
            "before we can approve",
            "to verify eligibility",
            "have approved a full refund",
        )
    )
    if (is_reply_subject and (is_support_sender or has_support_greeting)) or has_support_greeting:
        return "support_inbound"

    # Cancellation confirmation email
    has_cancel_signal = any(
        phrase in combined
        for phrase in (
            "has been canceled",
            "has been cancelled",
            "is canceled",
            "is cancelled",
            "was canceled",
            "was cancelled",
            "cancellation reference",
            "cancellation id",
            "subscription canceled",
            "subscription cancelled",
            "取消确认",
            "已取消订阅",
        )
    )
    has_charge_amount_signal = any(
        phrase in body_lower for phrase in ("amount paid:", "total:", "order number: gpa.")
    )
    if has_cancel_signal and not has_charge_amount_signal:
        return "cancellation"

    # Payment receipt / invoice
    if "receipt" in labels_lower or any(
        phrase in combined
        for phrase in (
            "receipt", "invoice", "amount paid", "order number:", "order receipt",
            "收据", "发票", "扣款成功",
        )
    ):
        return "receipt"

    if is_support_sender or is_reply_subject:
        return "support_inbound"

    return "receipt"


def _extract_merchant_fallback(email: EmailMessage) -> str:
    """Extract a readable merchant name from email body or sender header."""
    body = email.body or ""
    m = re.search(r"Receipt\s+from\s+([^\n(]+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip(" .,")

    m = re.search(r"Item:\s*([^\n(]+)", body, re.IGNORECASE)
    if m:
        return m.group(1).strip(" .,")

    sender = email.sender or ""
    if "<" in sender:
        name = sender.split("<", 1)[0].strip().strip('"')
        if name:
            return name
    return sender.strip() or "Unknown Merchant"


def extract_email_facts(email: EmailMessage, kb: KnowledgeBase | None = None) -> dict[str, Any]:
    """Deterministically extract structured facts from an EmailMessage."""
    combined = f"{email.sender}\n{email.subject}\n{email.body}"
    combined_lower = combined.lower()

    category = _classify_email_category(email)
    order_id = _extract_order_id(combined)
    cancellation_ref = _extract_cancellation_ref(combined)

    # Channel detection
    if (order_id and order_id.upper().startswith("GPA.")) or (
        "google play" in combined_lower or "googleplay-noreply@google.com" in combined_lower
    ):
        channel = Channel.GOOGLE_PLAY
    elif (order_id and order_id.upper().startswith("INV-")) or (
        "stripe" in combined_lower or "powered by stripe" in combined_lower or "processed by stripe" in combined_lower
    ):
        channel = Channel.STRIPE
    else:
        channel = Channel.UNKNOWN

    # Merchant resolution
    merchant_key, merchant_name, _ = _resolve_merchant_safe(combined, kb)
    merchant = merchant_name or _extract_merchant_fallback(email)

    # Amount & currency
    amount, currency = _extract_amount_and_currency(email.body or "", prefer_labeled=True)
    if amount is None:
        amount, currency = _extract_amount_and_currency(email.subject or "", prefer_labeled=False)

    # Date extraction (prefer explicit body date like "Date paid:" / "Order date:", fallback to email.date)
    extracted_date: str | None = None
    for label_pat in (
        r"Date\s+paid\s*[:\-]?\s*([^\n]+)",
        r"Order\s+date\s*[:\-]?\s*([^\n]+)",
        r"Charge\s+date\s*[:\-]?\s*([^\n]+)",
    ):
        m = re.search(label_pat, email.body or "", re.IGNORECASE)
        if m:
            extracted_date = parse_date_to_iso(m.group(1))
            if extracted_date:
                break
    if not extracted_date:
        extracted_date = parse_date_to_iso(email.date or "")

    # Cancellation date extraction
    cancellation_date: str | None = None
    for cancel_pat in (
        r"cancell?ed\s+(?:as\s+of|on)\s+([^\n.]+)",
        r"Cancellation\s+date\s*[:\-]?\s*([^\n]+)",
    ):
        m = re.search(cancel_pat, email.body or "", re.IGNORECASE)
        if m:
            cancellation_date = parse_date_to_iso(m.group(1))
            if cancellation_date:
                break
    if not cancellation_date and category == "cancellation":
        cancellation_date = extracted_date

    is_sensitive = _detect_sensitive_content(combined)

    return {
        "category": category,
        "channel": channel,
        "merchant": merchant,
        "merchant_key": merchant_key,
        "order_id": order_id,
        "amount": amount,
        "currency": currency,
        "date": extracted_date,
        "cancellation_ref": cancellation_ref,
        "cancellation_date": cancellation_date,
        "is_sensitive": is_sensitive,
    }


def _extract_requested_items(text_lower: str) -> list[str]:
    """Identify specific evidence items requested by support."""
    items: list[str] = []
    checks = [
        (
            "cancellation_ref",
            (
                "cancellation confirmation",
                "cancellation reference",
                "cancellation id",
                "cancellation code",
                "取消确认",
                "取消编号",
            ),
        ),
        (
            "cancellation_date",
            ("cancellation date", "date you canceled", "date you cancelled", "exact cancellation date", "取消日期"),
        ),
        (
            "order_id",
            (
                "order number",
                "gpa order",
                "gpa ",
                "invoice number",
                "stripe invoice",
                "receipt number",
                "订单号",
                "发票号",
            ),
        ),
        (
            "receipt",
            ("receipt", "invoice copy", "proof of purchase", "收据", "购买凭证"),
        ),
        (
            "amount",
            ("amount charged", "charge amount", "扣款金额"),
        ),
        (
            "charge_date",
            ("charge date", "date of charge", "billing date", "扣款日期"),
        ),
        (
            "sensitive_payment_info",
            ("card number", "bank statement", "id document", "passport", "银行卡", "身份证明"),
        ),
    ]
    for item_key, patterns in checks:
        if any(p in text_lower for p in patterns):
            items.append(item_key)
    return items


def classify_support_reply_rules(reply: EmailMessage) -> dict[str, Any]:
    """Deterministic rule-based intent classification for a support reply email.

    Returns:
      {
        "intent": SupportIntent,
        "requested_items": list[str],
        "offered_amount": float | None,
        "redirect_target": str | None,
        "summary": str,
      }
    """
    text = f"{reply.subject or ''}\n{reply.body or ''}"
    body_lower = (reply.body or "").lower()
    text_lower = text.lower()

    requested_items: list[str] = []
    offered_amount: float | None = None
    redirect_target: str | None = None

    # 1. Check for conditional evidence request first (prevents false-positive promise_refund
    #    on phrases like "before we can approve a full refund, could you please provide...")
    request_evidence_markers = (
        "could you please provide",
        "could you provide",
        "please provide",
        "please reply with",
        "please send us",
        "please send your",
        "please share",
        "kindly provide",
        "before we can approve",
        "before we can process",
        "to verify eligibility",
        "请提供",
        "请补充",
        "麻烦提供",
        "请回复提供",
    )
    has_request_evidence = any(m in body_lower for m in request_evidence_markers)

    # 2. Definite full refund approval / processing
    promise_refund_markers = (
        "have approved a full refund",
        "approved a full refund",
        "approved your refund",
        "have approved your refund",
        "refund has been approved",
        "refund has been processed",
        "have processed your refund",
        "have issued a full refund",
        "issued a full refund",
        "issued a refund",
        "full refund has been issued",
        "已批准全额退款",
        "已为您批准退款",
        "已处理您的全额退款",
        "退款已批准",
    )
    has_promise_refund = any(m in body_lower for m in promise_refund_markers) and not (
        "before we can approve" in body_lower or "unable to approve" in body_lower
    )

    # 3. Partial refund / prorated / credit offer
    partial_markers = (
        "partial refund",
        "prorated refund",
        "pro-rated refund",
        "prorated",
        "50% refund",
        "50%",
        "account credit",
        "store credit",
        "credit toward",
        "voucher",
        "部分退款",
        "按比例退款",
        "折算退款",
        "代金券",
    )
    has_partial_offer = any(m in body_lower for m in partial_markers)

    # 4. Explicit redirect to another party
    redirect_patterns = [
        (r"(?:please\s+)?(?:contact|reach\s+out\s+to|submit\s+a\s+request\s+to|request\s+a\s+refund\s+(?:directly\s+)?(?:from|through))\s+google\s+play", "Google Play"),
        (r"(?:联系|找)\s*google\s*play", "Google Play"),
        (r"(?:please\s+)?(?:contact|reach\s+out\s+to)\s+(?:the\s+)?(?:app\s+)?developer", "App Developer"),
        (r"(?:联系|找)(?:应用)?开发者", "App Developer"),
        (r"(?:please\s+)?(?:contact|reach\s+out\s+to)\s+stripe", "Stripe"),
        (r"(?:联系|找)\s*stripe", "Stripe"),
        (r"(?:please\s+)?(?:contact|reach\s+out\s+to)\s+(?:your\s+)?(?:bank|card\s+issuer)", "Card Issuer / Bank"),
        (r"(?:联系|找)(?:您的)?(?:银行|发卡行)", "Card Issuer / Bank"),
    ]
    for pat, target in redirect_patterns:
        if re.search(pat, body_lower):
            redirect_target = target
            break

    # 5. Refusal / denial
    refusal_markers = (
        "cannot refund",
        "can't refund",
        "cannot issue a refund",
        "cannot approve a refund",
        "cannot approve your refund",
        "unable to refund",
        "unable to issue a refund",
        "unable to process a refund",
        "not eligible for a refund",
        "ineligible for a refund",
        "non-refundable",
        "nonrefundable",
        "outside our refund window",
        "outside the refund window",
        "outside refund window",
        "past the refund window",
        "refund request has been denied",
        "decline your refund",
        "declined your refund",
        "无法退款",
        "不予退款",
        "拒绝退款",
        "超过退款期限",
        "不符合退款条件",
    )
    has_refusal = any(m in body_lower for m in refusal_markers)

    # Decide intent by specificity & priority
    if has_promise_refund:
        intent = SupportIntent.PROMISE_REFUND
        amt, _ = _extract_amount_and_currency(reply.body or "", prefer_labeled=True)
        offered_amount = amt
        summary = (
            f"客服已批准全额退款（金额：{offered_amount:.2f}），建议记录获批状态并设置到账核查提醒。"
            if offered_amount is not None
            else "客服已批准全额退款，建议记录获批状态并设置到账核查提醒。"
        )
    elif has_partial_offer:
        intent = SupportIntent.PARTIAL_REFUND_OFFER
        amt, _ = _extract_amount_and_currency(reply.body or "", prefer_labeled=True)
        offered_amount = amt
        summary = (
            f"客服提出部分退款/代金券折中方案（金额：{offered_amount:.2f}），需由用户决定是否接受。"
            if offered_amount is not None
            else "客服提出部分退款或账号代金券方案，需由用户亲自确认是否接受。"
        )
    elif has_request_evidence:
        intent = SupportIntent.REQUEST_EVIDENCE
        requested_items = _extract_requested_items(text_lower)
        items_desc = ", ".join(requested_items) if requested_items else "订单与取消凭证"
        summary = f"客服索要补充材料（{items_desc}），可自动回查邮箱补齐证据并生成回复草稿。"
    elif redirect_target:
        intent = SupportIntent.REDIRECT
        summary = f"客服建议转介至 {redirect_target} 处理，变更收件人或渠道前需用户确认。"
    elif has_refusal:
        intent = SupportIntent.REFUSAL
        summary = "客服拒绝退款，需核对事实时间线并由用户决定是否申诉或升级银行拒付。"
    else:
        intent = SupportIntent.OTHER
        summary = "收到客服回复，未命中明确的标准意图，请人工查看并决定下一步操作。"

    return {
        "intent": intent,
        "requested_items": requested_items,
        "offered_amount": offered_amount,
        "redirect_target": redirect_target,
        "summary": summary,
    }
