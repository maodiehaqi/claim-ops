"""Bank-ready Chargeback / Card Dispute Evidence Pack builder and confirmation flow."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from claim_ops.db import Database
from claim_ops.models import (
    CaseEvent,
    CaseStatus,
    Channel,
    DisputeCase,
    DisputeType,
    EvidenceItem,
    InterventionReason,
    InterventionRecord,
    PortalRecommendation,
)

CONFIRMATION_REASON = (
    "升级银行拒付（Chargeback）可能影响商家账号状态，必须由用户亲自确认后才能标记升级并导出提交。"
)

_REASON_CODES: dict[DisputeType, dict[str, str]] = {
    DisputeType.CHARGED_AFTER_CANCEL: {
        "visa": "Visa 13.2 - Canceled Recurring Transaction",
        "mastercard": "Mastercard 4841 - Canceled Recurring or Digital Goods Transactions",
        "amex": "Amex C08 / C28 - Cancelled Recurring Billing",
        "unionpay": "银联 4532 - 取消循环扣款后仍被扣费",
        "summary": "Visa 13.2 Canceled Recurring Transaction / Mastercard 4841 Canceled Recurring",
    },
    DisputeType.DUPLICATE_CHARGE: {
        "visa": "Visa 12.6.1 - Duplicate Processing",
        "mastercard": "Mastercard 4834 - Point-of-Interaction Error (Duplicate Processing)",
        "amex": "Amex P08 - Duplicate Charge",
        "unionpay": "银联 4512 - 重复扣款 (Duplicate Processing)",
        "summary": "Visa 12.6.1 Duplicate Processing / Mastercard 4834 Duplicate Processing",
    },
    DisputeType.SERVICE_UNAVAILABLE: {
        "visa": "Visa 13.1 - Merchandise / Services Not Received",
        "mastercard": "Mastercard 4855 - Goods or Services Not Provided",
        "amex": "Amex C08 - Goods/Services Not Received or Only Partially Received",
        "unionpay": "银联 4555 - 未收到服务或商品",
        "summary": "Visa 13.1 Services Not Received / Mastercard 4855 Services Not Provided",
    },
    DisputeType.UNAUTHORIZED_OR_OTHER: {
        "visa": "Visa 10.4 - Other Fraud (Card-Absent) / Visa 13.6 - Credit Not Processed",
        "mastercard": "Mastercard 4837 - No Cardholder Authorization / Mastercard 4860 - Credit Not Processed",
        "amex": "Amex F29 - Card Not Present / Amex C05 - Credit Not Processed",
        "unionpay": "银联 - 未经授权交易或承诺退款未到账争议",
        "summary": "Visa 10.4 Unauthorized / Visa 13.6 Credit Not Processed / Mastercard 4837 / 4860",
    },
}

_DISPUTE_TYPE_LABELS: dict[DisputeType, str] = {
    DisputeType.CHARGED_AFTER_CANCEL: "取消续费后仍被扣费 (Charged After Cancellation)",
    DisputeType.DUPLICATE_CHARGE: "重复扣款 (Duplicate Charge)",
    DisputeType.SERVICE_UNAVAILABLE: "服务不可用/未提供 (Service Unavailable)",
    DisputeType.UNAUTHORIZED_OR_OTHER: "未经授权或其他账单争议 (Unauthorized / Other)",
}

_CHANNEL_LABELS: dict[Channel, str] = {
    Channel.GOOGLE_PLAY: "Google Play",
    Channel.STRIPE: "Stripe",
    Channel.UNKNOWN: "未知渠道 (Unknown)",
}

_CATEGORY_LABELS: dict[str, str] = {
    "receipt": "收据/发票",
    "charge": "扣款通知",
    "cancellation": "取消订阅确认",
    "support_outbound": "联系商家/平台记录（发件）",
    "support_inbound": "商家/平台客服回复（收件）",
    "bank_notice": "银行/发卡行通知",
}

_REFUSAL_KEYWORDS = (
    "cannot refund",
    "unable to refund",
    "not eligible",
    "non-refundable",
    "no refund",
    "denied",
    "declined",
    "refuse",
    "拒绝退款",
    "无法退款",
    "不予退款",
    "不符合退款",
)

_MANUAL_SENSITIVE_CHECKLIST: list[dict[str, Any]] = [
    {
        "id": "card_statement_screenshot",
        "item": "银行卡账单/交易入账截图",
        "description": "请从发卡行 App 或网银导出/截取包含扣款日期、入账金额、币种及商家账单描述（Billing Descriptor）的交易记录。",
        "required": True,
        "is_sensitive": True,
        "auto_submitted": False,
    },
    {
        "id": "card_last_4_digits",
        "item": "扣款银行卡后四位（Last 4 Digits）与持卡人核验信息",
        "description": "仅在发卡行官方争议提交页面或官方客服通道手动填写，切勿在非官方渠道泄露完整卡号或 CVV。",
        "required": True,
        "is_sensitive": True,
        "auto_submitted": False,
    },
    {
        "id": "original_receipt_and_cancel_screenshots",
        "item": "原始 PDF 收据附件与订阅页面状态截图",
        "description": "如有邮件中的 PDF 发票/收据或账号「已取消订阅」页面截图，建议作为补充附件一并上传给发卡行。",
        "required": False,
        "is_sensitive": False,
        "auto_submitted": False,
    },
    {
        "id": "id_or_dispute_form",
        "item": "发卡行争议声明表 / 身份证明（如银行要求）",
        "description": "部分发卡行会要求签署书面争议声明表（Cardholder Dispute Form），请仅通过银行官方渠道提交。",
        "required": False,
        "is_sensitive": True,
        "auto_submitted": False,
    },
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_amount(amount: float | None, currency: str) -> str:
    if amount is None:
        return "未知金额"
    return f"{amount:.2f} {currency}"


class ChargebackBuilder:
    """Builds bank-ready Chargeback evidence packs and enforces explicit user confirmation."""

    CONFIRMATION_REASON: str = CONFIRMATION_REASON

    def build_evidence_pack(
        self,
        case: DisputeCase,
        evidence: list[EvidenceItem],
        portal: PortalRecommendation | None = None,
    ) -> dict[str, Any]:
        """Compile a structured, bank-ready Chargeback / Card Dispute Evidence Pack.

        Returns a dict containing both structured JSON sections and a formatted Markdown summary.
        Always sets ``requires_user_confirmation=True`` and never submits sensitive data automatically.
        """
        sorted_evidence = sorted(evidence, key=lambda item: (item.date or "", item.id))
        reason_codes = _REASON_CODES.get(
            case.dispute_type, _REASON_CODES[DisputeType.UNAUTHORIZED_OR_OTHER]
        )

        merchant_name = case.merchant or (portal.merchant if portal else "Unknown Merchant")
        merchant_key = case.merchant_key or (portal.merchant_key if portal else None)

        portal_ref: dict[str, Any] | None = None
        if portal is not None:
            portal_ref = {
                "handler": portal.handler,
                "action_type": portal.action_type,
                "support_email": portal.support_email,
                "portal_url": portal.portal_url,
                "subscription_manage_url": portal.subscription_manage_url,
                "policy_url": portal.policy_url,
                "verified_at": portal.verified_at,
                "notes": portal.notes,
            }

        header: dict[str, Any] = {
            "case_id": case.id,
            "title": case.title,
            "merchant": merchant_name,
            "merchant_key": merchant_key,
            "channel": case.channel.value,
            "channel_label": _CHANNEL_LABELS.get(case.channel, case.channel.value),
            "order_id": case.order_id,
            "amount": case.amount,
            "currency": case.currency,
            "amount_display": _format_amount(case.amount, case.currency),
            "charge_date": case.charge_date,
            "dispute_type": case.dispute_type.value,
            "dispute_type_label": _DISPUTE_TYPE_LABELS.get(
                case.dispute_type, case.dispute_type.value
            ),
            "suggested_reason_code": reason_codes["summary"],
            "reason_codes": dict(reason_codes),
            "case_status": case.status.value,
            "portal_reference": portal_ref,
            "generated_at": _utc_now_iso(),
        }

        timeline: list[dict[str, Any]] = [
            {
                "evidence_id": item.id,
                "email_id": item.email_id,
                "date": item.date,
                "category": item.category,
                "category_label": _CATEGORY_LABELS.get(item.category, item.category),
                "sender": item.sender,
                "subject": item.subject,
                "snippet": item.snippet,
                "extracted_facts": dict(item.extracted_facts),
                "attachments": list(item.attachments),
                "permalink": item.permalink,
                "is_sensitive": item.is_sensitive,
            }
            for item in sorted_evidence
        ]

        merchant_contact_proof = self._build_merchant_contact_proof(
            case, sorted_evidence, portal
        )
        cancellation_proof = self._build_cancellation_proof(case, sorted_evidence)
        manual_checklist = [dict(entry) for entry in _MANUAL_SENSITIVE_CHECKLIST]

        markdown = self._render_markdown(
            header=header,
            timeline=timeline,
            merchant_contact_proof=merchant_contact_proof,
            cancellation_proof=cancellation_proof,
            manual_checklist=manual_checklist,
        )

        return {
            "header": header,
            "timeline": timeline,
            "merchant_contact_proof": merchant_contact_proof,
            "cancellation_proof": cancellation_proof,
            "manual_attachment_checklist": manual_checklist,
            "requires_user_confirmation": True,
            "confirmation_reason": CONFIRMATION_REASON,
            "escalation_confirmed": case.status == CaseStatus.ESCALATED_CHARGEBACK,
            "markdown": markdown,
        }

    def request_chargeback_confirmation(
        self,
        db: Database,
        case: DisputeCase,
        evidence: list[EvidenceItem],
        portal: PortalRecommendation | None = None,
    ) -> dict[str, Any]:
        """Build the Chargeback pack and create a pending user-confirmation intervention.

        Does NOT change ``case.status`` to ``ESCALATED_CHARGEBACK``.
        """
        pack = self.build_evidence_pack(case=case, evidence=evidence, portal=portal)
        now_iso = _utc_now_iso()

        existing_interventions = db.list_interventions(case.id)
        pending: InterventionRecord | None = next(
            (
                rec
                for rec in existing_interventions
                if rec.reason == InterventionReason.CHARGEBACK_ESCALATION
                and not rec.resolved
            ),
            None,
        )

        already_pending = pending is not None
        if pending is None:
            pending = InterventionRecord(
                id=f"int-{uuid.uuid4().hex[:12]}",
                case_id=case.id,
                reason=InterventionReason.CHARGEBACK_ESCALATION,
                reason_label="升级银行拒付（Chargeback）确认",
                detail=CONFIRMATION_REASON,
                required_action=(
                    "请仔细核对银行拒付证据包并亲自确认是否升级为银行拒付（Chargeback）。"
                    "仅在您确认后，系统才会将案件标记为已升级拒付。"
                ),
                resolved=False,
                user_choice=None,
                created_at=now_iso,
                resolved_at=None,
            )
            pending = db.add_intervention(pending)

        event = CaseEvent(
            id=f"evt-{uuid.uuid4().hex[:12]}",
            case_id=case.id,
            event_type="chargeback_confirmation_requested",
            summary="已生成银行拒付（Chargeback）证据包，等待用户亲自确认升级。",
            details={
                "intervention_id": pending.id,
                "already_pending": already_pending,
                "suggested_reason_code": pack["header"]["suggested_reason_code"],
                "evidence_count": len(evidence),
                "case_status": case.status.value,
            },
            created_at=now_iso,
        )
        db.add_event(event)

        return {
            **pack,
            "evidence_pack": pack,
            "intervention": pending,
            "case_status": case.status.value,
        }

    def confirm_chargeback_escalation(
        self,
        db: Database,
        case_id: str,
        user_confirmed: bool = True,
        bank_name: str | None = None,
    ) -> DisputeCase:
        """Record the user's decision on Chargeback escalation.

        Only transitions ``case.status`` to ``CaseStatus.ESCALATED_CHARGEBACK`` when
        ``user_confirmed=True``. Resolves pending ``CHARGEBACK_ESCALATION`` interventions
        and logs a ``CaseEvent``.
        """
        case = db.get_case(case_id)
        if case is None:
            raise ValueError(f"Case not found: {case_id}")

        now_iso = _utc_now_iso()
        cleaned_bank = bank_name.strip() if bank_name and bank_name.strip() else None

        if user_confirmed:
            user_choice = (
                f"confirmed_chargeback:{cleaned_bank}"
                if cleaned_bank
                else "confirmed_chargeback"
            )
        else:
            user_choice = "declined_chargeback"

        resolved_ids: list[str] = []
        for rec in db.list_interventions(case_id):
            if rec.reason == InterventionReason.CHARGEBACK_ESCALATION and not rec.resolved:
                updated_rec = db.resolve_intervention(rec.id, user_choice)
                if updated_rec is not None:
                    resolved_ids.append(updated_rec.id)

        if user_confirmed:
            case = case.model_copy(
                update={
                    "status": CaseStatus.ESCALATED_CHARGEBACK,
                    "updated_at": now_iso,
                }
            )
            case = db.save_case(case)

            bank_suffix = f"（发卡行：{cleaned_bank}）" if cleaned_bank else ""
            event = CaseEvent(
                id=f"evt-{uuid.uuid4().hex[:12]}",
                case_id=case_id,
                event_type="chargeback_escalated",
                summary=f"用户已确认升级银行拒付（Chargeback）{bank_suffix}，案件状态已更新为已升级拒付。",
                details={
                    "user_confirmed": True,
                    "bank_name": cleaned_bank,
                    "resolved_intervention_ids": resolved_ids,
                    "new_status": case.status.value,
                },
                created_at=now_iso,
            )
            db.add_event(event)
        else:
            case = case.model_copy(update={"updated_at": now_iso})
            case = db.save_case(case)

            event = CaseEvent(
                id=f"evt-{uuid.uuid4().hex[:12]}",
                case_id=case_id,
                event_type="chargeback_escalation_declined",
                summary="用户暂不升级银行拒付（Chargeback），维持原案件状态。",
                details={
                    "user_confirmed": False,
                    "bank_name": cleaned_bank,
                    "resolved_intervention_ids": resolved_ids,
                    "case_status": case.status.value,
                },
                created_at=now_iso,
            )
            db.add_event(event)

        return case

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_merchant_contact_proof(
        self,
        case: DisputeCase,
        sorted_evidence: list[EvidenceItem],
        portal: PortalRecommendation | None,
    ) -> dict[str, Any]:
        outbound_items = [e for e in sorted_evidence if e.category == "support_outbound"]
        inbound_items = [e for e in sorted_evidence if e.category == "support_inbound"]
        default_recipient = case.support_recipient or (
            portal.support_email if portal else None
        )

        records: list[dict[str, Any]] = []
        refusal_detected = False

        for item in sorted_evidence:
            if item.category not in ("support_outbound", "support_inbound"):
                continue
            direction = "outbound" if item.category == "support_outbound" else "inbound"
            recipient = (
                item.extracted_facts.get("recipient")
                or item.extracted_facts.get("to")
                or default_recipient
                if direction == "outbound"
                else None
            )
            text_blob = f"{item.subject} {item.snippet}".lower()
            intent = str(item.extracted_facts.get("intent", "")).lower()
            if direction == "inbound" and (
                intent == "refusal"
                or any(kw in text_blob for kw in _REFUSAL_KEYWORDS)
            ):
                refusal_detected = True

            records.append(
                {
                    "evidence_id": item.id,
                    "direction": direction,
                    "date": item.date,
                    "sender": item.sender,
                    "recipient": recipient,
                    "subject": item.subject,
                    "snippet": item.snippet,
                    "permalink": item.permalink,
                    "extracted_facts": dict(item.extracted_facts),
                }
            )

        if case.milestones.refund_approved == "denied":
            refusal_detected = True

        if outbound_items and refusal_detected:
            resolution_status = "refused"
            summary = (
                f"已于 {outbound_items[0].date} 起联系商家/平台"
                f"（共 {len(outbound_items)} 次发信，收到 {len(inbound_items)} 次回复），"
                "对方明确拒绝退款或未解决争议。"
            )
        elif outbound_items and inbound_items:
            resolution_status = "unresolved_after_reply"
            summary = (
                f"已联系商家/平台（共 {len(outbound_items)} 次发信，收到 {len(inbound_items)} 次回复），"
                "但截至目前仍未完成全额退款。"
            )
        elif outbound_items and not inbound_items:
            resolution_status = "no_response"
            summary = (
                f"已于 {outbound_items[0].date} 联系商家/平台（共 {len(outbound_items)} 次发信），"
                "至今未收到有效回复（No Response）。"
            )
        elif inbound_items:
            resolution_status = "refused" if refusal_detected else "inbound_only"
            summary = (
                f"已收录 {len(inbound_items)} 条商家/平台客服回复记录"
                + ("，对方拒绝退款。" if refusal_detected else "，争议尚未解决。")
            )
        else:
            resolution_status = "not_recorded"
            summary = (
                "证据链中暂未记录直接联系商家/平台的邮件往来；"
                "发卡行通常要求先尝试联系商家（或附网页工单截图说明已尝试沟通）。"
            )

        return {
            "has_prior_contact": bool(outbound_items or inbound_items),
            "outbound_attempts_count": len(outbound_items),
            "inbound_replies_count": len(inbound_items),
            "contacted_recipient": default_recipient,
            "contact_dates": [item.date for item in outbound_items],
            "reply_dates": [item.date for item in inbound_items],
            "refusal_detected": refusal_detected,
            "no_response": bool(outbound_items) and not bool(inbound_items),
            "resolution_status": resolution_status,
            "summary": summary,
            "records": records,
        }

    def _build_cancellation_proof(
        self,
        case: DisputeCase,
        sorted_evidence: list[EvidenceItem],
    ) -> dict[str, Any]:
        cancel_items = [e for e in sorted_evidence if e.category == "cancellation"]

        cancellation_ref = case.cancellation_ref
        cancellation_date = case.cancellation_date

        for item in cancel_items:
            if not cancellation_ref:
                cancellation_ref = item.extracted_facts.get("cancellation_ref")
            if not cancellation_date:
                cancellation_date = (
                    item.extracted_facts.get("cancellation_date") or item.date
                )

        if not cancellation_ref or not cancellation_date:
            for item in sorted_evidence:
                if not cancellation_ref and item.extracted_facts.get("cancellation_ref"):
                    cancellation_ref = item.extracted_facts["cancellation_ref"]
                if not cancellation_date and item.extracted_facts.get("cancellation_date"):
                    cancellation_date = item.extracted_facts["cancellation_date"]

        has_proof = bool(cancellation_ref or cancellation_date or cancel_items)

        if has_proof:
            parts = []
            if cancellation_date:
                parts.append(f"取消日期：{cancellation_date}")
            if cancellation_ref:
                parts.append(f"取消确认号：{cancellation_ref}")
            if case.charge_date:
                parts.append(f"争议扣款日期：{case.charge_date}")
            summary = "已具备取消订阅凭证（" + "；".join(parts) + "）。"
        else:
            summary = (
                "暂未在邮箱证据中提取到明确的取消确认编号或取消日期；"
                "如有网页端取消截图，请在提交银行争议时一并附上。"
            )

        return {
            "has_cancellation_proof": has_proof,
            "cancellation_ref": cancellation_ref,
            "cancellation_date": cancellation_date,
            "charge_date": case.charge_date,
            "renewal_canceled_milestone": case.milestones.renewal_canceled,
            "evidence_items": [
                {
                    "evidence_id": item.id,
                    "date": item.date,
                    "sender": item.sender,
                    "subject": item.subject,
                    "snippet": item.snippet,
                    "permalink": item.permalink,
                    "extracted_facts": dict(item.extracted_facts),
                }
                for item in cancel_items
            ],
            "summary": summary,
        }

    def _render_markdown(
        self,
        header: dict[str, Any],
        timeline: list[dict[str, Any]],
        merchant_contact_proof: dict[str, Any],
        cancellation_proof: dict[str, Any],
        manual_checklist: list[dict[str, Any]],
    ) -> str:
        lines: list[str] = [
            f"# 银行拒付 / 交易争议证据包（Chargeback Evidence Pack）",
            "",
            f"> **重要提示**：{CONFIRMATION_REASON}",
            "",
            "## 1. 争议交易摘要（Dispute Header）",
            f"- **案件编号**：`{header['case_id']}`",
            f"- **商家名称**：{header['merchant']}",
            f"- **支付渠道**：{header['channel_label']} (`{header['channel']}`)",
            f"- **订单/发票号**：`{header['order_id'] or '未提取'}`",
            f"- **争议金额**：{header['amount_display']}",
            f"- **扣款日期**：{header['charge_date'] or '未知'}",
            f"- **争议类型**：{header['dispute_type_label']}",
            f"- **建议拒付理由码（Suggested Reason Code）**：{header['suggested_reason_code']}",
            f"  - Visa: {header['reason_codes']['visa']}",
            f"  - Mastercard: {header['reason_codes']['mastercard']}",
            f"  - Amex: {header['reason_codes']['amex']}",
            f"  - 银联参考: {header['reason_codes']['unionpay']}",
            "",
            "## 2. 取消订阅凭证（Cancellation Proof）",
            f"- **状态结论**：{cancellation_proof['summary']}",
            f"- **取消确认号（Cancellation Ref）**：`{cancellation_proof['cancellation_ref'] or '无'}`",
            f"- **取消日期（Cancellation Date）**：{cancellation_proof['cancellation_date'] or '无'}",
            f"- **后续续费止损状态**：`{cancellation_proof['renewal_canceled_milestone']}`",
        ]

        if cancellation_proof["evidence_items"]:
            lines.append("- **关联取消邮件**：")
            for item in cancellation_proof["evidence_items"]:
                link = item["permalink"] or "无链接"
                lines.append(
                    f"  - [{item['date']}] {item['subject']}（发件人：{item['sender']}）— 原始邮件：{link}"
                )

        lines.extend(
            [
                "",
                "## 3. 商家/平台沟通凭证（Merchant Contact Proof）",
                f"- **沟通结论**：{merchant_contact_proof['summary']}",
                f"- **联系对象**：{merchant_contact_proof['contacted_recipient'] or '未记录'}",
                f"- **外发沟通次数**：{merchant_contact_proof['outbound_attempts_count']}",
                f"- **收到回复次数**：{merchant_contact_proof['inbound_replies_count']}",
            ]
        )

        if merchant_contact_proof["records"]:
            lines.append("- **往来明细**：")
            for rec in merchant_contact_proof["records"]:
                direction_label = "我方发信" if rec["direction"] == "outbound" else "客服回复"
                target_info = (
                    f"收件人：{rec['recipient']}"
                    if rec["direction"] == "outbound" and rec["recipient"]
                    else f"发件人：{rec['sender']}"
                )
                link = rec["permalink"] or "无链接"
                lines.append(
                    f"  - [{rec['date']}] **{direction_label}** | {rec['subject']} ({target_info}) — 原始邮件：{link}"
                )
                if rec["snippet"]:
                    lines.append(f"    - 摘要：{rec['snippet']}")

        lines.extend(
            [
                "",
                "## 4. 按时间排序的完整证据时间线（Chronological Evidence Timeline）",
            ]
        )
        if not timeline:
            lines.append("- 暂无已归档邮件证据。")
        else:
            for idx, item in enumerate(timeline, start=1):
                link = item["permalink"] or "无链接"
                lines.append(
                    f"{idx}. **[{item['date']}] [{item['category_label']}]** {item['subject']}"
                )
                lines.append(f"   - 发件人：{item['sender']}")
                if item["extracted_facts"]:
                    facts_str = "，".join(
                        f"{k}={v}" for k, v in item["extracted_facts"].items() if v is not None
                    )
                    lines.append(f"   - 提取事实：{facts_str}")
                if item["attachments"]:
                    lines.append(f"   - 附件：{', '.join(item['attachments'])}")
                lines.append(f"   - 原始邮件链接：{link}")

        lines.extend(
            [
                "",
                "## 5. 提交发卡行前的敏感材料手动核对清单（绝不自动外发）",
            ]
        )
        for item in manual_checklist:
            req_tag = "必选" if item["required"] else "可选"
            sens_tag = "敏感信息·仅手动提交给银行" if item["is_sensitive"] else "辅助材料"
            lines.append(f"- [ ] **{item['item']}**（{req_tag} / {sens_tag}）：{item['description']}")

        lines.append("")
        return "\n".join(lines)
