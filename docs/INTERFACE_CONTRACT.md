# ClaimOps Shared Interface Contract & File Boundaries

All 10 parallel subagents MUST strictly adhere to these interfaces and ONLY create/edit files within their assigned boundary.

## Existing Reusable Files (DO NOT OVERWRITE unless assigned)
- `.gitignore`, `LICENSE`, `pyproject.toml`, `requirements.txt`
- `knowledge_base/official_rules.json`
- `knowledge_base/reply_playbooks.json`
- `knowledge_base/cases_library.json`
- `demo_data/mock_mailbox.json`

## Strict File Ownership Boundaries
1. **Worker 1 (Models & Persistence)**:
   - `src/claim_ops/__init__.py`
   - `src/claim_ops/config.py`
   - `src/claim_ops/models.py`
   - `src/claim_ops/db.py`
2. **Worker 2 (Mail Providers: Gmail OAuth + Mock)**:
   - `src/claim_ops/mail/__init__.py`
   - `src/claim_ops/mail/base.py`
   - `src/claim_ops/mail/mock_provider.py`
   - `src/claim_ops/mail/gmail_provider.py`
3. **Worker 3 (Google Play & Knowledge Loader)**:
   - `src/claim_ops/knowledge/__init__.py`
   - `src/claim_ops/knowledge/loader.py`
   - `src/claim_ops/channels/google_play.py`
4. **Worker 4 (Stripe Merchant & Portal Routing)**:
   - `src/claim_ops/channels/__init__.py`
   - `src/claim_ops/channels/stripe.py`
5. **Worker 5 (Rule-Only Engine: Extractor, Fact Checker, Templates, Reminders)**:
   - `src/claim_ops/engine/extractor.py`
   - `src/claim_ops/engine/fact_checker.py`
   - `src/claim_ops/engine/templates.py`
   - `src/claim_ops/engine/reminders.py`
6. **Worker 6 (BYOK Credentials, AI Reply Analysis & Fallback)**:
   - `src/claim_ops/security/__init__.py`
   - `src/claim_ops/security/credentials.py`
   - `src/claim_ops/ai/__init__.py`
   - `src/claim_ops/ai/service.py`
7. **Worker 7 (Dispatch Confirmation, One-Time Preauth Follow-up, Idempotency & Core Workflow)**:
   - `src/claim_ops/engine/__init__.py`
   - `src/claim_ops/engine/dispatch.py`
   - `src/claim_ops/engine/workflow.py`
8. **Worker 8 (Chargeback Evidence Pack & User Confirmation)**:
   - `src/claim_ops/engine/chargeback.py`
9. **Worker 9 (Web UI, FastAPI App & CLI Entrypoint)**:
   - `src/claim_ops/web/__init__.py`
   - `src/claim_ops/web/app.py`
   - `src/claim_ops/web/static/index.html`
   - `src/claim_ops/__main__.py`
10. **Worker 10 (Acceptance Tests & README/Install Guide)**:
    - `tests/test_acceptance.py`
    - `README.md`

---

## Core Shared Data Models (`src/claim_ops/models.py`)

```python
# Enums (str, Enum)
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

# Core Pydantic Models
class EmailMessage(BaseModel):
    id: str
    thread_id: str
    sender: str
    to: str
    subject: str
    date: str  # ISO-8601
    body: str
    labels: list[str] = []
    attachments: list[str] = []
    permalink: str = ""
    is_simulated: bool = False

class MilestoneState(BaseModel):
    renewal_canceled: str = "pending"          # pending | confirmed | not_applicable
    renewal_canceled_at: str | None = None
    renewal_evidence_id: str | None = None
    refund_approved: str = "pending"           # pending | full | partial | denied
    refund_approved_amount: float | None = None
    refund_approved_at: str | None = None
    refund_approved_evidence_id: str | None = None
    refund_settled: str = "pending"            # pending | settled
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
    match_reasons: list[str] = []
    conflicts: list[str] = []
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
    extracted_facts: dict = {}
    attachments: list[str] = []
    is_sensitive: bool = False

class FactCheckResult(BaseModel):
    passed: bool
    checked_fields: dict = {}
    mismatches: list[str] = []

class DraftMessage(BaseModel):
    id: str
    case_id: str
    channel_type: str = "email"  # email | web_form
    recipient: str
    subject: str
    body: str
    attachments: list[str] = []
    thread_id: str | None = None
    fact_check: FactCheckResult = FactCheckResult(passed=True)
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
    details: dict = {}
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
    milestones: MilestoneState = MilestoneState()
    primary_thread_id: str | None = None
    support_recipient: str | None = None
    ai_enabled: bool = False
    ai_fallback_notice: str | None = None
    created_at: str = ""
    updated_at: str = ""
```

## Core Service Interfaces
- **`Database` (`src/claim_ops/db.py`)**:
  - `__init__(db_path: str | Path)`
  - CRUD for `cases`, `candidates`, `evidence`, `drafts`, `followups`, `interventions`, `events`, `processed_messages` (idempotency table `is_message_processed(case_id, message_id)` / `mark_message_processed(case_id, message_id)`), and `sent_idempotency` (`has_sent_key(key)` / `record_sent_key(key, message_id)`).
- **`MailProvider` (`src/claim_ops/mail/base.py`)**:
  - `search(query: str, max_results: int = 20) -> list[EmailMessage]`
  - `get_message(message_id: str) -> EmailMessage | None`
  - `get_thread(thread_id: str) -> list[EmailMessage]`
  - `send_email(to: str, subject: str, body: str, thread_id: str | None = None, attachments: list[str] | None = None) -> EmailMessage`
  - `get_permalink(message_id: str) -> str`
- **`KnowledgeBase` (`src/claim_ops/knowledge/loader.py`)**:
  - `resolve_merchant(text: str) -> tuple[str | None, dict | None]`
  - `get_official_rules() -> dict`, `get_playbooks() -> dict`, `get_cases_library() -> list[dict]`
  - `get_playbook(intent: SupportIntent) -> dict`
- **Channel Routers**:
  - `GooglePlayRouter.recommend_portal(charge_date: str | None, merchant_key: str | None, kb: KnowledgeBase, now: datetime | None = None) -> PortalRecommendation`
  - `StripeRouter.identify_merchant(email: EmailMessage, kb: KnowledgeBase) -> tuple[str | None, str]`
  - `StripeRouter.recommend_portal(merchant_key: str | None, merchant_name: str, kb: KnowledgeBase) -> PortalRecommendation`
- **AI Service (`src/claim_ops/ai/service.py`)**:
  - `AIService(cred_store: CredentialStore)`
  - `DATA_TRANSMISSION_NOTICE: str`
  - `analyze_support_reply(case: DisputeCase, reply_msg: EmailMessage, evidence: list[EvidenceItem], simulate_failure: str | None = None) -> AIResult`
  - `draft_next_reply(case: DisputeCase, reply_msg: EmailMessage | None, evidence: list[EvidenceItem], portal: PortalRecommendation, simulate_failure: str | None = None) -> AIResult`
  - Never raises unhandled exceptions on API/timeout/key errors; returns `AIResult(ok=False, error_message=..., fallback_triggered=True)`.
- **Workflow Engine (`src/claim_ops/engine/workflow.py`)**:
  - `DisputeWorkflow(db: Database, mail: MailProvider, kb: KnowledgeBase, ai_service: AIService | None = None)`
  - `create_case_from_description(description: str, ai_enabled: bool = False) -> DisputeCase`
  - `confirm_candidate_order(case_id: str, candidate_id: str) -> DisputeCase`
  - `prepare_initial_draft(case_id: str) -> DraftMessage`
  - `confirm_and_send_draft(case_id: str, draft_id: str, user_confirmed: bool = True) -> dict`
  - `authorize_one_time_followup(case_id: str, due_at: str | None = None) -> FollowupReminder`
  - `execute_preauthorized_followup(case_id: str) -> dict` (strictly sends at most once!)
  - `sync_and_process_reply(case_id: str, message: EmailMessage, simulate_ai_failure: str | None = None) -> dict` (deduplicates `message.id`, auto back-searches mailbox when `request_evidence`, generates fact-checked draft!)
  - `update_milestones(case_id: str, **kwargs) -> DisputeCase`
  - `prepare_chargeback_pack(case_id: str) -> dict` (delegates to `chargeback.py`, requires user confirmation before escalating)
  - `confirm_chargeback_escalation(case_id: str, user_confirmed: bool = True) -> DisputeCase`
