"""Core shared enums and Pydantic v2 data models for ClaimOps."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Channel(str, Enum):
    GOOGLE_PLAY = "google_play"
    STRIPE = "stripe"
    UNKNOWN = "unknown"


class DisputeType(str, Enum):
    CHARGED_AFTER_CANCEL = "charged_after_cancel"
    DUPLICATE_CHARGE = "duplicate_charge"
    SERVICE_UNAVAILABLE = "service_unavailable"
    UNAUTHORIZED_OR_OTHER = "unauthorized_or_other"


class CaseStatus(str, Enum):
    INTAKE = "intake"
    NEEDS_DISAMBIGUATION = "needs_disambiguation"
    EVIDENCE_READY = "evidence_ready"
    AWAITING_FIRST_SEND_CONFIRM = "awaiting_first_send_confirm"
    CONTACTED = "contacted"
    AWAITING_REPLY = "awaiting_reply"
    REPLY_RECEIVED = "reply_received"
    AWAITING_USER_DECISION = "awaiting_user_decision"
    RESOLVED = "resolved"
    ESCALATED_CHARGEBACK = "escalated_chargeback"


class SupportIntent(str, Enum):
    REQUEST_EVIDENCE = "request_evidence"
    REFUSAL = "refusal"
    REDIRECT = "redirect"
    PROMISE_REFUND = "promise_refund"
    PARTIAL_REFUND_OFFER = "partial_refund_offer"
    OTHER = "other"


class InterventionReason(str, Enum):
    ORDER_DISAMBIGUATION = "order_disambiguation"
    FIRST_OUTBOUND_CONTACT = "first_outbound_contact"
    RECIPIENT_CHANGE = "recipient_change"
    SENSITIVE_MATERIAL = "sensitive_material"
    PARTIAL_REFUND_DECISION = "partial_refund_decision"
    CHARGEBACK_ESCALATION = "chargeback_escalation"
    PREAUTH_FOLLOWUP = "preauth_followup"


class EmailMessage(BaseModel):
    id: str
    thread_id: str
    sender: str
    to: str
    subject: str
    date: str  # ISO-8601
    body: str
    labels: list[str] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list)
    permalink: str = ""
    is_simulated: bool = False


class MilestoneState(BaseModel):
    renewal_canceled: str = "pending"  # pending | confirmed | not_applicable
    renewal_canceled_at: str | None = None
    renewal_evidence_id: str | None = None
    refund_approved: str = "pending"  # pending | full | partial | denied
    refund_approved_amount: float | None = None
    refund_approved_at: str | None = None
    refund_approved_evidence_id: str | None = None
    refund_settled: str = "pending"  # pending | settled
    refund_settled_at: str | None = None
    refund_settled_evidence_id: str | None = None


class OrderCandidate(BaseModel):
    id: str
    case_id: str
    channel: Channel
    merchant: str
    merchant_key: str | None = None
    order_id: str
    amount: float
    currency: str = "USD"
    charge_date: str
    source_email_id: str
    source_permalink: str = ""
    match_reasons: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    selected: bool = False


class EvidenceItem(BaseModel):
    id: str
    case_id: str
    email_id: str
    thread_id: str
    permalink: str
    subject: str
    sender: str
    date: str
    category: str  # receipt | charge | cancellation | support_inbound | support_outbound | bank_notice
    snippet: str
    extracted_facts: dict[str, Any] = Field(default_factory=dict)
    attachments: list[str] = Field(default_factory=list)
    is_sensitive: bool = False


class FactCheckResult(BaseModel):
    passed: bool
    checked_fields: dict[str, Any] = Field(default_factory=dict)
    mismatches: list[str] = Field(default_factory=list)


class DraftMessage(BaseModel):
    id: str
    case_id: str
    channel_type: str = "email"  # email | web_form
    recipient: str
    subject: str
    body: str
    attachments: list[str] = Field(default_factory=list)
    thread_id: str | None = None
    fact_check: FactCheckResult = Field(
        default_factory=lambda: FactCheckResult(passed=True)
    )
    status: str = "pending_confirmation"  # draft | pending_confirmation | sent | superseded
    requires_confirmation: bool = True
    confirmation_reason: str = ""
    idempotency_key: str
    sent_message_id: str | None = None
    generated_by: str = "rules"  # rules | ai | rules_fallback
    created_at: str = ""
    sent_at: str | None = None


class FollowupReminder(BaseModel):
    id: str
    case_id: str
    title: str
    due_at: str
    status: str = "scheduled"  # scheduled | executed | canceled
    preauth_enabled: bool = False
    preauth_used: bool = False
    idempotency_key: str
    thread_id: str | None = None
    recipient: str | None = None
    executed_at: str | None = None


class InterventionRecord(BaseModel):
    id: str
    case_id: str
    reason: InterventionReason
    reason_label: str
    detail: str
    required_action: str
    resolved: bool = False
    user_choice: str | None = None
    created_at: str = ""
    resolved_at: str | None = None


class PortalRecommendation(BaseModel):
    channel: Channel
    merchant: str
    merchant_key: str | None = None
    handler: str
    action_type: str  # email | web_form | email_or_form
    support_email: str | None = None
    portal_url: str
    subscription_manage_url: str | None = None
    policy_url: str
    verified_at: str
    notes: str = ""


class CaseEvent(BaseModel):
    id: str
    case_id: str
    event_type: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


class DisputeCase(BaseModel):
    id: str
    title: str
    user_description: str
    channel: Channel = Channel.UNKNOWN
    merchant: str = ""
    merchant_key: str | None = None
    order_id: str | None = None
    amount: float | None = None
    currency: str = "USD"
    charge_date: str | None = None
    cancellation_ref: str | None = None
    cancellation_date: str | None = None
    dispute_type: DisputeType = DisputeType.CHARGED_AFTER_CANCEL
    status: CaseStatus = CaseStatus.INTAKE
    milestones: MilestoneState = Field(default_factory=MilestoneState)
    primary_thread_id: str | None = None
    support_recipient: str | None = None
    ai_enabled: bool = False
    ai_fallback_notice: str | None = None
    created_at: str = ""
    updated_at: str = ""


class AIResult(BaseModel):
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    fallback_triggered: bool = False
