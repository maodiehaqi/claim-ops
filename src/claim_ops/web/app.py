"""FastAPI web application and REST API for ClaimOps."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from claim_ops.ai.service import AIService, DATA_TRANSMISSION_NOTICE
from claim_ops.channels.google_play import GooglePlayRouter
from claim_ops.channels.stripe import StripeRouter
from claim_ops.config import DEFAULT_DB_PATH, DEMO_DB_PATH
from claim_ops.db import Database
from claim_ops.engine.poller import BackgroundSyncService
from claim_ops.engine.workflow import DisputeWorkflow
from claim_ops.knowledge.loader import KnowledgeBase
from claim_ops.mail.base import MailProvider
from claim_ops.mail.gmail_provider import GmailProvider
from claim_ops.mail.mock_provider import MockGmailProvider
from claim_ops.models import Channel, DisputeCase, EmailMessage, PortalRecommendation
from claim_ops.security.credentials import CredentialStore

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML_PATH = STATIC_DIR / "index.html"

DEMO_SCENARIO_DESCRIPTIONS: list[tuple[str, str]] = [
    (
        "claude_stripe",
        "我 10 月 10 日已经取消了 Claude Pro 订阅，但 10 月 15 日还是通过 Stripe 扣了我 $20.00，请帮我申请全额退款",
    ),
    (
        "notion_google_play",
        "我的 Notion Plus 在 Google Play 上 10 月 12 日就取消了，但 10 月 18 日依然被扣了 $10.00，请帮我申诉退款",
    ),
    (
        "cursor_ambiguous",
        "Cursor 最近通过 Stripe 扣了我 $20.00，我怀疑是重复扣费，请帮我核实并退款",
    ),
]


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class AIKeySettingsRequest(BaseModel):
    action: str = "save"  # save | delete
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    consent_granted: bool | None = None


class CreateCaseRequest(BaseModel):
    description: str = Field(..., min_length=1)
    ai_enabled: bool = False


class ConfirmCandidateRequest(BaseModel):
    candidate_id: str = Field(..., min_length=1)


class ConfirmActionRequest(BaseModel):
    user_confirmed: bool = False


class SyncThreadRequest(BaseModel):
    thread_id: str | None = None
    simulate_ai_failure: str | None = None


class PreauthFollowupRequest(BaseModel):
    due_at: str | None = None


class SimulateReplyRequest(BaseModel):
    preset: str | None = None
    sender: str | None = None
    subject: str | None = None
    body: str | None = None
    message_id: str | None = None
    simulate_ai_failure: str | None = None


class UpdateMilestonesRequest(BaseModel):
    renewal_canceled: str | None = None
    renewal_canceled_at: str | None = None
    renewal_evidence_id: str | None = None
    refund_approved: str | None = None
    refund_approved_amount: float | None = None
    refund_approved_at: str | None = None
    refund_approved_evidence_id: str | None = None
    refund_settled: str | None = None
    refund_settled_at: str | None = None
    refund_settled_evidence_id: str | None = None


class DemoSeedRequest(BaseModel):
    ai_enabled: bool = False
    force: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _recommend_portal_for_case(case: DisputeCase, kb: KnowledgeBase) -> PortalRecommendation | None:
    if case.channel == Channel.GOOGLE_PLAY:
        return GooglePlayRouter.recommend_portal(
            charge_date=case.charge_date,
            merchant_key=case.merchant_key,
            kb=kb,
        )
    if case.channel == Channel.STRIPE:
        return StripeRouter.recommend_portal(
            merchant_key=case.merchant_key,
            merchant_name=case.merchant or "Stripe Merchant",
            kb=kb,
        )
    return None


def _build_case_summary(db: Database, kb: KnowledgeBase, case_id: str) -> dict[str, Any]:
    case = db.get_case(case_id)
    if case is None:
        raise HTTPException(status_code=404, detail=f"Case '{case_id}' not found.")

    candidates = db.get_candidates(case_id)
    evidence = db.get_evidence(case_id)
    drafts = db.list_drafts(case_id)
    followups = db.list_followups(case_id)
    interventions = db.list_interventions(case_id)
    events = db.list_events(case_id)
    portal = _recommend_portal_for_case(case, kb)

    reasons_breakdown: dict[str, int] = {}
    for inv in interventions:
        label = inv.reason_label or inv.reason.value
        reasons_breakdown[label] = reasons_breakdown.get(label, 0) + 1

    intervention_summary = {
        "total": len(interventions),
        "pending": sum(1 for i in interventions if not i.resolved),
        "resolved": sum(1 for i in interventions if i.resolved),
        "reasons": reasons_breakdown,
    }

    return {
        "id": case.id,
        "case": case.model_dump(mode="json"),
        "candidates": [c.model_dump(mode="json") for c in candidates],
        "evidence": [e.model_dump(mode="json") for e in evidence],
        "drafts": [d.model_dump(mode="json") for d in drafts],
        "followups": [f.model_dump(mode="json") for f in followups],
        "interventions": [i.model_dump(mode="json") for i in interventions],
        "intervention_summary": intervention_summary,
        "events": [ev.model_dump(mode="json") for ev in events],
        "portal": portal.model_dump(mode="json") if portal is not None else None,
    }


def _build_simulated_reply(
    case: DisputeCase,
    req: SimulateReplyRequest,
    mail: MailProvider,
) -> EmailMessage:
    thread_id = case.primary_thread_id or f"thr-sim-{case.id[:8]}"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    preset = (req.preset or "").strip()

    # Check if MockGmailProvider has this preset directly in mock_mailbox.json
    if preset and isinstance(mail, MockGmailProvider):
        if preset in mail.list_simulated_reply_keys():
            return mail.inject_simulated_reply(preset, thread_id=thread_id)

    # Built-in extra demo presets (partial refund offer / refusal)
    support_sender = case.support_recipient or "support@merchant.example.com"
    order_ref = case.order_id or "UNKNOWN-ORDER"
    amount_val = case.amount if case.amount is not None else 20.0
    partial_amt = round(amount_val * 0.5, 2)

    if preset == "partial_refund_offer":
        msg = EmailMessage(
            id=req.message_id or f"msg-sim-partial-{uuid.uuid4().hex[:8]}",
            thread_id=thread_id,
            sender=req.sender or f"Billing Support <{support_sender}>",
            to="demo.user@gmail.com",
            subject=req.subject or f"Re: Refund Request ({order_ref})",
            date=now_iso,
            body=(
                f"Hello,\n\nWe reviewed your subscription charge of ${amount_val:.2f} USD "
                f"for order {order_ref}. Because the billing cycle already started, we can offer "
                f"a 50% partial refund of ${partial_amt:.2f} USD (or account credit) as a courtesy. "
                "Please let us know if you accept this partial refund offer.\n\nBest regards,\nBilling Support"
            ),
            labels=["INBOX"],
            permalink=mail.get_permalink(req.message_id or f"msg-sim-partial-{case.id[:8]}"),
            is_simulated=True,
        )
    elif preset == "refusal":
        msg = EmailMessage(
            id=req.message_id or f"msg-sim-refusal-{uuid.uuid4().hex[:8]}",
            thread_id=thread_id,
            sender=req.sender or f"Billing Support <{support_sender}>",
            to="demo.user@gmail.com",
            subject=req.subject or f"Re: Refund Request ({order_ref})",
            date=now_iso,
            body=(
                f"Hello,\n\nAfter reviewing order {order_ref} (${amount_val:.2f} USD), "
                "we regret to inform you that this subscription charge is non-refundable under our "
                "terms of service and we must decline your refund request.\n\nBest regards,\nBilling Support"
            ),
            labels=["INBOX"],
            permalink=mail.get_permalink(req.message_id or f"msg-sim-refusal-{case.id[:8]}"),
            is_simulated=True,
        )
    else:
        if not req.body and not preset:
            raise HTTPException(
                status_code=400,
                detail="Either 'preset' or 'body' must be provided to simulate a support reply.",
            )
        msg_id = req.message_id or f"msg-sim-custom-{uuid.uuid4().hex[:8]}"
        msg = EmailMessage(
            id=msg_id,
            thread_id=thread_id,
            sender=req.sender or f"Billing Support <{support_sender}>",
            to="demo.user@gmail.com",
            subject=req.subject or f"Re: Refund Request ({order_ref})",
            date=now_iso,
            body=req.body or "",
            labels=["INBOX"],
            permalink=mail.get_permalink(msg_id),
            is_simulated=True,
        )

    if isinstance(mail, MockGmailProvider):
        return mail.inject_simulated_reply(msg, thread_id=thread_id)
    return msg


# ---------------------------------------------------------------------------
# App Factory
# ---------------------------------------------------------------------------


def create_app(
    db_path: str | Path | None = None,
    mail_provider: MailProvider | None = None,
    ai_service: AIService | None = None,
    cred_store: CredentialStore | None = None,
    sync_interval_seconds: float = 60.0,
    enable_background_sync: bool = True,
) -> FastAPI:
    """Create and wire the ClaimOps FastAPI application."""
    mail: MailProvider = mail_provider if mail_provider is not None else MockGmailProvider()
    default_path = DEMO_DB_PATH if isinstance(mail, MockGmailProvider) else DEFAULT_DB_PATH
    db = Database(db_path if db_path is not None else default_path)
    kb = KnowledgeBase()
    store = cred_store if cred_store is not None else (
        ai_service.cred_store if ai_service is not None else CredentialStore()
    )
    ai = ai_service if ai_service is not None else AIService(store)
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=ai)
    poller = BackgroundSyncService(workflow=workflow, interval_seconds=sync_interval_seconds)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_background_sync:
            poller.start()
        try:
            yield
        finally:
            poller.stop()

    app = FastAPI(
        title="ClaimOps — AI Subscription Dispute Assistant",
        version="0.1.0",
        lifespan=lifespan,
    )

    # Expose handles for CLI / test inspection
    app.state.db = db
    app.state.kb = kb
    app.state.mail_provider = mail
    app.state.cred_store = store
    app.state.ai_service = ai
    app.state.workflow = workflow
    app.state.poller = poller

    # ------------------------------------------------------------------
    # Static Web UI
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def serve_index() -> HTMLResponse:
        if not INDEX_HTML_PATH.exists():
            raise HTTPException(status_code=500, detail="Web UI index.html not found.")
        return HTMLResponse(INDEX_HTML_PATH.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Status & BYOK AI Settings
    # ------------------------------------------------------------------

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        is_mock = isinstance(mail, MockGmailProvider)
        if isinstance(mail, GmailProvider):
            gmail_auth = mail.is_authorized()
        else:
            gmail_auth = False

        llm_cfg = store.get_llm_config()
        safe_cfg: dict[str, Any] = {
            "base_url": llm_cfg["base_url"] if llm_cfg else "https://api.openai.com/v1",
            "model": llm_cfg["model"] if llm_cfg else "gpt-4o-mini",
            "masked_key": llm_cfg["masked_key"] if llm_cfg else "",
            "storage": llm_cfg["storage"] if llm_cfg else "none",
        }

        return {
            "mode": (
                "mock_demo"
                if is_mock
                else ("gmail_live" if gmail_auth else "gmail_unauthenticated")
            ),
            "gmail_authenticated": gmail_auth,
            "mock_mode": is_mock,
            "mail_provider": type(mail).__name__,
            "db_path": str(db.db_path),
            "ai_key_configured": store.has_api_key(),
            "ai_consent_granted": store.has_ai_consent(),
            "ai_provider_config": safe_cfg,
            "data_transmission_notice": DATA_TRANSMISSION_NOTICE,
            "sync_status": poller.get_status(),
        }

    @app.post("/api/sync/run")
    def run_manual_sync() -> dict[str, Any]:
        """Manually trigger a full active-thread sync & due pre-authorized follow-up check."""
        return poller.run_once(trigger="manual")

    @app.post("/api/settings/ai-key")
    def update_ai_key_settings(req: AIKeySettingsRequest) -> dict[str, Any]:
        action = (req.action or "save").strip().lower()
        if action == "delete":
            store.delete_llm_config()
            store.set_ai_consent(False)
            return {
                "ok": True,
                "ai_key_configured": False,
                "ai_consent_granted": False,
                "masked_key": "",
            }

        if req.consent_granted is not None:
            store.set_ai_consent(bool(req.consent_granted))

        existing = store.get_llm_config()
        key_to_save = (req.api_key or "").strip()
        if not key_to_save and existing is not None:
            key_to_save = existing["api_key"]

        saved_info: dict[str, Any] | None = None
        if key_to_save:
            try:
                saved_info = store.set_llm_config(
                    api_key=key_to_save,
                    base_url=req.base_url or (existing["base_url"] if existing else None),
                    model=req.model or (existing["model"] if existing else None),
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "ok": True,
            "ai_key_configured": store.has_api_key(),
            "ai_consent_granted": store.has_ai_consent(),
            "base_url": saved_info["base_url"] if saved_info else (req.base_url or "https://api.openai.com/v1"),
            "model": saved_info["model"] if saved_info else (req.model or "gpt-4o-mini"),
            "masked_key": saved_info["masked_key"] if saved_info else "",
            "storage": saved_info["storage"] if saved_info else "none",
        }

    # ------------------------------------------------------------------
    # Knowledge Base
    # ------------------------------------------------------------------

    @app.get("/api/knowledge")
    def get_knowledge() -> dict[str, Any]:
        return {
            "official_rules": kb.get_official_rules(),
            "playbooks": kb.get_playbooks(),
            "cases_library": kb.get_cases_library(),
        }

    # ------------------------------------------------------------------
    # Cases CRUD & Workflow Endpoints
    # ------------------------------------------------------------------

    @app.get("/api/cases")
    def list_cases() -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for c in db.list_cases():
            invs = db.list_interventions(c.id)
            result.append(
                {
                    "id": c.id,
                    "case": c.model_dump(mode="json"),
                    "intervention_count": len(invs),
                    "pending_interventions": sum(1 for i in invs if not i.resolved),
                }
            )
        return result

    @app.post("/api/cases")
    def create_case(req: CreateCaseRequest) -> dict[str, Any]:
        try:
            case = workflow.create_case_from_description(
                description=req.description,
                ai_enabled=req.ai_enabled,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _build_case_summary(db, kb, case.id)

    @app.get("/api/cases/{case_id}")
    def get_case(case_id: str) -> dict[str, Any]:
        return _build_case_summary(db, kb, case_id)

    @app.post("/api/cases/{case_id}/confirm-candidate")
    def confirm_candidate(case_id: str, req: ConfirmCandidateRequest) -> dict[str, Any]:
        try:
            workflow.confirm_candidate_order(case_id, req.candidate_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _build_case_summary(db, kb, case_id)

    @app.post("/api/cases/{case_id}/drafts/initial")
    def prepare_initial_draft(case_id: str) -> dict[str, Any]:
        try:
            draft = workflow.prepare_initial_draft(case_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "draft": draft.model_dump(mode="json"),
            "case_summary": _build_case_summary(db, kb, case_id),
        }

    @app.post("/api/cases/{case_id}/drafts/{draft_id}/send")
    def send_draft(
        case_id: str,
        draft_id: str,
        req: ConfirmActionRequest | None = None,
    ) -> dict[str, Any]:
        # Fail-closed: require explicit user_confirmed=True
        confirmed = bool(req.user_confirmed) if req is not None else False
        try:
            result = workflow.confirm_and_send_draft(
                case_id=case_id,
                draft_id=draft_id,
                user_confirmed=confirmed,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        payload = dict(result) if isinstance(result, dict) else {"result": result}
        payload["case_summary"] = _build_case_summary(db, kb, case_id)
        return payload

    @app.post("/api/cases/{case_id}/followups/preauth")
    def preauth_followup(
        case_id: str,
        req: PreauthFollowupRequest | None = None,
    ) -> dict[str, Any]:
        due_at = req.due_at if req is not None else None
        try:
            reminder = workflow.authorize_one_time_followup(case_id=case_id, due_at=due_at)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "followup": reminder.model_dump(mode="json"),
            "case_summary": _build_case_summary(db, kb, case_id),
        }

    @app.post("/api/cases/{case_id}/followups/execute")
    def execute_followup(case_id: str) -> dict[str, Any]:
        try:
            result = workflow.execute_preauthorized_followup(case_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        payload = dict(result) if isinstance(result, dict) else {"result": result}
        payload["case_summary"] = _build_case_summary(db, kb, case_id)
        return payload

    @app.post("/api/cases/{case_id}/simulate-reply")
    def simulate_reply(case_id: str, req: SimulateReplyRequest) -> dict[str, Any]:
        if not isinstance(mail, MockGmailProvider):
            raise HTTPException(
                status_code=403,
                detail="Simulated replies are disabled in real Gmail mode.",
            )
        case = db.get_case(case_id)
        if case is None:
            raise HTTPException(status_code=404, detail=f"Case '{case_id}' not found.")

        msg = _build_simulated_reply(case, req, mail)
        try:
            result = workflow.sync_and_process_reply(
                case_id=case_id,
                message=msg,
                simulate_ai_failure=req.simulate_ai_failure,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        payload = dict(result) if isinstance(result, dict) else {"result": result}
        summary = _build_case_summary(db, kb, case_id)
        if "fallback_triggered" not in payload:
            payload["fallback_triggered"] = bool(
                payload.get("ai_fallback_triggered")
                or summary["case"].get("ai_fallback_notice")
            )
        payload["simulated_message"] = msg.model_dump(mode="json")
        payload["case_summary"] = summary
        return payload

    @app.post("/api/cases/{case_id}/milestones")
    def update_milestones(case_id: str, req: UpdateMilestonesRequest) -> dict[str, Any]:
        updates = {k: v for k, v in req.model_dump().items() if v is not None}
        if not updates:
            raise HTTPException(status_code=400, detail="No milestone fields provided.")
        try:
            workflow.update_milestones(case_id, **updates)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _build_case_summary(db, kb, case_id)

    @app.post("/api/cases/{case_id}/chargeback/prepare")
    def prepare_chargeback(case_id: str) -> dict[str, Any]:
        try:
            pack = workflow.prepare_chargeback_pack(case_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "pack": pack,
            "case_summary": _build_case_summary(db, kb, case_id),
        }

    @app.post("/api/cases/{case_id}/sync-thread")
    def sync_case_thread(
        case_id: str,
        req: SyncThreadRequest | None = None,
    ) -> dict[str, Any]:
        thread_id = req.thread_id if req is not None else None
        simulate_ai_failure = req.simulate_ai_failure if req is not None else None
        try:
            result = workflow.sync_thread(
                case_id=case_id,
                thread_id=thread_id,
                simulate_ai_failure=simulate_ai_failure,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        poller.record_manual_case_sync(result)
        payload = dict(result)
        payload["sync_status"] = poller.get_status()
        payload["case_summary"] = _build_case_summary(db, kb, case_id)
        return payload

    @app.get("/api/cases/{case_id}/chargeback/export")
    def export_chargeback_pack(
        case_id: str,
        format: str = Query(default="markdown", pattern="^(markdown|json)$"),
    ) -> Response:
        """Export the Chargeback evidence pack for bank submission without auto-escalating case status."""
        case = db.get_case(case_id)
        if case is None:
            raise HTTPException(status_code=404, detail=f"Case '{case_id}' not found.")
        evidence = db.get_evidence(case_id)
        portal = _recommend_portal_for_case(case, kb)
        pack = workflow.chargeback.build_evidence_pack(case=case, evidence=evidence, portal=portal)

        safe_id = "".join(ch for ch in case_id if ch.isalnum() or ch in ("-", "_")) or "case"
        if format == "json":
            body = json.dumps(pack, ensure_ascii=False, indent=2)
            return Response(
                content=body,
                media_type="application/json; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="chargeback-{safe_id}.json"'
                },
            )

        md_text = str(pack.get("markdown") or "")
        return Response(
            content=md_text,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="chargeback-{safe_id}.md"'
            },
        )

    @app.post("/api/cases/{case_id}/chargeback/confirm")
    def confirm_chargeback(
        case_id: str,
        req: ConfirmActionRequest | None = None,
    ) -> dict[str, Any]:
        # Fail-closed: require explicit user_confirmed=True before escalating
        confirmed = bool(req.user_confirmed) if req is not None else False
        if not confirmed:
            summary = _build_case_summary(db, kb, case_id)
            return {
                **summary,
                "escalated": False,
                "requires_confirmation": True,
                "detail": "Explicit user_confirmed=true is required to escalate to chargeback.",
            }
        try:
            workflow.confirm_chargeback_escalation(case_id, user_confirmed=True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        summary = _build_case_summary(db, kb, case_id)
        return {
            **summary,
            "escalated": True,
            "requires_confirmation": False,
        }

    # ------------------------------------------------------------------
    # Demo Seeding
    # ------------------------------------------------------------------

    @app.post("/api/demo/seed")
    def seed_demo_cases(req: DemoSeedRequest | None = None) -> dict[str, Any]:
        if not isinstance(mail, MockGmailProvider):
            raise HTTPException(
                status_code=403,
                detail="Demo seeding is disabled in real Gmail mode.",
            )
        ai_enabled = req.ai_enabled if req is not None else False
        force = req.force if req is not None else False

        existing_cases = db.list_cases()
        existing_descs = {c.user_description for c in existing_cases}
        seeded_summaries: list[dict[str, Any]] = []

        for _slug, desc in DEMO_SCENARIO_DESCRIPTIONS:
            if not force and desc in existing_descs:
                match = next(c for c in existing_cases if c.user_description == desc)
                seeded_summaries.append(_build_case_summary(db, kb, match.id))
            else:
                created = workflow.create_case_from_description(
                    description=desc,
                    ai_enabled=ai_enabled,
                )
                seeded_summaries.append(_build_case_summary(db, kb, created.id))

        return {
            "seeded_count": len(seeded_summaries),
            "cases": seeded_summaries,
        }

    return app
