"""Comprehensive acceptance test suite for ClaimOps.

Covers all 6 core acceptance criteria, Chargeback escalation confirmation,
separate milestone tracking, and FastAPI web API smoke tests.
All tests run completely offline and deterministically.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from claim_ops.ai.service import AIService
from claim_ops.channels.google_play import GooglePlayRouter
from claim_ops.channels.stripe import StripeRouter
from claim_ops.db import Database
from claim_ops.engine.fact_checker import FactChecker
from claim_ops.engine.workflow import DisputeWorkflow
from claim_ops.knowledge.loader import KnowledgeBase
from claim_ops.mail.base import MailProvider
from claim_ops.mail.gmail_provider import GmailProvider
from claim_ops.mail.mock_provider import MockGmailProvider
from claim_ops.models import (
    CaseStatus,
    Channel,
    DraftMessage,
    EmailMessage,
    SupportIntent,
)
from claim_ops.security.credentials import CredentialStore


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _make_offline_ai_transport() -> httpx.MockTransport:
    """Deterministic OpenAI-compatible HTTP transport for offline AI tests."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages", [])
        system_msg = (messages[0].get("content", "") if len(messages) > 0 else "").lower()
        user_content = messages[1].get("content", "{}") if len(messages) > 1 else "{}"
        try:
            payload = json.loads(user_content)
        except json.JSONDecodeError:
            payload = {}

        if "support-reply analyzer" in system_msg or "support_reply" in payload:
            reply_body = str((payload.get("support_reply") or {}).get("body", "")).lower()
            if any(
                kw in reply_body
                for kw in ("cancellation", "invoice", "gpa", "provide", "confirm")
            ):
                ai_json = {
                    "intent": SupportIntent.REQUEST_EVIDENCE.value,
                    "requested_items": [
                        "cancellation_confirmation",
                        "order_id",
                        "charge_date",
                    ],
                    "search_queries": ["cancel", "canceled", "cancellation"],
                    "offered_amount": None,
                    "redirect_target": None,
                    "summary": "客服要求提供取消确认编号、扣款日期及订单/发票号以核验退款资格。",
                }
            elif "approved a full refund" in reply_body:
                ai_json = {
                    "intent": SupportIntent.PROMISE_REFUND.value,
                    "requested_items": [],
                    "search_queries": [],
                    "offered_amount": (payload.get("case") or {}).get("amount"),
                    "redirect_target": None,
                    "summary": "客服已批准全额退款，预计 5-10 个工作日原路退回。",
                }
            else:
                ai_json = {
                    "intent": SupportIntent.OTHER.value,
                    "requested_items": [],
                    "search_queries": [],
                    "offered_amount": None,
                    "redirect_target": None,
                    "summary": "收到客服一般性回复。",
                }
        elif "verified_facts" in payload or "drafting a customer support message" in system_msg:
            facts = payload.get("verified_facts") or {}
            merchant = facts.get("merchant") or "Support Team"
            order_id = facts.get("order_id") or ""
            amount = facts.get("amount")
            currency = facts.get("currency") or "USD"
            charge_date = facts.get("charge_date") or ""
            cancel_ref = facts.get("cancellation_ref") or ""
            cancel_date = facts.get("cancellation_date") or ""

            amount_str = f"${amount:.2f} {currency}" if isinstance(amount, (int, float)) else ""
            lines = [
                f"Hello {merchant} Support,",
                "",
                "Thank you for your reply. As requested, here are the verified details for my refund request:",
            ]
            if order_id:
                lines.append(f"- Order / Invoice ID: {order_id}")
            if amount_str:
                lines.append(f"- Amount Charged: {amount_str}")
            if charge_date:
                lines.append(f"- Charge Date: {charge_date}")
            if cancel_ref:
                lines.append(f"- Cancellation Reference: {cancel_ref}")
            if cancel_date:
                lines.append(f"- Cancellation Date: {cancel_date}")
            lines.extend(
                [
                    "",
                    "Please verify these records and process a full refund to my original payment method.",
                    "Thank you.",
                ]
            )
            latest_subject = (payload.get("latest_support_reply") or {}).get("subject") or ""
            subject = (
                latest_subject
                if latest_subject.lower().startswith("re:")
                else f"Re: {latest_subject or f'Refund Request ({order_id})'}"
            )
            ai_json = {
                "subject": subject,
                "body": "\n".join(lines),
                "summary": "已附带核验后的订单号、金额、扣款日期及取消确认号生成下一轮回复。",
            }
        else:
            ai_json = {
                "merchant": None,
                "channel_hint": "unknown",
                "dispute_type": "charged_after_cancel",
                "amount": None,
                "currency": "USD",
                "charge_date": None,
                "order_id": None,
                "summary": "Parsed dispute description.",
            }

        return httpx.Response(
            status_code=200,
            json={
                "id": "chatcmpl-test-001",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(ai_json, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    return httpx.MockTransport(handler)


@pytest.fixture
def env(tmp_path: Path):
    """Isolated database, mock mailbox, and knowledge base for each test."""
    db = Database(tmp_path / "test_claim_ops.db")
    mail = MockGmailProvider()
    kb = KnowledgeBase()
    yield db, mail, kb
    db.close()


def _extract_draft_from_result(result: dict[str, Any], db: Database, case_id: str) -> DraftMessage | None:
    """Locate the newly generated draft either in the workflow result or database."""
    for key in ("draft", "next_draft", "reply_draft"):
        val = result.get(key)
        if isinstance(val, DraftMessage):
            return val
        if isinstance(val, dict) and "id" in val and "body" in val:
            return DraftMessage.model_validate(val)
    drafts = db.list_drafts(case_id)
    return drafts[-1] if drafts else None


# ---------------------------------------------------------------------------
# Test 1: Real Gmail Provider structure & permalink + MockGmailProvider parity
# ---------------------------------------------------------------------------


def test_1_gmail_provider_structure_and_permalink(tmp_path: Path) -> None:
    gmail = GmailProvider(token_path=tmp_path / "nonexistent_token.json")
    assert isinstance(gmail, MailProvider)

    # Permalink format must follow Gmail web URL structure
    msg_id = "18f2a9c4b001"
    assert gmail.get_permalink(msg_id) == f"https://mail.google.com/mail/u/0/#all/{msg_id}"

    # Verify parsing of a realistic Gmail API v1 multipart message payload
    raw_gmail_msg = {
        "id": msg_id,
        "threadId": "18f2a9c40000",
        "labelIds": ["INBOX", "IMPORTANT"],
        "internalDate": "1760519520000",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": "Anthropic <invoice+statements@anthropic.com>"},
                {"name": "To", "value": "user@gmail.com"},
                {"name": "Subject", "value": "Your receipt from Anthropic, PBC"},
                {"name": "Date", "value": "Thu, 15 Oct 2026 09:12:00 +0000"},
            ],
            "parts": [
                {
                    "mimeType": "text/plain",
                    "body": {
                        "data": _b64url(
                            "Invoice Number: INV-CLAUDE-2026-1001\nAmount paid: $20.00 USD"
                        )
                    },
                },
                {
                    "mimeType": "application/pdf",
                    "filename": "INV-CLAUDE-2026-1001.pdf",
                    "body": {"attachmentId": "ANGjdJ8test"},
                },
            ],
        },
    }
    parsed = gmail._parse_gmail_message(raw_gmail_msg)
    assert isinstance(parsed, EmailMessage)
    assert parsed.id == msg_id
    assert parsed.thread_id == "18f2a9c40000"
    assert parsed.sender == "Anthropic <invoice+statements@anthropic.com>"
    assert parsed.to == "user@gmail.com"
    assert parsed.subject == "Your receipt from Anthropic, PBC"
    assert "INV-CLAUDE-2026-1001" in parsed.body
    assert parsed.attachments == ["INV-CLAUDE-2026-1001.pdf"]
    assert parsed.labels == ["INBOX", "IMPORTANT"]
    assert parsed.permalink == f"https://mail.google.com/mail/u/0/#all/{msg_id}"
    assert parsed.is_simulated is False

    # Verify HTML fallback when text/plain is absent
    raw_html_only = {
        "id": "18f2a9c4b002",
        "threadId": "18f2a9c40002",
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "text/html",
            "headers": [
                {"name": "From", "value": "Google Play <googleplay-noreply@google.com>"},
                {"name": "To", "value": "user@gmail.com"},
                {"name": "Subject", "value": "Google Play Receipt"},
                {"name": "Date", "value": "Sun, 18 Oct 2026 08:05:00 +0000"},
            ],
            "body": {
                "data": _b64url("<p>Order number: GPA.3341-8829-1042-55109</p><p>$10.00 USD</p>")
            },
        },
    }
    parsed_html = gmail._parse_gmail_message(raw_html_only)
    assert "GPA.3341-8829-1042-55109" in parsed_html.body
    assert "<p>" not in parsed_html.body
    assert parsed_html.permalink == "https://mail.google.com/mail/u/0/#all/18f2a9c4b002"

    # Verify MockGmailProvider parity with MailProvider & GmailProvider interface
    mock = MockGmailProvider()
    assert isinstance(mock, MailProvider)
    for method_name in ("search", "get_message", "get_thread", "send_email", "get_permalink"):
        assert callable(getattr(gmail, method_name))
        assert callable(getattr(mock, method_name))

    claude_msgs = mock.search("Claude")
    assert len(claude_msgs) >= 1
    assert all(m.is_simulated is True for m in claude_msgs)
    assert all(m.permalink == mock.get_permalink(m.id) for m in claude_msgs)

    fetched = mock.get_message("msg-claude-receipt-01")
    assert fetched is not None
    assert fetched.id == "msg-claude-receipt-01"

    thread = mock.get_thread("thr-claude-001")
    assert len(thread) >= 1

    sent = mock.send_email(
        to="support@anthropic.com",
        subject="Test Refund",
        body="Please refund.",
        thread_id="thr-claude-001",
    )
    assert sent.is_simulated is True
    assert sent.permalink == mock.get_permalink(sent.id)
    assert len(mock.sent_messages) == 1


# ---------------------------------------------------------------------------
# Test 2: Rule-Only / No API Key (Google Play + Stripe)
# ---------------------------------------------------------------------------


def test_2_rule_only_no_api_key_both_channels(env) -> None:
    db, mail, kb = env
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=None)

    # --- Channel A: Google Play (Notion Plus) ---
    gp_case = workflow.create_case_from_description(
        "我之前取消了 Google Play 上的 Notion Plus 订阅，但 10 月 18 日还是被扣了 $10，请帮我维权退款。",
        ai_enabled=False,
    )
    assert gp_case.channel == Channel.GOOGLE_PLAY
    assert "notion" in gp_case.merchant.lower()
    assert gp_case.order_id == "GPA.3341-8829-1042-55109"
    assert gp_case.amount == pytest.approx(10.0)
    assert gp_case.charge_date is not None and "2026-10-18" in gp_case.charge_date

    gp_evidence = db.get_evidence(gp_case.id)
    assert len(gp_evidence) >= 1
    assert all(ev.permalink and ev.permalink == mail.get_permalink(ev.email_id) for ev in gp_evidence)

    gp_portal = GooglePlayRouter.recommend_portal(
        charge_date=gp_case.charge_date,
        merchant_key=gp_case.merchant_key or "notion",
        kb=kb,
    )
    assert gp_portal.portal_url.startswith("https://")
    assert gp_portal.policy_url.startswith("https://")
    assert gp_portal.verified_at

    gp_draft = workflow.prepare_initial_draft(gp_case.id)
    assert gp_draft.fact_check.passed is True
    assert gp_draft.generated_by == "rules"
    assert "GPA.3341-8829-1042-55109" in gp_draft.body
    assert "10" in gp_draft.body

    workflow.confirm_and_send_draft(gp_case.id, gp_draft.id, user_confirmed=True)
    gp_followups = db.list_followups(gp_case.id)
    assert len(gp_followups) >= 1
    assert any(f.status == "scheduled" and f.due_at for f in gp_followups)

    # --- Channel B: Stripe (Claude Pro) ---
    stripe_case = workflow.create_case_from_description(
        "我在 10 月 10 日已经取消了 Claude Pro，但 10 月 15 日依然通过 Stripe 被扣款 $20，要求全额退款。",
        ai_enabled=False,
    )
    assert stripe_case.channel == Channel.STRIPE
    assert "claude" in stripe_case.merchant.lower() or "anthropic" in stripe_case.merchant.lower()
    assert stripe_case.order_id == "INV-CLAUDE-2026-1001"
    assert stripe_case.amount == pytest.approx(20.0)
    assert stripe_case.charge_date is not None and "2026-10-15" in stripe_case.charge_date

    stripe_evidence = db.get_evidence(stripe_case.id)
    assert len(stripe_evidence) >= 1
    assert all(
        ev.permalink and ev.permalink == mail.get_permalink(ev.email_id)
        for ev in stripe_evidence
    )

    stripe_portal = StripeRouter.recommend_portal(
        merchant_key=stripe_case.merchant_key or "anthropic_claude",
        merchant_name=stripe_case.merchant,
        kb=kb,
    )
    assert stripe_portal.portal_url.startswith("https://")
    assert stripe_portal.policy_url.startswith("https://")
    assert stripe_portal.verified_at
    assert stripe_portal.support_email == "support@anthropic.com"

    stripe_draft = workflow.prepare_initial_draft(stripe_case.id)
    assert stripe_draft.fact_check.passed is True
    assert stripe_draft.generated_by == "rules"
    assert "INV-CLAUDE-2026-1001" in stripe_draft.body
    assert "20" in stripe_draft.body

    workflow.confirm_and_send_draft(stripe_case.id, stripe_draft.id, user_confirmed=True)
    stripe_followups = db.list_followups(stripe_case.id)
    assert len(stripe_followups) >= 1
    assert any(f.status == "scheduled" and f.due_at for f in stripe_followups)


# ---------------------------------------------------------------------------
# Test 3: AI-Enabled Multi-Turn + Auto Evidence Back-Search (Both Channels)
# ---------------------------------------------------------------------------


def test_3_ai_enabled_multi_turn_and_auto_evidence_back_search(tmp_path: Path, env) -> None:
    db, mail, kb = env
    cred_store = CredentialStore(
        fallback_path=tmp_path / "creds.json",
        use_keyring=False,
    )
    cred_store.set_llm_config(
        api_key="sk-test-offline-key-1234567890",
        base_url="https://api.example.invalid/v1",
        model="gpt-4o-mini",
    )
    cred_store.set_ai_consent(True)

    ai_service = AIService(
        cred_store=cred_store,
        mock_transport=_make_offline_ai_transport(),
    )
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=ai_service)

    scenarios = [
        (
            "Stripe Claude Pro",
            "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
            "claude_request_evidence",
            "msg-claude-cancel-01",
            "CANCEL-CLAUDE-2026-1010",
            "INV-CLAUDE-2026-1001",
            20.0,
        ),
        (
            "Google Play Notion Plus",
            "Google Play 上的 Notion Plus 取消后仍被扣了 $10",
            "notion_gp_request_evidence",
            "msg-gp-notion-cancel-01",
            "GP-CANCEL-77412",
            "GPA.3341-8829-1042-55109",
            10.0,
        ),
    ]

    for (
        label,
        description,
        reply_key,
        cancel_email_id,
        expected_cancel_ref,
        expected_order_id,
        expected_amount,
    ) in scenarios:
        # Temporarily withhold the cancellation email during initial intake so we
        # strictly prove that receiving `request_evidence` triggers automatic
        # mailbox back-search without any manual user intervention.
        saved_cancel_msg = mail._messages.pop(cancel_email_id)
        try:
            case = workflow.create_case_from_description(description, ai_enabled=True)
            initial_evidence_ids = {ev.email_id for ev in db.get_evidence(case.id)}
            assert cancel_email_id not in initial_evidence_ids, label

            draft1 = workflow.prepare_initial_draft(case.id)
            workflow.confirm_and_send_draft(case.id, draft1.id, user_confirmed=True)
        finally:
            # Restore cancellation email into the mailbox before support asks for it
            mail._messages[cancel_email_id] = saved_cancel_msg

        # Inject simulated support reply asking for cancellation confirmation & order details
        support_reply = mail.inject_simulated_reply(reply_key, thread_id=case.primary_thread_id)
        result = workflow.sync_and_process_reply(case.id, support_reply)

        # Verify request_evidence intent recognized
        intent_val = result.get("intent")
        if hasattr(intent_val, "value"):
            intent_val = intent_val.value
        assert intent_val == SupportIntent.REQUEST_EVIDENCE.value, f"{label}: {result}"

        # Verify automatic back-search attached the cancellation email & extracted cancel ref
        evidence_after = db.get_evidence(case.id)
        evidence_email_ids = {ev.email_id for ev in evidence_after}
        assert cancel_email_id in evidence_email_ids, (
            f"{label}: expected auto back-search to attach {cancel_email_id}, got {evidence_email_ids}"
        )

        refreshed_case = db.get_case(case.id)
        assert refreshed_case is not None
        assert refreshed_case.cancellation_ref == expected_cancel_ref

        # Verify next-round draft includes verified facts and passes FactChecker
        next_draft = _extract_draft_from_result(result, db, case.id)
        assert next_draft is not None, f"{label}: expected next-round draft"
        assert next_draft.id != draft1.id
        assert next_draft.fact_check.passed is True
        assert expected_order_id in next_draft.body
        assert expected_cancel_ref in next_draft.body
        assert f"{int(expected_amount)}" in next_draft.body

        # Independently re-verify with FactChecker
        fc_result = FactChecker.verify_draft(refreshed_case, next_draft.body, evidence_after)
        assert fc_result.passed is True, f"{label}: mismatches={fc_result.mismatches}"


# ---------------------------------------------------------------------------
# Test 4: Ambiguous Orders (Cursor 2 nearby $20 charges)
# ---------------------------------------------------------------------------


def test_4_ambiguous_orders_disambiguation(env) -> None:
    db, mail, kb = env
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=None)

    case = workflow.create_case_from_description(
        "Cursor Pro 最近被扣了 $20，帮我查一下账单并申请退款。",
        ai_enabled=False,
    )
    assert case.status == CaseStatus.NEEDS_DISAMBIGUATION

    candidates = db.get_candidates(case.id)
    assert len(candidates) == 2
    order_ids = {c.order_id for c in candidates}
    assert order_ids == {"INV-CURSOR-8801", "INV-CURSOR-8802"}
    for cand in candidates:
        assert cand.amount == pytest.approx(20.0)
        assert len(cand.match_reasons) >= 1 or len(cand.conflicts) >= 1

    # Outbound draft preparation MUST be blocked until user confirms a candidate
    with pytest.raises((ValueError, RuntimeError)):
        workflow.prepare_initial_draft(case.id)

    # Confirm the Oct 16 charge (INV-CURSOR-8802)
    chosen = next(c for c in candidates if c.order_id == "INV-CURSOR-8802")
    confirmed_case = workflow.confirm_candidate_order(case.id, chosen.id)
    assert confirmed_case.status != CaseStatus.NEEDS_DISAMBIGUATION
    assert confirmed_case.order_id == "INV-CURSOR-8802"
    assert confirmed_case.amount == pytest.approx(20.0)

    # Now workflow proceeds and generates a valid draft
    draft = workflow.prepare_initial_draft(case.id)
    assert draft.fact_check.passed is True
    assert "INV-CURSOR-8802" in draft.body


# ---------------------------------------------------------------------------
# Test 5: Confirmation & Idempotent Retry
# ---------------------------------------------------------------------------


def test_5_confirmation_and_idempotent_retry(env) -> None:
    db, mail, kb = env
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=None)

    case = workflow.create_case_from_description(
        "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
        ai_enabled=False,
    )

    # 1) First outbound draft requires confirmation & exposes recipient/subject/body/attachments
    draft = workflow.prepare_initial_draft(case.id)
    assert draft.requires_confirmation is True
    assert draft.recipient == "support@anthropic.com"
    assert draft.subject
    assert draft.body
    assert isinstance(draft.attachments, list)

    # Without confirmation -> nothing sent
    unconfirmed_res = workflow.confirm_and_send_draft(case.id, draft.id, user_confirmed=False)
    assert len(mail.sent_messages) == 0
    assert unconfirmed_res.get("sent") is False or unconfirmed_res.get("status") != "sent"

    # With confirmation -> sends exactly once
    workflow.confirm_and_send_draft(case.id, draft.id, user_confirmed=True)
    assert len(mail.sent_messages) == 1

    # Retrying confirm_and_send_draft on the same draft must be idempotent
    workflow.confirm_and_send_draft(case.id, draft.id, user_confirmed=True)
    assert len(mail.sent_messages) == 1

    # 2) One-time pre-authorized follow-up sends EXACTLY ONCE even when retried
    reminder = workflow.authorize_one_time_followup(case.id)
    assert reminder.preauth_enabled is True

    res1 = workflow.execute_preauthorized_followup(case.id)
    assert len(mail.sent_messages) == 2
    assert res1.get("sent") is True or res1.get("executed") is True or res1.get("status") == "sent"

    # Re-executing multiple times must NOT send again
    workflow.execute_preauthorized_followup(case.id)
    workflow.execute_preauthorized_followup(case.id)
    assert len(mail.sent_messages) == 2

    # 3) Re-syncing the exact same support reply message ID twice is deduplicated
    reply_msg = mail.inject_simulated_reply(
        "claude_request_evidence",
        thread_id=case.primary_thread_id,
    )
    first_sync = workflow.sync_and_process_reply(case.id, reply_msg)
    drafts_after_first = len(db.list_drafts(case.id))
    sent_after_first = len(mail.sent_messages)

    second_sync = workflow.sync_and_process_reply(case.id, reply_msg)
    drafts_after_second = len(db.list_drafts(case.id))
    sent_after_second = len(mail.sent_messages)

    assert drafts_after_second == drafts_after_first
    assert sent_after_second == sent_after_first
    assert (
        second_sync.get("deduplicated") is True
        or second_sync.get("skipped") is True
        or second_sync.get("duplicate") is True
        or second_sync.get("status") == "duplicate"
    ), f"Expected deduplication flag in {second_sync} (first={first_sync})"


# ---------------------------------------------------------------------------
# Test 6: Model Failure Degradation (invalid_key & timeout)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure_mode", ["invalid_key", "timeout"])
def test_6_model_failure_degradation(tmp_path: Path, failure_mode: str) -> None:
    db = Database(tmp_path / f"fail_{failure_mode}.db")
    try:
        mail = MockGmailProvider()
        kb = KnowledgeBase()
        cred_store = CredentialStore(
            fallback_path=tmp_path / f"creds_{failure_mode}.json",
            use_keyring=False,
        )
        cred_store.set_llm_config(
            api_key="sk-invalid-test-key-00000000",
            base_url="https://api.example.invalid/v1",
            model="gpt-4o-mini",
        )
        cred_store.set_ai_consent(True)

        ai_service = AIService(cred_store=cred_store)
        workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=ai_service)

        case = workflow.create_case_from_description(
            "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
            ai_enabled=True,
        )
        draft1 = workflow.prepare_initial_draft(case.id)
        workflow.confirm_and_send_draft(case.id, draft1.id, user_confirmed=True)

        reply_msg = mail.inject_simulated_reply(
            "claude_request_evidence",
            thread_id=case.primary_thread_id,
        )
        # Must NOT raise even when AI fails with invalid_key or timeout
        result = workflow.sync_and_process_reply(
            case.id,
            reply_msg,
            simulate_ai_failure=failure_mode,
        )

        refreshed = db.get_case(case.id)
        assert refreshed is not None
        assert refreshed.ai_fallback_notice, f"Expected ai_fallback_notice for {failure_mode}"
        assert len(db.get_evidence(case.id)) >= 2

        # Rule-based fallback draft must still be generated and pass FactCheck
        fallback_draft = _extract_draft_from_result(result, db, case.id)
        assert fallback_draft is not None
        assert fallback_draft.fact_check.passed is True
        assert fallback_draft.generated_by in ("rules", "rules_fallback")

        # Official portal routing remains completely unaffected
        portal = StripeRouter.recommend_portal(
            merchant_key=refreshed.merchant_key or "anthropic_claude",
            merchant_name=refreshed.merchant,
            kb=kb,
        )
        assert portal.portal_url.startswith("https://")
        assert portal.verified_at
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Test 7: Chargeback Evidence Pack, User Confirmation & Separate Milestones
# ---------------------------------------------------------------------------


def test_7_chargeback_pack_user_confirmation_and_separate_milestones(env) -> None:
    db, mail, kb = env
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=None)

    # --- Part A: Separate tracking of renewal_canceled / refund_approved / refund_settled ---
    case1 = workflow.create_case_from_description(
        "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
        ai_enabled=False,
    )
    assert case1.milestones.refund_approved == "pending"
    assert case1.milestones.refund_settled == "pending"

    case1 = workflow.update_milestones(
        case1.id,
        renewal_canceled="confirmed",
        renewal_canceled_at="2026-10-10T14:30:00Z",
    )
    assert case1.milestones.renewal_canceled == "confirmed"
    assert case1.milestones.refund_approved == "pending"
    assert case1.milestones.refund_settled == "pending"

    case1 = workflow.update_milestones(
        case1.id,
        refund_approved="full",
        refund_approved_amount=20.0,
        refund_approved_at="2026-10-17T11:05:00Z",
    )
    assert case1.milestones.renewal_canceled == "confirmed"
    assert case1.milestones.refund_approved == "full"
    assert case1.milestones.refund_approved_amount == pytest.approx(20.0)
    assert case1.milestones.refund_settled == "pending"

    case1 = workflow.update_milestones(
        case1.id,
        refund_settled="settled",
        refund_settled_at="2026-10-22T09:00:00Z",
    )
    assert case1.milestones.refund_settled == "settled"

    # --- Part B: Chargeback pack requires explicit user confirmation ---
    case2 = workflow.create_case_from_description(
        "Google Play 上的 Notion Plus 取消后仍被扣了 $10",
        ai_enabled=False,
    )
    draft = workflow.prepare_initial_draft(case2.id)
    workflow.confirm_and_send_draft(case2.id, draft.id, user_confirmed=True)

    pack = workflow.prepare_chargeback_pack(case2.id)
    assert pack.get("requires_user_confirmation") is True
    assert pack.get("header") or pack.get("evidence_pack")
    assert pack.get("markdown")

    # Preparing the pack must NOT escalate status automatically
    mid_case = db.get_case(case2.id)
    assert mid_case is not None
    assert mid_case.status != CaseStatus.ESCALATED_CHARGEBACK

    # Declining confirmation must keep status unescalated
    declined_case = workflow.confirm_chargeback_escalation(case2.id, user_confirmed=False)
    assert declined_case.status != CaseStatus.ESCALATED_CHARGEBACK

    # Explicit user confirmation transitions status to ESCALATED_CHARGEBACK
    escalated_case = workflow.confirm_chargeback_escalation(case2.id, user_confirmed=True)
    assert escalated_case.status == CaseStatus.ESCALATED_CHARGEBACK


# ---------------------------------------------------------------------------
# Test 8: FastAPI Smoke Test
# ---------------------------------------------------------------------------


def test_8_fastapi_smoke_test(tmp_path: Path) -> None:
    from claim_ops.web.app import create_app

    cred_store = CredentialStore(
        fallback_path=tmp_path / "web_smoke_creds.json",
        use_keyring=False,
    )
    fastapi_app = create_app(
        db_path=tmp_path / "web_smoke.db",
        mail_provider=MockGmailProvider(),
        cred_store=cred_store,
    )

    client = TestClient(fastapi_app)

    status_resp = client.get("/api/status")
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    assert isinstance(status_data, dict)

    kb_resp = client.get("/api/knowledge")
    assert kb_resp.status_code == 200
    kb_data = kb_resp.json()
    assert isinstance(kb_data, dict)
    assert kb_data  # non-empty knowledge payload

    create_resp = client.post(
        "/api/cases",
        json={
            "description": "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
            "ai_enabled": False,
        },
    )
    assert create_resp.status_code in (200, 201)
    created = create_resp.json()
    assert isinstance(created, dict)
    case_obj = created.get("case", created)
    assert case_obj.get("id")
    assert case_obj.get("order_id") == "INV-CLAUDE-2026-1001"


# ---------------------------------------------------------------------------
# Test 9: Concurrent Dispatch Atomic Reservation (No TOCTOU Double-Send)
# ---------------------------------------------------------------------------


def test_9_concurrent_dispatch_atomic_reservation(tmp_path: Path) -> None:
    import threading
    import time

    from claim_ops.engine.dispatch import DispatchService

    class SlowMockMail(MockGmailProvider):
        def __init__(self) -> None:
            super().__init__()
            self.send_call_count = 0
            self._count_lock = threading.Lock()

        def send_email(self, to, subject, body, thread_id=None, attachments=None):
            # Artificial latency widens the window where a non-atomic check-then-send would race
            time.sleep(0.08)
            with self._count_lock:
                self.send_call_count += 1
            return super().send_email(
                to=to,
                subject=subject,
                body=body,
                thread_id=thread_id,
                attachments=attachments,
            )

    db_file = tmp_path / "concurrent_dispatch.db"
    db = Database(db_file)
    mail = SlowMockMail()
    kb = KnowledgeBase()
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=None)

    case = workflow.create_case_from_description(
        "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
        ai_enabled=False,
    )
    draft = workflow.prepare_initial_draft(case.id)

    # 1) Fire 4 concurrent threads attempting to send the exact same confirmed draft
    workers = 4
    barrier = threading.Barrier(workers)
    draft_results: list[dict] = []
    res_lock = threading.Lock()

    def _run_draft_send() -> None:
        # Each worker uses its own Database connection to the same SQLite file
        local_db = Database(db_file)
        local_dispatch = DispatchService(local_db, mail)
        try:
            barrier.wait()
            res = local_dispatch.send_draft(case, draft, user_confirmed=True)
            with res_lock:
                draft_results.append(res)
        finally:
            local_db.close()

    threads = [threading.Thread(target=_run_draft_send) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert mail.send_call_count == 1
    assert len(mail.sent_messages) == 1
    sent_count = sum(1 for r in draft_results if r.get("sent") is True)
    blocked_count = sum(1 for r in draft_results if r.get("sent") is False and r.get("deduplicated") is True)
    assert sent_count == 1
    assert blocked_count == workers - 1

    # Sync case thread/recipient so preauth follow-up can run
    sent_msg = mail.sent_messages[0]
    case = case.model_copy(
        update={
            "primary_thread_id": sent_msg.thread_id,
            "support_recipient": draft.recipient,
        }
    )
    db.save_case(case)
    followup = workflow.authorize_one_time_followup(case.id)

    # 2) Fire 4 concurrent threads attempting to execute the one-time preauth follow-up
    fu_barrier = threading.Barrier(workers)
    fu_results: list[dict] = []

    def _run_followup_send() -> None:
        local_db = Database(db_file)
        local_dispatch = DispatchService(local_db, mail)
        try:
            fu_barrier.wait()
            res = local_dispatch.execute_preauthorized_followup(case, followup)
            with res_lock:
                fu_results.append(res)
        finally:
            local_db.close()

    fu_threads = [threading.Thread(target=_run_followup_send) for _ in range(workers)]
    for t in fu_threads:
        t.start()
    for t in fu_threads:
        t.join()

    assert mail.send_call_count == 2
    assert len(mail.sent_messages) == 2
    assert sum(1 for r in fu_results if r.get("sent") is True) == 1
    assert sum(1 for r in fu_results if r.get("sent") is False and r.get("already_executed") is True) == workers - 1
    db.close()


# ---------------------------------------------------------------------------
# Test 10: Post-Send Local Write Failure & Uncertain Outcome (No Blind Retry)
# ---------------------------------------------------------------------------


def test_10_post_send_crash_and_uncertain_outcome_no_blind_retry(tmp_path: Path) -> None:
    from claim_ops.engine.dispatch import DispatchService

    # --- Subcase A: send_email() succeeds, then local persistence crashes ---
    db_file_a = tmp_path / "crash_after_send.db"
    db_a = Database(db_file_a)
    mail_a = MockGmailProvider()
    kb = KnowledgeBase()
    wf_a = DisputeWorkflow(db=db_a, mail=mail_a, kb=kb, ai_service=None)

    case_a = wf_a.create_case_from_description(
        "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
        ai_enabled=False,
    )
    draft_a = wf_a.prepare_initial_draft(case_a.id)

    # Inject a local DB failure right after mail.send_email() succeeds
    orig_finalize = db_a.finalize_send_key

    def _boom_finalize(key: str, msg_id: str) -> None:
        raise OSError("Simulated disk I/O crash during post-send local commit")

    db_a.finalize_send_key = _boom_finalize  # type: ignore[method-assign]
    dispatch_a = DispatchService(db_a, mail_a)
    first_res = dispatch_a.send_draft(case_a, draft_a, user_confirmed=True)

    assert len(mail_a.sent_messages) == 1
    assert first_res["sent"] is True
    assert first_res["post_send_persist_failed"] is True
    assert first_res["ambiguous_outcome"] is True
    assert first_res["requires_manual_reconcile"] is True

    # Restore DB / simulate process restart opening a fresh Database handle on the same file
    db_a.finalize_send_key = orig_finalize  # type: ignore[method-assign]
    db_a.close()

    restarted_db = Database(db_file_a)
    record = restarted_db.get_send_record(draft_a.idempotency_key)
    assert record is not None
    assert record["status"] in ("reserved", "uncertain")

    retry_dispatch = DispatchService(restarted_db, mail_a)
    retry_res = retry_dispatch.send_draft(case_a, draft_a, user_confirmed=True)
    # MUST NOT blindly re-send!
    assert retry_res["sent"] is False
    assert retry_res["deduplicated"] is True
    assert retry_res["ambiguous_outcome"] is True
    assert retry_res["requires_manual_reconcile"] is True
    assert len(mail_a.sent_messages) == 1
    restarted_db.close()

    # --- Subcase B: send_email() raises network TimeoutError (delivery uncertain) ---
    class TimeoutMailProvider(MockGmailProvider):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        def send_email(self, to, subject, body, thread_id=None, attachments=None):
            self.attempts += 1
            raise TimeoutError("Gmail API timed out after request transmission")

    db_file_b = tmp_path / "timeout_send.db"
    db_b = Database(db_file_b)
    mail_b = TimeoutMailProvider()
    wf_b = DisputeWorkflow(db=db_b, mail=mail_b, kb=kb, ai_service=None)

    case_b = wf_b.create_case_from_description(
        "Notion Plus 在 Google Play 上被扣了 $10",
        ai_enabled=False,
    )
    draft_b = wf_b.prepare_initial_draft(case_b.id)

    res_timeout = wf_b.confirm_and_send_draft(case_b.id, draft_b.id, user_confirmed=True)
    assert mail_b.attempts == 1
    assert res_timeout["sent"] is False
    assert res_timeout["ambiguous_outcome"] is True
    assert res_timeout["requires_manual_reconcile"] is True
    assert res_timeout["send_state"] == "uncertain"

    # Retrying after an uncertain timeout MUST NOT blindly call send_email() again
    res_retry = wf_b.confirm_and_send_draft(case_b.id, draft_b.id, user_confirmed=True)
    assert mail_b.attempts == 1
    assert res_retry["sent"] is False
    assert res_retry["deduplicated"] is True
    assert res_retry["ambiguous_outcome"] is True
    assert res_retry["requires_manual_reconcile"] is True
    db_b.close()


# ---------------------------------------------------------------------------
# Test 11: Web API Explicit Confirmation (Fail-Closed on Missing/False Field)
# ---------------------------------------------------------------------------


def test_11_web_api_explicit_confirmation_fail_closed(tmp_path: Path) -> None:
    from claim_ops.web.app import create_app

    cred_store = CredentialStore(
        fallback_path=tmp_path / "web_failclosed_creds.json",
        use_keyring=False,
    )
    mail = MockGmailProvider()
    fastapi_app = create_app(
        db_path=tmp_path / "web_failclosed.db",
        mail_provider=mail,
        cred_store=cred_store,
    )
    client = TestClient(fastapi_app)

    # Create Claude/Stripe case and prepare initial draft
    c_resp = client.post(
        "/api/cases",
        json={"description": "Claude Pro 取消续费后仍然被 Stripe 扣了 $20", "ai_enabled": False},
    )
    assert c_resp.status_code == 200
    case_id = c_resp.json()["id"]

    d_resp = client.post(f"/api/cases/{case_id}/drafts/initial")
    assert d_resp.status_code == 200
    draft_id = d_resp.json()["draft"]["id"]

    # 1) Send endpoint: missing body, empty JSON {}, and user_confirmed=False MUST NOT send
    for payload in (None, {}, {"user_confirmed": False}):
        resp = (
            client.post(f"/api/cases/{case_id}/drafts/{draft_id}/send")
            if payload is None
            else client.post(f"/api/cases/{case_id}/drafts/{draft_id}/send", json=payload)
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["sent"] is False
        assert data["requires_confirmation"] is True
        assert len(mail.sent_messages) == 0

    # Explicit user_confirmed=True DOES send
    ok_send = client.post(
        f"/api/cases/{case_id}/drafts/{draft_id}/send",
        json={"user_confirmed": True},
    )
    assert ok_send.status_code == 200
    assert ok_send.json()["sent"] is True
    assert len(mail.sent_messages) == 1

    # 2) Chargeback confirm endpoint: missing body, empty JSON {}, and user_confirmed=False MUST NOT escalate
    prep_resp = client.post(f"/api/cases/{case_id}/chargeback/prepare")
    assert prep_resp.status_code == 200

    for payload in (None, {}, {"user_confirmed": False}):
        resp = (
            client.post(f"/api/cases/{case_id}/chargeback/confirm")
            if payload is None
            else client.post(f"/api/cases/{case_id}/chargeback/confirm", json=payload)
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["escalated"] is False
        assert data["requires_confirmation"] is True
        assert data["case"]["status"] != CaseStatus.ESCALATED_CHARGEBACK.value

    # Explicit user_confirmed=True DOES escalate
    ok_cb = client.post(
        f"/api/cases/{case_id}/chargeback/confirm",
        json={"user_confirmed": True},
    )
    assert ok_cb.status_code == 200
    cb_data = ok_cb.json()
    assert cb_data["escalated"] is True
    assert cb_data["case"]["status"] == CaseStatus.ESCALATED_CHARGEBACK.value


# ---------------------------------------------------------------------------
# Test 12: Real GmailProvider Thread Sync / Polling into Workflow (Realistic Gmail API Mock)
# ---------------------------------------------------------------------------


def test_12_real_gmail_provider_thread_sync_into_workflow(tmp_path: Path) -> None:
    from claim_ops.web.app import create_app

    def _b64(text: str) -> str:
        return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")

    def _gmail_raw_msg(
        *,
        msg_id: str,
        thread_id: str,
        sender: str,
        to: str,
        subject: str,
        date_hdr: str,
        body_text: str,
        label_ids: list[str],
    ) -> dict[str, Any]:
        return {
            "id": msg_id,
            "threadId": thread_id,
            "labelIds": label_ids,
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [
                    {"name": "From", "value": sender},
                    {"name": "To", "value": to},
                    {"name": "Subject", "value": subject},
                    {"name": "Date", "value": date_hdr},
                ],
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": _b64(body_text)}},
                ],
            },
        }

    # Realistic Gmail API v1 service mock matching users().messages().list/get/send & users().threads().get
    class RealisticGmailApiService:
        def __init__(self) -> None:
            self.messages: dict[str, dict[str, Any]] = {}
            self.threads: dict[str, list[str]] = {}
            self.sent_counter = 0

        def add_raw_message(self, raw: dict[str, Any]) -> None:
            mid = raw["id"]
            tid = raw["threadId"]
            self.messages[mid] = raw
            self.threads.setdefault(tid, [])
            if mid not in self.threads[tid]:
                self.threads[tid].append(mid)

        def users(self):
            outer = self

            class _Exec:
                def __init__(self, payload: Any) -> None:
                    self._payload = payload

                def execute(self) -> Any:
                    return self._payload

            class _Messages:
                def list(self, userId: str, q: str = "", maxResults: int = 20):
                    tokens = [t.lower() for t in q.replace("OR", " ").split() if t.strip()]
                    matched = []
                    for mid, raw in outer.messages.items():
                        hdrs = " ".join(h["value"] for h in raw["payload"]["headers"])
                        part_text = ""
                        for p in raw["payload"].get("parts", []):
                            data = p.get("body", {}).get("data", "")
                            if data:
                                pad = data + "=" * ((4 - len(data) % 4) % 4)
                                part_text += base64.urlsafe_b64decode(pad).decode("utf-8", errors="ignore")
                        blob = f"{hdrs} {part_text}".lower()
                        if not tokens or any(tok in blob for tok in tokens):
                            matched.append({"id": mid, "threadId": raw["threadId"]})
                    return _Exec({"messages": matched[:maxResults]})

                def get(self, userId: str, id: str, format: str = "full"):
                    return _Exec(outer.messages[id])

                def send(self, userId: str, body: dict[str, Any]):
                    outer.sent_counter += 1
                    mid = f"gmail-sent-{outer.sent_counter}"
                    tid = body.get("threadId") or f"gmail-thr-{outer.sent_counter}"
                    raw_bytes = base64.urlsafe_b64decode(body["raw"] + "==")
                    decoded_text = raw_bytes.decode("utf-8", errors="replace")
                    raw = _gmail_raw_msg(
                        msg_id=mid,
                        thread_id=tid,
                        sender="demo.user@gmail.com",
                        to="support@anthropic.com",
                        subject="Refund Request - Claude Pro",
                        date_hdr="Fri, 16 Oct 2026 10:00:00 +0000",
                        body_text=decoded_text,
                        label_ids=["SENT"],
                    )
                    outer.add_raw_message(raw)
                    return _Exec({"id": mid, "threadId": tid})

            class _Threads:
                def get(self, userId: str, id: str, format: str = "full"):
                    mids = outer.threads.get(id, [])
                    return _Exec({"id": id, "messages": [outer.messages[m] for m in mids]})

            class _Users:
                def messages(self):
                    return _Messages()

                def threads(self):
                    return _Threads()

            return _Users()

    fake_api = RealisticGmailApiService()
    # Seed receipt initially (cancellation email arrives / resides in mailbox for back-search)
    fake_api.add_raw_message(
        _gmail_raw_msg(
            msg_id="gmail-msg-receipt-1",
            thread_id="gmail-thr-receipt-1",
            sender="Anthropic <invoice+statements@anthropic.com>",
            to="demo.user@gmail.com",
            subject="Your receipt from Anthropic, PBC (Stripe Receipt #INV-CLAUDE-2026-1001)",
            date_hdr="Thu, 15 Oct 2026 09:12:00 +0000",
            body_text=(
                "Receipt from Anthropic, PBC\nPowered by Stripe\n"
                "Product: Claude Pro Monthly\nInvoice Number: INV-CLAUDE-2026-1001\n"
                "Amount paid: $20.00 USD\nDate paid: October 15, 2026\n"
            ),
            label_ids=["INBOX"],
        )
    )

    real_gmail_provider = GmailProvider(service=fake_api)
    cred_store = CredentialStore(
        fallback_path=tmp_path / "gmail_sync_creds.json",
        use_keyring=False,
    )
    fastapi_app = create_app(
        db_path=tmp_path / "gmail_sync.db",
        mail_provider=real_gmail_provider,
        cred_store=cred_store,
    )
    client = TestClient(fastapi_app)

    # 1) Create case via real GmailProvider.search()
    c_resp = client.post(
        "/api/cases",
        json={"description": "Claude Pro 取消后仍被 Stripe 扣了 $20", "ai_enabled": False},
    )
    assert c_resp.status_code == 200
    case_summary = c_resp.json()
    case_id = case_summary["id"]
    assert case_summary["case"]["order_id"] == "INV-CLAUDE-2026-1001"
    # Evidence permalink must be a real Gmail URL
    assert any(
        ev["permalink"] == "https://mail.google.com/mail/u/0/#all/gmail-msg-receipt-1"
        for ev in case_summary["evidence"]
    )

    # 2) Prepare & explicitly confirm initial outbound send (establishes primary_thread_id)
    d_resp = client.post(f"/api/cases/{case_id}/drafts/initial")
    draft_id = d_resp.json()["draft"]["id"]
    s_resp = client.post(
        f"/api/cases/{case_id}/drafts/{draft_id}/send",
        json={"user_confirmed": True},
    )
    assert s_resp.status_code == 200
    assert s_resp.json()["sent"] is True
    thread_id = s_resp.json()["thread_id"]
    assert thread_id.startswith("gmail-thr-")

    # 3) Add cancellation email to mailbox & new inbound support reply to the Gmail thread
    fake_api.add_raw_message(
        _gmail_raw_msg(
            msg_id="gmail-msg-cancel-1",
            thread_id="gmail-thr-cancel-1",
            sender="Claude <no-reply@anthropic.com>",
            to="demo.user@gmail.com",
            subject="Your Claude Pro subscription has been canceled",
            date_hdr="Sat, 10 Oct 2026 14:30:00 +0000",
            body_text=(
                "This email confirms that your Claude Pro subscription has been canceled as of October 10, 2026.\n"
                "Cancellation Reference: CANCEL-CLAUDE-2026-1010\n"
            ),
            label_ids=["INBOX"],
        )
    )
    fake_api.add_raw_message(
        _gmail_raw_msg(
            msg_id="gmail-msg-support-reply-1",
            thread_id=thread_id,
            sender="Anthropic Support <support@anthropic.com>",
            to="demo.user@gmail.com",
            subject="Re: Refund Request - Claude Pro",
            date_hdr="Fri, 16 Oct 2026 15:40:00 +0000",
            body_text=(
                "Hello, before we approve your refund for $20.00, could you please provide "
                "your cancellation confirmation reference and Stripe invoice number?"
            ),
            label_ids=["INBOX"],
        )
    )

    # 4) Poll/sync the real Gmail thread via Web API -> ingests reply, skips SENT msg, auto back-searches!
    sync_resp = client.post(f"/api/cases/{case_id}/sync-thread")
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["synced"] is True
    assert sync_data["thread_id"] == thread_id
    assert sync_data["new_replies_processed"] == 1
    assert sync_data["skipped_count"] >= 1  # SENT outbound message skipped

    updated_summary = sync_data["case_summary"]
    assert updated_summary["case"]["cancellation_ref"] == "CANCEL-CLAUDE-2026-1010"
    assert any(
        ev["permalink"] == "https://mail.google.com/mail/u/0/#all/gmail-msg-cancel-1"
        for ev in updated_summary["evidence"]
    )
    latest_draft = updated_summary["drafts"][-1]
    assert latest_draft["fact_check"]["passed"] is True
    assert "CANCEL-CLAUDE-2026-1010" in latest_draft["body"]

    # 5) Re-polling the same thread is strictly idempotent (0 new replies processed)
    draft_count_before = len(updated_summary["drafts"])
    sync_resp_2 = client.post(f"/api/cases/{case_id}/sync-thread")
    assert sync_resp_2.status_code == 200
    assert sync_resp_2.json()["new_replies_processed"] == 0
    assert len(sync_resp_2.json()["case_summary"]["drafts"]) == draft_count_before


# ---------------------------------------------------------------------------
# Test 13: Background Poller (New Replies, Dedup, Due Preauth Follow-up,
#          Unauthorized / Already-Replied Guards, Error Recovery & Clean Stop)
# ---------------------------------------------------------------------------


def test_13_background_poller_replies_dedup_due_followup_and_error_recovery(tmp_path: Path) -> None:
    import time
    from datetime import datetime, timedelta, timezone

    from claim_ops.web.app import create_app

    class FlakyMockMail(MockGmailProvider):
        def __init__(self) -> None:
            super().__init__()
            self.fail_get_thread = False

        def get_thread(self, thread_id: str) -> list[EmailMessage]:
            if self.fail_get_thread:
                raise RuntimeError("Transient Gmail 503 Service Unavailable")
            return super().get_thread(thread_id)

    mail = FlakyMockMail()
    cred_store = CredentialStore(
        fallback_path=tmp_path / "bg_poller_creds.json",
        use_keyring=False,
    )
    app = create_app(
        db_path=tmp_path / "bg_poller.db",
        mail_provider=mail,
        cred_store=cred_store,
        sync_interval_seconds=0.08,
        enable_background_sync=True,
    )

    past_due = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

    with TestClient(app) as client:
        # Poller should be running automatically via FastAPI lifespan
        status_0 = client.get("/api/status").json()
        assert status_0["sync_status"]["running"] is True

        wf: DisputeWorkflow = app.state.workflow
        db: Database = app.state.db

        # Case A: Pre-authorized due follow-up, NO reply yet -> MUST auto-send ONCE in original thread
        c_due = wf.create_case_from_description(
            "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
            ai_enabled=False,
        )
        d_due = wf.prepare_initial_draft(c_due.id)
        wf.confirm_and_send_draft(c_due.id, d_due.id, user_confirmed=True)
        c_due = db.get_case(c_due.id)
        assert c_due is not None and c_due.primary_thread_id
        wf.authorize_one_time_followup(c_due.id, due_at=past_due)

        # Case B: NOT pre-authorized -> MUST NEVER auto-send
        c_unauth = wf.create_case_from_description(
            "Notion Plus 在 Google Play 上被扣了 $10",
            ai_enabled=False,
        )
        d_unauth = wf.prepare_initial_draft(c_unauth.id)
        wf.confirm_and_send_draft(c_unauth.id, d_unauth.id, user_confirmed=True)
        # Keep only default (preauth_enabled=False) reminder, force its due_at into the past
        for fu in db.list_followups(c_unauth.id):
            db.save_followup(fu.model_copy(update={"due_at": past_due}))

        # Case C: Pre-authorized due follow-up, BUT support reply arrives on thread ->
        # Background poller MUST ingest the reply first, auto back-search/draft, and NOT send follow-up!
        c_replied = wf.create_case_from_description(
            "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
            ai_enabled=False,
        )
        d_replied = wf.prepare_initial_draft(c_replied.id)
        wf.confirm_and_send_draft(c_replied.id, d_replied.id, user_confirmed=True)
        c_replied = db.get_case(c_replied.id)
        assert c_replied is not None and c_replied.primary_thread_id
        # Inject inbound support reply BEFORE the preauth follow-up is due so poller sees reply first
        mail.inject_simulated_reply(
            EmailMessage(
                id="msg-bg-reply-c-01",
                thread_id=c_replied.primary_thread_id,
                sender="Anthropic Support <support@anthropic.com>",
                to="demo.user@gmail.com",
                subject="Re: Refund Request - Claude Pro",
                date="2026-10-16T15:40:00Z",
                body="Please provide your cancellation confirmation reference and Stripe invoice number.",
                labels=["INBOX"],
                permalink="mock://mail/msg-bg-reply-c-01",
                is_simulated=True,
            ),
            thread_id=c_replied.primary_thread_id,
        )
        wf.authorize_one_time_followup(c_replied.id, due_at=past_due)

        # Wait for background poller to run at least 2 cycles after setup without any button click
        cycles_baseline = client.get("/api/status").json()["sync_status"]["cycles_completed"]
        deadline = time.time() + 3.0
        while time.time() < deadline:
            st = client.get("/api/status").json()["sync_status"]
            if st["cycles_completed"] >= cycles_baseline + 2:
                break
            time.sleep(0.05)

        st_after = client.get("/api/status").json()["sync_status"]
        assert st_after["cycles_completed"] >= cycles_baseline + 2
        assert st_after["last_status"] == "ok"
        assert st_after["last_sync_at"] is not None

        # Total outbound = 3 initial drafts + EXACTLY 1 automatic follow-up (Case A only!)
        assert len(mail.sent_messages) == 4
        followup_msgs = [m for m in mail.sent_messages if "Follow-up" in m.subject]
        assert len(followup_msgs) == 1
        assert followup_msgs[0].thread_id == c_due.primary_thread_id
        assert followup_msgs[0].to == c_due.support_recipient

        # Case B (unauthorized) had zero follow-ups sent
        c_unauth_tid = db.get_case(c_unauth.id).primary_thread_id
        assert all(m.thread_id != c_unauth_tid for m in followup_msgs)

        # Case C: inbound reply was ingested automatically, next draft created, and follow-up canceled (not sent)
        c_replied_drafts = db.list_drafts(c_replied.id)
        assert len(c_replied_drafts) == 2  # initial + auto-drafted reply (deduplicated across cycles!)
        assert c_replied_drafts[-1].fact_check.passed is True
        c_replied_fus = [f for f in db.list_followups(c_replied.id) if f.preauth_enabled]
        assert c_replied_fus and c_replied_fus[-1].status == "canceled"
        assert c_replied_fus[-1].preauth_used is False

        # Trigger transient error -> poller records error state and survives
        mail.fail_get_thread = True
        err_res = client.post("/api/sync/run").json()
        assert err_res["ok"] is False
        assert err_res["sync_status"]["last_status"] == "error"
        assert "503" in (err_res["sync_status"]["last_error"] or "")

        # Clear error -> poller recovers automatically on next cycle/manual run
        mail.fail_get_thread = False
        rec_res = client.post("/api/sync/run").json()
        assert rec_res["ok"] is True
        assert rec_res["sync_status"]["last_status"] == "ok"
        assert rec_res["sync_status"]["last_error"] is None
        # Still strictly no duplicate sends!
        assert len(mail.sent_messages) == 4

    # After exiting TestClient lifespan, background poller MUST be cleanly stopped
    assert app.state.poller.is_running() is False
    assert app.state.poller.get_status()["last_status"] == "stopped"


# ---------------------------------------------------------------------------
# Test 14: Chargeback Export/Copy + Mode Distinction + README/CLI Parity
# ---------------------------------------------------------------------------


def test_14_chargeback_export_ui_modes_and_readme_cli_parity(tmp_path: Path) -> None:
    from claim_ops.__main__ import build_parser
    from claim_ops.config import PROJECT_ROOT
    from claim_ops.web.app import create_app

    # 1) Chargeback export (.md & .json) works and preserves confirmation gate
    cred_store = CredentialStore(
        fallback_path=tmp_path / "cb_export_creds.json",
        use_keyring=False,
    )
    app_mock = create_app(
        db_path=tmp_path / "cb_export.db",
        mail_provider=MockGmailProvider(),
        cred_store=cred_store,
        enable_background_sync=False,
    )
    client = TestClient(app_mock)

    # Mock mode status & UI HTML checks
    st_mock = client.get("/api/status").json()
    assert st_mock["mode"] == "mock_demo"
    assert st_mock["mock_mode"] is True

    html = client.get("/").text
    assert "copyChargebackMarkdown" in html
    assert "/chargeback/export?format=markdown" in html
    assert "/chargeback/export?format=json" in html
    assert "runGlobalSync" in html
    assert "syncCurrentThread" in html

    c_resp = client.post(
        "/api/cases",
        json={"description": "Claude Pro 取消续费后仍然被 Stripe 扣了 $20", "ai_enabled": False},
    )
    case_id = c_resp.json()["id"]

    # Export Markdown & JSON directly for bank submission
    md_resp = client.get(f"/api/cases/{case_id}/chargeback/export?format=markdown")
    assert md_resp.status_code == 200
    assert "attachment;" in md_resp.headers.get("content-disposition", "")
    assert "INV-CLAUDE-2026-1001" in md_resp.text
    assert "20.00" in md_resp.text

    json_resp = client.get(f"/api/cases/{case_id}/chargeback/export?format=json")
    assert json_resp.status_code == 200
    assert "attachment;" in json_resp.headers.get("content-disposition", "")
    pack_data = json_resp.json()
    assert pack_data["requires_user_confirmation"] is True
    assert pack_data["header"]["order_id"] == "INV-CLAUDE-2026-1001"

    # Exporting materials MUST NOT bypass the confirmation gate or escalate status
    case_after_export = client.get(f"/api/cases/{case_id}").json()["case"]
    assert case_after_export["status"] != CaseStatus.ESCALATED_CHARGEBACK.value

    # 2) Formal Gmail mode distinction in /api/status
    app_gmail = create_app(
        db_path=tmp_path / "gmail_mode.db",
        mail_provider=GmailProvider(token_path=tmp_path / "nonexistent_token.json"),
        cred_store=cred_store,
        enable_background_sync=False,
    )
    st_gmail = TestClient(app_gmail).get("/api/status").json()
    assert st_gmail["mock_mode"] is False
    assert st_gmail["mode"] == "gmail_unauthenticated"

    # 3) README & CLI flag parity check
    parser = build_parser()
    parsed_auth = parser.parse_args(["auth-gmail", "--credentials", "client_secret.json"])
    assert parsed_auth.credentials == "client_secret.json"
    parsed_serve = parser.parse_args(["serve", "--real-gmail", "--sync-interval", "45"])
    assert parsed_serve.real_gmail is True
    assert parsed_serve.sync_interval == 45.0

    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "--credentials" in readme_text
    assert "--real-gmail" in readme_text
    assert "--client-secret" not in readme_text


# ---------------------------------------------------------------------------
# Test 15: Demo vs Real DB Isolation, Formal-Mode 403 Guard,
#          Skip Due Follow-up on Sync Failure & Honest SQLite Docs
# ---------------------------------------------------------------------------


def test_15_isolation_db_paths_backend_403_and_sync_failure_skips_followup(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from claim_ops.config import DEFAULT_DB_PATH, DEMO_DB_PATH, PROJECT_ROOT
    from claim_ops.web.app import create_app

    # 1) Default DB path isolation: Mock uses DEMO_DB_PATH, real Gmail preserves DEFAULT_DB_PATH
    assert DEMO_DB_PATH != DEFAULT_DB_PATH
    assert DEMO_DB_PATH.name == "claim_ops_demo.db"
    assert DEFAULT_DB_PATH.name == "claim_ops.db"

    cred_store = CredentialStore(
        fallback_path=tmp_path / "iso_creds.json",
        use_keyring=False,
    )
    app_demo_default = create_app(
        mail_provider=MockGmailProvider(),
        cred_store=cred_store,
        enable_background_sync=False,
    )
    assert Path(app_demo_default.state.db.db_path) == DEMO_DB_PATH
    app_demo_default.state.db.close()

    app_real_default = create_app(
        mail_provider=GmailProvider(token_path=tmp_path / "no_token.json"),
        cred_store=cred_store,
        enable_background_sync=False,
    )
    assert Path(app_real_default.state.db.db_path) == DEFAULT_DB_PATH
    app_real_default.state.db.close()

    # 2) Formal Gmail mode backend MUST reject /api/demo/seed and /api/cases/*/simulate-reply with 403
    app_real = create_app(
        db_path=tmp_path / "real_guard.db",
        mail_provider=GmailProvider(token_path=tmp_path / "no_token.json"),
        cred_store=cred_store,
        enable_background_sync=False,
    )
    real_client = TestClient(app_real)
    seed_resp = real_client.post("/api/demo/seed", json={})
    assert seed_resp.status_code == 403
    sim_resp = real_client.post(
        "/api/cases/case-fake-001/simulate-reply",
        json={"preset": "claude_request_evidence"},
    )
    assert sim_resp.status_code == 403
    app_real.state.db.close()

    # 3) If a case's Gmail thread sync fails in the current cycle, skip its due preauth follow-up
    class PerThreadFlakyMail(MockGmailProvider):
        def __init__(self) -> None:
            super().__init__()
            self.failing_threads: set[str] = set()

        def get_thread(self, thread_id: str) -> list[EmailMessage]:
            if thread_id in self.failing_threads:
                raise RuntimeError(f"Gmail API transient error on thread {thread_id}")
            return super().get_thread(thread_id)

    mail = PerThreadFlakyMail()
    app_sync = create_app(
        db_path=tmp_path / "sync_skip.db",
        mail_provider=mail,
        cred_store=cred_store,
        enable_background_sync=False,
    )
    wf: DisputeWorkflow = app_sync.state.workflow
    db: Database = app_sync.state.db
    poller = app_sync.state.poller

    past_due = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    case = wf.create_case_from_description(
        "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
        ai_enabled=False,
    )
    draft = wf.prepare_initial_draft(case.id)
    wf.confirm_and_send_draft(case.id, draft.id, user_confirmed=True)
    case = db.get_case(case.id)
    assert case is not None and case.primary_thread_id
    wf.authorize_one_time_followup(case.id, due_at=past_due)

    # Mark this case's thread as failing -> poller MUST skip due follow-up (unknown if replied)
    mail.failing_threads.add(case.primary_thread_id)
    sent_before = len(mail.sent_messages)
    res_fail = poller.run_once(trigger="manual")
    assert res_fail["ok"] is False
    assert res_fail["followups_sent"] == 0
    assert len(mail.sent_messages) == sent_before
    assert any(
        r.get("skipped_reason") == "sync_failed_this_cycle"
        for r in res_fail["followup_reports"]
    )
    fu_list = [f for f in db.list_followups(case.id) if f.preauth_enabled]
    assert fu_list and fu_list[-1].preauth_used is False and fu_list[-1].status == "scheduled"
    assert any(ev.event_type == "preauth_followup_skipped_sync_error" for ev in db.list_events(case.id))

    # Once sync recovers (and no reply arrived), next cycle executes the due follow-up strictly once
    mail.failing_threads.clear()
    res_ok = poller.run_once(trigger="manual")
    assert res_ok["ok"] is True
    assert res_ok["followups_sent"] == 1
    assert len(mail.sent_messages) == sent_before + 1
    app_sync.state.db.close()

    # 4) README accurately describes local SQLite storage (no misleading "不入库" claim)
    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "claim_ops_demo.db" in readme_text
    assert "claim_ops.db" in readme_text
    assert "snippet" in readme_text
    assert "不入库" not in readme_text


# ---------------------------------------------------------------------------
# Test 16: Deterministic Regression — Cases Created / Thread-Linked / Changed
#          After Sync Snapshot MUST NOT Be Swept by Follow-up in Same Cycle
# ---------------------------------------------------------------------------


def test_16_post_snapshot_new_case_or_thread_not_swept_by_followup(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from claim_ops.web.app import create_app

    past_due = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    late_case_holder: dict[str, str] = {}

    class HookedMockMail(MockGmailProvider):
        def __init__(self) -> None:
            super().__init__()
            self.on_get_thread_once = None
            self.on_after_get_thread = None

        def get_thread(self, thread_id: str) -> list[EmailMessage]:
            cb = self.on_get_thread_once
            if cb is not None:
                self.on_get_thread_once = None
                cb(thread_id)
            msgs = super().get_thread(thread_id)
            after_cb = self.on_after_get_thread
            if after_cb is not None and after_cb(thread_id):
                self.on_after_get_thread = None
            return msgs

    mail = HookedMockMail()
    cred_store = CredentialStore(
        fallback_path=tmp_path / "post_snap_creds.json",
        use_keyring=False,
    )
    app = create_app(
        db_path=tmp_path / "post_snap.db",
        mail_provider=mail,
        cred_store=cred_store,
        enable_background_sync=False,
    )
    wf: DisputeWorkflow = app.state.workflow
    db: Database = app.state.db
    poller = app.state.poller

    # Anchor case that is already in the Step 1 snapshot
    c_anchor = wf.create_case_from_description(
        "Notion Plus 在 Google Play 上被扣了 $10",
        ai_enabled=False,
    )
    d_anchor = wf.prepare_initial_draft(c_anchor.id)
    wf.confirm_and_send_draft(c_anchor.id, d_anchor.id, user_confirmed=True)

    # Deterministic hook: during Step 1 (after sync_all_active_threads already snapshotted db.list_cases()),
    # create a brand-new case, send its initial email, inject an inbound reply on its thread,
    # and authorize a past-due one-time follow-up.
    def _create_late_case_mid_cycle(_tid: str) -> None:
        c_late = wf.create_case_from_description(
            "Claude Pro 取消续费后仍然被 Stripe 扣了 $20",
            ai_enabled=False,
        )
        d_late = wf.prepare_initial_draft(c_late.id)
        wf.confirm_and_send_draft(c_late.id, d_late.id, user_confirmed=True)
        c_late_ref = db.get_case(c_late.id)
        assert c_late_ref is not None and c_late_ref.primary_thread_id
        mail.inject_simulated_reply(
            EmailMessage(
                id="msg-late-reply-01",
                thread_id=c_late_ref.primary_thread_id,
                sender="Anthropic Support <support@anthropic.com>",
                to="demo.user@gmail.com",
                subject="Re: Refund Request - Claude Pro",
                date="2026-10-16T15:40:00Z",
                body="Please share your cancellation confirmation reference and Stripe invoice ID.",
                labels=["INBOX"],
                permalink="mock://mail/msg-late-reply-01",
                is_simulated=True,
            ),
            thread_id=c_late_ref.primary_thread_id,
        )
        wf.authorize_one_time_followup(c_late.id, due_at=past_due)
        late_case_holder["id"] = c_late.id

    mail.on_get_thread_once = _create_late_case_mid_cycle

    # Cycle 1: c_late was NOT in Step 0/1's snapshot -> MUST NOT be swept by Step 2 follow-up!
    res1 = poller.run_once(trigger="manual")
    assert res1["ok"] is True
    assert res1["followups_sent"] == 0
    late_id = late_case_holder["id"]
    assert any(
        r.get("case_id") == late_id
        and r.get("skipped_reason") in ("not_synced_this_cycle", "authorized_after_sync_snapshot")
        for r in res1["followup_reports"]
    )
    # Only the 2 initial drafts (c_anchor + c_late) were sent; ZERO follow-ups!
    assert len(mail.sent_messages) == 2

    # Cycle 2: now Step 1 syncs c_late's thread, ingests the reply, and cancels the follow-up!
    res2 = poller.run_once(trigger="manual")
    assert res2["ok"] is True
    assert res2["new_replies_processed"] == 1
    assert res2["followups_sent"] == 0
    assert len(mail.sent_messages) == 2
    late_fus = [f for f in db.list_followups(late_id) if f.preauth_enabled]
    assert late_fus and late_fus[-1].status == "canceled" and late_fus[-1].preauth_used is False

    # Scenario B: Existing case ALREADY synced in Step 1, then reply arrives + newly authorized mid-cycle ->
    # MUST NOT fire in the same cycle (authorized_after_sync_snapshot); next cycle ingests reply & cancels!
    c_anchor_ref = db.get_case(c_anchor.id)
    assert c_anchor_ref is not None and c_anchor_ref.primary_thread_id

    def _authorize_anchor_mid_cycle(tid: str) -> bool:
        if tid != c_anchor_ref.primary_thread_id:
            return False
        mail.inject_simulated_reply(
            EmailMessage(
                id="msg-anchor-midcycle-reply-01",
                thread_id=c_anchor_ref.primary_thread_id,
                sender="Notion Support <team@makenotion.com>",
                to="demo.user@gmail.com",
                subject="Re: Refund Request - Notion Plus",
                date="2026-10-20T10:15:00Z",
                body="Please share your GPA order number and cancellation date.",
                labels=["INBOX"],
                permalink="mock://mail/msg-anchor-midcycle-reply-01",
                is_simulated=True,
            ),
            thread_id=c_anchor_ref.primary_thread_id,
        )
        wf.authorize_one_time_followup(c_anchor.id, due_at=past_due)
        return True

    mail.on_after_get_thread = _authorize_anchor_mid_cycle
    res_b1 = poller.run_once(trigger="manual")
    assert res_b1["followups_sent"] == 0
    assert any(
        r.get("case_id") == c_anchor.id
        and r.get("skipped_reason") == "authorized_after_sync_snapshot"
        for r in res_b1["followup_reports"]
    )
    assert len(mail.sent_messages) == 2

    res_b2 = poller.run_once(trigger="manual")
    assert res_b2["followups_sent"] == 0
    assert len(mail.sent_messages) == 2

    # Scenario C: Existing case whose primary_thread_id changed since Step 1 synced old thread -> MUST skip!
    c_sw = wf.create_case_from_description(
        "Notion Plus 在 Google Play 上被扣了 $10",
        ai_enabled=False,
    )
    d_sw = wf.prepare_initial_draft(c_sw.id)
    wf.confirm_and_send_draft(c_sw.id, d_sw.id, user_confirmed=True)
    c_sw_ref = db.get_case(c_sw.id)
    assert c_sw_ref is not None and c_sw_ref.primary_thread_id
    fu_sw = wf.authorize_one_time_followup(c_sw.id, due_at=past_due)
    old_tid = c_sw_ref.primary_thread_id
    db.save_case(c_sw_ref.model_copy(update={"primary_thread_id": "thr-switched-new"}))

    direct_reports = wf.execute_due_preauthorized_followups(
        synced_threads_by_case={c_sw.id: old_tid},
        eligible_followup_ids={fu_sw.id},
    )
    assert any(
        r.get("case_id") == c_sw.id and r.get("skipped_reason") == "thread_changed_since_sync"
        for r in direct_reports
    )
    assert len(mail.sent_messages) == 3  # only c_sw initial draft added; ZERO follow-ups!
    app.state.db.close()
