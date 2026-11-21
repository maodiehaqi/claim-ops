"""Optional BYOK cloud AI service with minimal data transmission and graceful fallback."""

from __future__ import annotations

import json
import re
from typing import Any, Callable

import httpx
from pydantic import BaseModel, Field

from claim_ops.models import (
    DisputeCase,
    EmailMessage,
    EvidenceItem,
    PortalRecommendation,
    SupportIntent,
)
from claim_ops.security.credentials import CredentialStore, redact_secrets

DATA_TRANSMISSION_NOTICE = (
    "【云端 AI 数据传输说明】\n"
    "启用云端 AI 辅助后，系统仅会将当前案件的最小化必要片段发送至您自行配置的大模型接口：\n"
    "1. 当前争议描述摘要；\n"
    "2. 当前客服回复正文节选（最多 2000 字符，且已自动脱敏密钥类信息）；\n"
    "3. 已核验的结构化订单事实（商户、订单号、金额、扣款日期、取消凭证号与日期）及已有证据类别标签。\n"
    "系统绝不会上传您的完整邮箱内容、无关历史邮件、邮箱 OAuth 凭据、API Key 或敏感银行卡/身份附件。\n"
    "若 API Key 无效、额度不足或网络超时，系统会自动降级为本地纯规则引擎，不会中断维权流程。"
)

_VALID_INTENTS = {member.value for member in SupportIntent}
_VALID_CHANNELS = {"google_play", "stripe", "unknown"}
_VALID_DISPUTE_TYPES = {
    "charged_after_cancel",
    "duplicate_charge",
    "service_unavailable",
    "unauthorized_or_other",
}

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


class AIResult(BaseModel):
    """Unified result envelope for all AI operations."""

    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    text: str = ""
    error_message: str | None = None
    error_code: str | None = None
    fallback_triggered: bool = False
    model: str | None = None
    minimal_payload_sent: dict[str, Any] | None = None


def _parse_json_object(raw_content: str) -> dict[str, Any]:
    """Parse a JSON object from an LLM response, tolerating markdown code fences."""
    cleaned = _JSON_FENCE_RE.sub("", (raw_content or "").strip())
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response JSON is not an object.")
    return parsed


def _to_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _to_optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _enum_value(val: Any) -> str:
    return val.value if hasattr(val, "value") else str(val)


class AIService:
    """OpenAI-compatible BYOK AI client with strict minimal payloads and fallback."""

    def __init__(
        self,
        cred_store: CredentialStore,
        timeout_seconds: float = 15.0,
        mock_transport: httpx.BaseTransport | None = None,
        custom_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        require_consent: bool = False,
    ) -> None:
        self.cred_store = cred_store
        self.timeout_seconds = timeout_seconds
        self.mock_transport = mock_transport
        self.custom_handler = custom_handler
        self.require_consent = require_consent

    def is_ready(self, check_consent: bool | None = None) -> bool:
        """Return True if an API key is configured (and consent granted when required)."""
        if self.custom_handler is not None:
            return True
        if not self.cred_store.has_api_key():
            return False
        need_consent = self.require_consent if check_consent is None else check_consent
        if need_consent and not self.cred_store.has_ai_consent():
            return False
        return True

    # ------------------------------------------------------------------
    # Failure simulation & unified HTTP/handler invocation
    # ------------------------------------------------------------------

    @staticmethod
    def _simulated_failure_result(
        simulate_failure: str,
        minimal_payload: dict[str, Any],
    ) -> AIResult:
        reason = simulate_failure.strip().lower()
        if reason == "invalid_key":
            return AIResult(
                ok=False,
                error_code="invalid_key",
                error_message="API Key 无效或认证失败 (401)，已自动切换为本地纯规则引擎。",
                fallback_triggered=True,
                minimal_payload_sent=minimal_payload,
            )
        if reason == "quota_exceeded":
            return AIResult(
                ok=False,
                error_code="quota_exceeded",
                error_message="API 额度不足或触发限流 (429)，已自动切换为本地纯规则引擎。",
                fallback_triggered=True,
                minimal_payload_sent=minimal_payload,
            )
        if reason == "timeout":
            return AIResult(
                ok=False,
                error_code="timeout",
                error_message="云端 AI 请求超时，已自动切换为本地纯规则引擎。",
                fallback_triggered=True,
                minimal_payload_sent=minimal_payload,
            )
        return AIResult(
            ok=False,
            error_code=reason or "simulated_failure",
            error_message=redact_secrets(
                f"云端 AI 调用失败 ({simulate_failure})，已自动切换为本地纯规则引擎。"
            ),
            fallback_triggered=True,
            minimal_payload_sent=minimal_payload,
        )

    def _invoke_json_task(
        self,
        task_name: str,
        system_prompt: str,
        minimal_payload: dict[str, Any],
        simulate_failure: str | None = None,
    ) -> AIResult:
        """Execute a JSON-returning LLM task with complete error isolation."""
        if simulate_failure:
            return self._simulated_failure_result(simulate_failure, minimal_payload)

        if self.require_consent and not self.cred_store.has_ai_consent():
            return AIResult(
                ok=False,
                error_code="missing_consent",
                error_message="尚未同意云端 AI 数据传输说明，已使用本地纯规则引擎。",
                fallback_triggered=True,
                minimal_payload_sent=minimal_payload,
            )

        # Injectable handler for deterministic multi-turn tests without internet access.
        if self.custom_handler is not None:
            try:
                raw_data = self.custom_handler(task_name, minimal_payload)
                if not isinstance(raw_data, dict):
                    return AIResult(
                        ok=False,
                        error_code="invalid_json",
                        error_message="AI 响应格式无效，已自动切换为本地纯规则引擎。",
                        fallback_triggered=True,
                        minimal_payload_sent=minimal_payload,
                    )
                return AIResult(
                    ok=True,
                    data=raw_data,
                    fallback_triggered=False,
                    model="custom-handler",
                    minimal_payload_sent=minimal_payload,
                )
            except httpx.TimeoutException:
                return AIResult(
                    ok=False,
                    error_code="timeout",
                    error_message="云端 AI 请求超时，已自动切换为本地纯规则引擎。",
                    fallback_triggered=True,
                    minimal_payload_sent=minimal_payload,
                )
            except Exception as exc:
                return AIResult(
                    ok=False,
                    error_code="handler_error",
                    error_message=redact_secrets(
                        f"云端 AI 调用异常：{exc}，已自动切换为本地纯规则引擎。"
                    ),
                    fallback_triggered=True,
                    minimal_payload_sent=minimal_payload,
                )

        config = self.cred_store.get_llm_config()
        if not config or not config.get("api_key"):
            return AIResult(
                ok=False,
                error_code="missing_api_key",
                error_message="未配置云端 AI API Key，已使用本地纯规则引擎。",
                fallback_triggered=True,
                minimal_payload_sent=minimal_payload,
            )

        api_key = config["api_key"]
        base_url = config["base_url"].rstrip("/")
        model = config["model"]
        endpoint = f"{base_url}/chat/completions"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        request_body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(minimal_payload, ensure_ascii=False),
                },
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }

        try:
            client_kwargs: dict[str, Any] = {"timeout": self.timeout_seconds}
            if self.mock_transport is not None:
                client_kwargs["transport"] = self.mock_transport

            with httpx.Client(**client_kwargs) as client:
                response = client.post(endpoint, headers=headers, json=request_body)

            if response.status_code in (401, 403):
                return AIResult(
                    ok=False,
                    error_code="invalid_key",
                    error_message=redact_secrets(
                        f"API Key 无效或无访问权限 (HTTP {response.status_code})，已自动切换为本地纯规则引擎。"
                    ),
                    fallback_triggered=True,
                    model=model,
                    minimal_payload_sent=minimal_payload,
                )
            if response.status_code == 429:
                return AIResult(
                    ok=False,
                    error_code="quota_exceeded",
                    error_message="API 额度不足或触发限流 (HTTP 429)，已自动切换为本地纯规则引擎。",
                    fallback_triggered=True,
                    model=model,
                    minimal_payload_sent=minimal_payload,
                )
            if response.status_code >= 500:
                return AIResult(
                    ok=False,
                    error_code="http_error",
                    error_message=f"云端 AI 服务暂时不可用 (HTTP {response.status_code})，已自动切换为本地纯规则引擎。",
                    fallback_triggered=True,
                    model=model,
                    minimal_payload_sent=minimal_payload,
                )
            if response.status_code < 200 or response.status_code >= 300:
                body_preview = redact_secrets((response.text or "")[:300])
                return AIResult(
                    ok=False,
                    error_code="http_error",
                    error_message=redact_secrets(
                        f"云端 AI 返回异常状态 (HTTP {response.status_code}): {body_preview}，已自动切换为本地纯规则引擎。"
                    ),
                    fallback_triggered=True,
                    model=model,
                    minimal_payload_sent=minimal_payload,
                )

            payload = response.json()
            choices = payload.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                return AIResult(
                    ok=False,
                    error_code="invalid_json",
                    error_message="云端 AI 响应缺少 choices 字段，已自动切换为本地纯规则引擎。",
                    fallback_triggered=True,
                    model=model,
                    minimal_payload_sent=minimal_payload,
                )
            content = (choices[0].get("message") or {}).get("content", "")
            parsed = _parse_json_object(content)
            return AIResult(
                ok=True,
                data=parsed,
                fallback_triggered=False,
                model=model,
                minimal_payload_sent=minimal_payload,
            )

        except httpx.TimeoutException:
            return AIResult(
                ok=False,
                error_code="timeout",
                error_message="云端 AI 请求超时，已自动切换为本地纯规则引擎。",
                fallback_triggered=True,
                model=model,
                minimal_payload_sent=minimal_payload,
            )
        except httpx.RequestError as exc:
            return AIResult(
                ok=False,
                error_code="network_error",
                error_message=redact_secrets(
                    f"云端 AI 网络请求失败：{exc}，已自动切换为本地纯规则引擎。"
                ),
                fallback_triggered=True,
                model=model,
                minimal_payload_sent=minimal_payload,
            )
        except (json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
            return AIResult(
                ok=False,
                error_code="invalid_json",
                error_message=redact_secrets(
                    f"云端 AI 响应解析失败：{exc}，已自动切换为本地纯规则引擎。"
                ),
                fallback_triggered=True,
                model=model,
                minimal_payload_sent=minimal_payload,
            )
        except Exception as exc:
            return AIResult(
                ok=False,
                error_code="unknown_error",
                error_message=redact_secrets(
                    f"云端 AI 发生未知错误：{exc}，已自动切换为本地纯规则引擎。"
                ),
                fallback_triggered=True,
                model=model,
                minimal_payload_sent=minimal_payload,
            )

    # ------------------------------------------------------------------
    # Public AI domain methods
    # ------------------------------------------------------------------

    def understand_dispute(
        self,
        description: str,
        simulate_failure: str | None = None,
    ) -> AIResult:
        """Extract structured dispute clues from a user's free-form description."""
        minimal_payload = {
            "description": redact_secrets((description or "")[:2000]),
        }
        system_prompt = (
            "You are a subscription dispute intake assistant. "
            "Extract ONLY facts explicitly stated in the user description. Do NOT invent fields. "
            "Return a single JSON object with keys: "
            "merchant (string|null), channel_hint ('google_play'|'stripe'|'unknown'), "
            "dispute_type ('charged_after_cancel'|'duplicate_charge'|'service_unavailable'|'unauthorized_or_other'), "
            "amount (number|null), currency (string|null), charge_date (YYYY-MM-DD string|null), "
            "order_id (string|null), summary (string)."
        )

        result = self._invoke_json_task(
            task_name="understand_dispute",
            system_prompt=system_prompt,
            minimal_payload=minimal_payload,
            simulate_failure=simulate_failure,
        )
        if not result.ok:
            return result

        raw = result.data
        channel_hint = str(raw.get("channel_hint") or "unknown").strip().lower()
        if channel_hint not in _VALID_CHANNELS:
            channel_hint = "unknown"

        dispute_type = str(raw.get("dispute_type") or "charged_after_cancel").strip().lower()
        if dispute_type not in _VALID_DISPUTE_TYPES:
            dispute_type = "charged_after_cancel"

        normalized = {
            "merchant": raw.get("merchant") or None,
            "channel_hint": channel_hint,
            "dispute_type": dispute_type,
            "amount": _to_optional_float(raw.get("amount")),
            "currency": raw.get("currency") or None,
            "charge_date": raw.get("charge_date") or None,
            "order_id": raw.get("order_id") or None,
            "summary": str(raw.get("summary") or "").strip(),
        }
        result.data = normalized
        result.text = normalized["summary"]
        return result

    def analyze_support_reply(
        self,
        case: DisputeCase,
        reply_msg: EmailMessage,
        evidence: list[EvidenceItem],
        simulate_failure: str | None = None,
    ) -> AIResult:
        """Classify a support reply and extract requested evidence or offers.

        Transmits ONLY the minimal case snippet (merchant, order_id, amount,
        currency, charge_date, reply body[:2000], and existing evidence categories).
        """
        minimal_payload = {
            "case": {
                "merchant": case.merchant,
                "channel": _enum_value(case.channel),
                "order_id": case.order_id,
                "amount": case.amount,
                "currency": case.currency,
                "charge_date": case.charge_date,
                "cancellation_ref": case.cancellation_ref,
                "cancellation_date": case.cancellation_date,
                "dispute_type": _enum_value(case.dispute_type),
            },
            "support_reply": {
                "sender": reply_msg.sender,
                "subject": reply_msg.subject,
                "date": reply_msg.date,
                "body": redact_secrets((reply_msg.body or "")[:2000]),
            },
            "existing_evidence_categories": sorted(
                {ev.category for ev in evidence if getattr(ev, "category", None)}
            ),
        }

        system_prompt = (
            "You are a subscription refund support-reply analyzer. "
            "Analyze the merchant/platform support reply using ONLY the provided minimal case context. "
            "Return a single JSON object with exact keys: "
            "intent ('request_evidence'|'refusal'|'redirect'|'promise_refund'|'partial_refund_offer'|'other'), "
            "requested_items (array of strings describing requested evidence/info), "
            "search_queries (array of short mailbox search keywords to locate requested evidence), "
            "offered_amount (number|null if a partial/full refund amount is offered), "
            "redirect_target (string|null if support redirects to another email/portal), "
            "summary (concise Chinese summary of the reply)."
        )

        result = self._invoke_json_task(
            task_name="analyze_support_reply",
            system_prompt=system_prompt,
            minimal_payload=minimal_payload,
            simulate_failure=simulate_failure,
        )
        if not result.ok:
            return result

        raw = result.data
        intent_raw = str(raw.get("intent") or SupportIntent.OTHER.value).strip().lower()
        if intent_raw not in _VALID_INTENTS:
            intent_raw = SupportIntent.OTHER.value

        normalized = {
            "intent": intent_raw,
            "requested_items": _to_str_list(raw.get("requested_items")),
            "search_queries": _to_str_list(raw.get("search_queries")),
            "offered_amount": _to_optional_float(raw.get("offered_amount")),
            "redirect_target": (
                str(raw.get("redirect_target")).strip()
                if raw.get("redirect_target")
                else None
            ),
            "summary": str(raw.get("summary") or "").strip(),
        }
        result.data = normalized
        result.text = normalized["summary"]
        return result

    def draft_next_reply(
        self,
        case: DisputeCase,
        reply_msg: EmailMessage | None,
        evidence: list[EvidenceItem],
        portal: PortalRecommendation,
        simulate_failure: str | None = None,
    ) -> AIResult:
        """Draft a grounded next-round reply strictly using verified case facts."""
        verified_facts = {
            "merchant": case.merchant,
            "channel": _enum_value(case.channel),
            "order_id": case.order_id,
            "amount": case.amount,
            "currency": case.currency,
            "charge_date": case.charge_date,
            "cancellation_ref": case.cancellation_ref,
            "cancellation_date": case.cancellation_date,
            "dispute_type": _enum_value(case.dispute_type),
        }

        evidence_summary = [
            {
                "category": ev.category,
                "date": ev.date,
                "subject": ev.subject,
            }
            for ev in evidence
            if not getattr(ev, "is_sensitive", False)
        ]

        minimal_payload: dict[str, Any] = {
            "verified_facts": verified_facts,
            "portal": {
                "handler": portal.handler,
                "action_type": portal.action_type,
                "support_email": portal.support_email,
                "portal_url": portal.portal_url,
            },
            "evidence_summary": evidence_summary[:10],
            "latest_support_reply": (
                {
                    "sender": reply_msg.sender,
                    "subject": reply_msg.subject,
                    "date": reply_msg.date,
                    "body": redact_secrets((reply_msg.body or "")[:2000]),
                }
                if reply_msg is not None
                else None
            ),
        }

        system_prompt = (
            "You are a polite, firm subscription refund assistant drafting a customer support message. "
            "STRICT GROUNDING RULE: You MUST ONLY cite verified facts present in `verified_facts` "
            "(order_id, amount, currency, charge_date, cancellation_ref, cancellation_date). "
            "NEVER fabricate or alter any order_id, amount, date, or cancellation reference. "
            "If a field is null, omit it instead of guessing. "
            "Return a single JSON object with exact keys: "
            "subject (string), body (string), summary (short Chinese summary of the draft)."
        )

        result = self._invoke_json_task(
            task_name="draft_next_reply",
            system_prompt=system_prompt,
            minimal_payload=minimal_payload,
            simulate_failure=simulate_failure,
        )
        if not result.ok:
            return result

        raw = result.data
        body = str(raw.get("body") or "").strip()
        if not body:
            return AIResult(
                ok=False,
                error_code="invalid_json",
                error_message="云端 AI 未返回有效的回复正文，已自动切换为本地纯规则引擎。",
                fallback_triggered=True,
                model=result.model,
                minimal_payload_sent=minimal_payload,
            )

        default_subject = (
            f"Re: {reply_msg.subject}"
            if reply_msg is not None and reply_msg.subject
            else f"Refund Request - {case.merchant or 'Subscription'} ({case.order_id or case.id})"
        )
        subject = str(raw.get("subject") or default_subject).strip()
        summary = str(raw.get("summary") or "").strip()

        normalized = {
            "subject": subject,
            "body": body,
            "summary": summary,
        }
        result.data = normalized
        result.text = body
        return result
