"""CLI entrypoint for ClaimOps (`python -m claim_ops` / `claim-ops`)."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path
from typing import Any

from claim_ops.ai.service import AIService, DATA_TRANSMISSION_NOTICE
from claim_ops.config import DEFAULT_DB_PATH, DEMO_DB_PATH
from claim_ops.db import Database
from claim_ops.engine.workflow import DisputeWorkflow
from claim_ops.knowledge.loader import KnowledgeBase
from claim_ops.mail.gmail_provider import DEFAULT_TOKEN_PATH, GmailProvider
from claim_ops.mail.mock_provider import MockGmailProvider
from claim_ops.models import EmailMessage
from claim_ops.security.credentials import CredentialStore


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from claim_ops.web.app import create_app

    if args.real_gmail:
        mail_provider = GmailProvider(
            token_path=args.token or DEFAULT_TOKEN_PATH,
            client_secrets_path=args.credentials,
        )
        resolved_db = Path(args.db) if args.db else DEFAULT_DB_PATH
        mode_label = "Real Gmail API (OAuth)"
        if not mail_provider.is_authorized():
            print(
                "[WARN] Gmail OAuth token not found or expired. "
                "Run `python -m claim_ops auth-gmail --credentials path/to/client_secret.json` first."
            )
    else:
        mail_provider = MockGmailProvider()
        resolved_db = Path(args.db) if args.db else DEMO_DB_PATH
        mode_label = "Mock Demo Mailbox (demo_data/mock_mailbox.json)"

    app = create_app(
        db_path=resolved_db,
        mail_provider=mail_provider,
        sync_interval_seconds=args.sync_interval,
        enable_background_sync=not args.no_background_sync,
    )
    sync_label = (
        f"后台自动同步: 每 {args.sync_interval:g}s"
        if not args.no_background_sync
        else "后台自动同步: 已关闭（仅手动同步）"
    )
    print(
        f"ClaimOps Web UI starting on http://{args.host}:{args.port} "
        f"[{mode_label} | DB: {resolved_db} | {sync_label}]"
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _cmd_auth_gmail(args: argparse.Namespace) -> int:
    creds_path = Path(args.credentials).expanduser()
    if not creds_path.exists():
        print(f"[ERROR] Credentials file not found: {creds_path}", file=sys.stderr)
        return 1

    token_path = Path(args.token).expanduser() if args.token else DEFAULT_TOKEN_PATH
    provider = GmailProvider(token_path=token_path, client_secrets_path=creds_path)
    print("Starting Google OAuth 2.0 interactive authorization flow in your browser...")
    try:
        ok = provider.authorize_interactive(client_secrets_path=creds_path)
    except Exception as exc:
        print(f"[ERROR] Gmail OAuth failed: {exc}", file=sys.stderr)
        return 1

    if ok:
        print(f"[OK] Gmail OAuth succeeded. Token saved locally to: {token_path}")
        return 0
    print("[ERROR] Gmail OAuth did not complete.", file=sys.stderr)
    return 1


def _cmd_config_key(args: argparse.Namespace) -> int:
    store = CredentialStore()

    if args.delete:
        store.delete_llm_config()
        store.set_ai_consent(False)
        print("[OK] Local BYOK LLM API key and consent removed.")
        return 0

    print(DATA_TRANSMISSION_NOTICE)
    print("-" * 72)

    if args.accept_notice:
        consent = True
    else:
        answer = input("是否同意上述云端 AI 数据传输说明？[y/N]: ").strip().lower()
        consent = answer in {"y", "yes"}

    if not consent:
        store.set_ai_consent(False)
        print("未同意数据传输说明。已保持本地纯规则模式（不会外发数据）。")
        return 0

    api_key = (args.api_key or "").strip()
    if not api_key:
        # Never echo the key to terminal or logs
        api_key = getpass.getpass("请输入您的 LLM API Key (输入时不可见): ").strip()

    if not api_key:
        print("[ERROR] API key cannot be empty.", file=sys.stderr)
        return 1

    info = store.set_llm_config(
        api_key=api_key,
        base_url=args.base_url,
        model=args.model,
    )
    store.set_ai_consent(True)
    # Never print raw api_key — only masked_key!
    print(
        f"[OK] API Key 已安全保存至本地 ({info['storage']})。"
        f" 掩码: {info['masked_key']} | Base URL: {info['base_url']} | Model: {info['model']}"
    )
    return 0


def _print_intervention_table(rows: list[dict[str, Any]]) -> None:
    print("\n" + "=" * 96)
    print("人工介入次数与原因汇总表 (Human Interventions Audit Table)")
    print("=" * 96)
    header = f"{'场景':<22} | {'原因代码':<24} | {'介入原因':<18} | {'状态':<6} | {'说明'}"
    print(header)
    print("-" * 96)
    for row in rows:
        status_txt = "已处理" if row["resolved"] else "待确认"
        detail = row["detail"].replace("\n", " ")
        if len(detail) > 36:
            detail = detail[:33] + "..."
        print(
            f"{row['scenario']:<22} | {row['reason']:<24} | {row['reason_label']:<18} | {status_txt:<6} | {detail}"
        )
    print("-" * 96)
    total = len(rows)
    resolved = sum(1 for r in rows if r["resolved"])
    print(f"总计人工介入次数: {total} 次 (已确认: {resolved}, 待确认: {total - resolved})")
    print("=" * 96 + "\n")


def _cmd_demo(_args: argparse.Namespace) -> int:
    print("=" * 72)
    print("ClaimOps 端到端演示：纯规则模式 + AI 增强/降级 + 订单消歧 + 预授权催促 + 拒付证据包")
    print("=" * 72)

    db = Database(":memory:")
    kb = KnowledgeBase()
    mail = MockGmailProvider()
    cred_store = CredentialStore(use_keyring=False, fallback_path=Path(":memory_demo_unused:"))

    def _demo_ai_handler(task: str, payload: dict[str, Any]) -> dict[str, Any]:
        if task == "analyze_support_reply":
            return {
                "intent": "request_evidence",
                "summary": "客服已确认收到扣款记录，要求提供取消确认编号与发票号以便全额退款。",
                "requested_items": ["cancellation_ref", "order_id", "cancellation_date"],
                "partial_refund_amount": None,
                "recommended_next_step": "自动回查邮箱并附带取消确认号生成下一轮回复草稿。",
            }
        return {
            "subject": f"Re: Refund Request - {payload.get('case', {}).get('order_id', '')}",
            "body": (
                "Hello Support Team,\n\n"
                f"Thank you for your reply. Here are the requested details:\n"
                f"- Order/Invoice ID: {payload.get('case', {}).get('order_id')}\n"
                f"- Amount: ${payload.get('case', {}).get('amount')} USD\n"
                f"- Charge Date: {payload.get('case', {}).get('charge_date')}\n"
                f"- Cancellation Reference: {payload.get('case', {}).get('cancellation_ref')}\n"
                f"- Cancellation Date: {payload.get('case', {}).get('cancellation_date')}\n\n"
                "Please process the full refund to my original payment method.\n\nBest regards"
            ),
        }

    ai_service = AIService(cred_store=cred_store, custom_handler=_demo_ai_handler)
    workflow = DisputeWorkflow(db=db, mail=mail, kb=kb, ai_service=ai_service)

    audit_rows: list[dict[str, Any]] = []
    seen_intervention_ids: set[str] = set()

    def _collect_interventions(scenario_name: str, case_id: str) -> None:
        for inv in db.list_interventions(case_id):
            if inv.id in seen_intervention_ids:
                continue
            seen_intervention_ids.add(inv.id)
            audit_rows.append(
                {
                    "scenario": scenario_name,
                    "reason": inv.reason.value,
                    "reason_label": inv.reason_label,
                    "resolved": inv.resolved,
                    "detail": inv.detail,
                }
            )

    # ------------------------------------------------------------------
    # Scenario 1: Rule-Only Mode (Claude / Stripe) + Preauth Follow-up
    # ------------------------------------------------------------------
    print("\n[1/5] 纯规则模式：Claude Pro (Stripe) 取消后仍扣费 + 一次性预授权催促")
    c1 = workflow.create_case_from_description(
        "我 10 月 10 日已经取消了 Claude Pro 订阅，但 10 月 15 日还是通过 Stripe 扣了我 $20.00，请帮我申请全额退款",
        ai_enabled=False,
    )
    print(f"  - 创建案件: {c1.id} | 渠道={c1.channel.value} | 订单={c1.order_id} | 金额=${c1.amount}")
    d1 = workflow.prepare_initial_draft(c1.id)
    print(f"  - 初始草稿生成: by={d1.generated_by} | fact_check={d1.fact_check.passed} | 收件人={d1.recipient}")
    send1 = workflow.confirm_and_send_draft(c1.id, d1.id, user_confirmed=True)
    print(f"  - 首次发信确认并发送: sent={send1.get('sent', True)}")

    # Pre-authorized one-time follow-up (execute twice to prove strictly once!)
    workflow.authorize_one_time_followup(c1.id)
    fu1 = workflow.execute_preauthorized_followup(c1.id)
    fu2 = workflow.execute_preauthorized_followup(c1.id)
    print(f"  - 一次性预授权催促: 第1次执行 sent={fu1.get('sent')} | 第2次重复执行 sent={fu2.get('sent')} (幂等拦截)")

    # Support requests evidence -> auto back-search + fact-checked draft
    reply_req = mail.inject_simulated_reply("claude_request_evidence", thread_id=c1.primary_thread_id)
    res_req = workflow.sync_and_process_reply(c1.id, reply_req)
    print(f"  - 同步客服索要材料回复: intent={res_req.get('intent')} | 新草稿已生成={bool(res_req.get('draft'))}")
    if res_req.get("draft"):
        draft_obj = res_req["draft"]
        draft_id = draft_obj["id"] if isinstance(draft_obj, dict) else draft_obj.id
        workflow.confirm_and_send_draft(c1.id, draft_id, user_confirmed=True)

    # Support promises refund -> milestone refund_approved updated
    reply_ok = mail.inject_simulated_reply("claude_promise_refund", thread_id=c1.primary_thread_id)
    workflow.sync_and_process_reply(c1.id, reply_ok)
    c1_done = workflow.update_milestones(c1.id, refund_settled="settled")
    print(
        f"  - 三段里程碑: 取消续费={c1_done.milestones.renewal_canceled} | "
        f"退款获批={c1_done.milestones.refund_approved} | 实际到账={c1_done.milestones.refund_settled}"
    )
    _collect_interventions("1.Claude/Stripe(规则)", c1.id)

    # ------------------------------------------------------------------
    # Scenario 2: Rule-Only Mode (Notion / Google Play >48h)
    # ------------------------------------------------------------------
    print("\n[2/5] 纯规则模式：Notion Plus (Google Play 超 48h 扣费)")
    c2 = workflow.create_case_from_description(
        "我的 Notion Plus 在 Google Play 上 10 月 12 日就取消了，但 10 月 18 日依然被扣了 $10.00，请帮我申诉退款",
        ai_enabled=False,
    )
    d2 = workflow.prepare_initial_draft(c2.id)
    workflow.confirm_and_send_draft(c2.id, d2.id, user_confirmed=True)
    gp_reply = mail.inject_simulated_reply("notion_gp_request_evidence", thread_id=c2.primary_thread_id)
    res_gp = workflow.sync_and_process_reply(c2.id, gp_reply)
    print(
        f"  - Google Play 案件: 订单={c2.order_id} | 收件人={d2.recipient} | "
        f"客服意图={res_gp.get('intent')}"
    )
    _collect_interventions("2.Notion/GP(规则)", c2.id)

    # ------------------------------------------------------------------
    # Scenario 3: AI-Enabled Mode + AI Failure Automatic Fallback
    # ------------------------------------------------------------------
    print("\n[3/5] AI 增强模式 + AI 调用失败自动降级回退规则引擎")
    c3 = workflow.create_case_from_description(
        "我 10 月 10 日已经取消了 Claude Pro 订阅，但 10 月 15 日还是通过 Stripe 扣了我 $20.00，请帮我申请全额退款",
        ai_enabled=True,
    )
    d3 = workflow.prepare_initial_draft(c3.id)
    workflow.confirm_and_send_draft(c3.id, d3.id, user_confirmed=True)
    ai_reply_ok = EmailMessage(
        id="msg-demo-ai-ok-01",
        thread_id=c3.primary_thread_id or "thr-ai-01",
        sender="Anthropic Support <support@anthropic.com>",
        to="demo.user@gmail.com",
        subject="Re: Refund Request - Claude Pro",
        date="2026-10-16T16:00:00Z",
        body="Could you please share your cancellation confirmation reference and Stripe invoice number?",
        permalink="mock://mail/msg-demo-ai-ok-01",
        is_simulated=True,
    )
    res_ai_ok = workflow.sync_and_process_reply(c3.id, ai_reply_ok)
    print(f"  - AI 正常模式: intent={res_ai_ok.get('intent')} | fallback={res_ai_ok.get('fallback_triggered', False)}")

    ai_reply_fail = EmailMessage(
        id="msg-demo-ai-fail-02",
        thread_id=c3.primary_thread_id or "thr-ai-01",
        sender="Anthropic Support <support@anthropic.com>",
        to="demo.user@gmail.com",
        subject="Re: Refund Request - Claude Pro",
        date="2026-10-16T18:00:00Z",
        body="Please confirm your cancellation reference and invoice ID once more so we can finalize.",
        permalink="mock://mail/msg-demo-ai-fail-02",
        is_simulated=True,
    )
    res_ai_fail = workflow.sync_and_process_reply(
        c3.id,
        ai_reply_fail,
        simulate_ai_failure="timeout",
    )
    c3_refreshed = db.get_case(c3.id)
    fallback_hit = bool(
        res_ai_fail.get("fallback_triggered")
        or res_ai_fail.get("ai_fallback_triggered")
        or (c3_refreshed and c3_refreshed.ai_fallback_notice)
    )
    print(
        f"  - AI 超时自动降级: fallback={fallback_hit} | "
        f"降级提示={c3_refreshed.ai_fallback_notice if c3_refreshed else ''}"
    )
    _collect_interventions("3.Claude(AI+降级)", c3.id)

    # ------------------------------------------------------------------
    # Scenario 4: Ambiguous Order Disambiguation (Cursor)
    # ------------------------------------------------------------------
    print("\n[4/5] 歧义订单消歧门禁：Cursor 两笔 $20 扣款")
    c4 = workflow.create_case_from_description(
        "Cursor 最近通过 Stripe 扣了我 $20.00，我怀疑是重复扣费，请帮我核实并退款",
        ai_enabled=False,
    )
    cands = db.get_candidates(c4.id)
    print(f"  - 案件状态: {c4.status.value} | 候选订单数: {len(cands)} (确认前禁止对外发信)")
    if cands:
        c4_confirmed = workflow.confirm_candidate_order(c4.id, cands[0].id)
        print(f"  - 用户确认候选订单 {cands[0].order_id} -> 状态更新为: {c4_confirmed.status.value}")
    _collect_interventions("4.Cursor(歧义消歧)", c4.id)

    # ------------------------------------------------------------------
    # Scenario 5: Chargeback Evidence Pack & User Confirmation
    # ------------------------------------------------------------------
    print("\n[5/5] 发卡行拒付（Chargeback）证据包生成与人工确认")
    pack = workflow.prepare_chargeback_pack(c4.id)
    print(f"  - Chargeback 证据包已生成: keys={list(pack.keys())[:6]}")
    c4_cb = workflow.confirm_chargeback_escalation(c4.id, user_confirmed=True)
    print(f"  - 用户确认升级拒付 -> 状态更新为: {c4_cb.status.value}")
    _collect_interventions("5.Chargeback升级", c4.id)

    _print_intervention_table(audit_rows)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claim-ops",
        description="ClaimOps — AI Subscription Dispute Assistant (Gmail + Google Play + Stripe)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # serve
    p_serve = sub.add_parser("serve", help="Start the local ClaimOps FastAPI Web UI server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    p_serve.add_argument("--db", default=None, help="Optional SQLite database path")
    p_serve.add_argument(
        "--real-gmail",
        action="store_true",
        help="Use real GmailProvider (OAuth) instead of MockGmailProvider",
    )
    p_serve.add_argument("--credentials", default=None, help="Path to Google OAuth client_secret.json")
    p_serve.add_argument("--token", default=None, help="Path to local Gmail OAuth token.json")
    p_serve.add_argument(
        "--sync-interval",
        type=float,
        default=60.0,
        help="Background thread-sync interval in seconds (default: 60)",
    )
    p_serve.add_argument(
        "--no-background-sync",
        action="store_true",
        help="Disable background thread polling (manual sync only)",
    )
    p_serve.set_defaults(func=_cmd_serve)

    # demo
    p_demo = sub.add_parser(
        "demo",
        help="Run end-to-end scripted demonstration (Rule-Only, AI+Fallback, Ambiguous Order, Preauth, Chargeback)",
    )
    p_demo.set_defaults(func=_cmd_demo)

    # auth-gmail
    p_auth = sub.add_parser("auth-gmail", help="Run real Gmail OAuth interactive authorization flow")
    p_auth.add_argument(
        "--credentials",
        required=True,
        help="Path to Google Cloud OAuth client_secret.json",
    )
    p_auth.add_argument(
        "--token",
        default=None,
        help=f"Optional path to save OAuth token (default: {DEFAULT_TOKEN_PATH})",
    )
    p_auth.set_defaults(func=_cmd_auth_gmail)

    # config-key
    p_key = sub.add_parser("config-key", help="Configure or delete local BYOK LLM API key")
    p_key.add_argument("--api-key", default=None, help="LLM API key (omit for hidden interactive prompt)")
    p_key.add_argument("--base-url", default=None, help="OpenAI-compatible base URL")
    p_key.add_argument("--model", default=None, help="Model name (e.g., gpt-4o-mini)")
    p_key.add_argument("--delete", action="store_true", help="Delete stored local API key")
    p_key.add_argument(
        "--accept-notice",
        action="store_true",
        help="Acknowledge DATA_TRANSMISSION_NOTICE non-interactively",
    )
    p_key.set_defaults(func=_cmd_config_key)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
