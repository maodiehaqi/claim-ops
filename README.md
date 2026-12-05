# ClaimOps — Local-First AI Subscription Dispute Assistant

**English** | [简体中文](README_zh.md)

> A local-first personal toolkit for managing unwanted subscription renewals, duplicate charges, and billing disputes across **Gmail (OAuth 2.0)**, **Google Play**, and **Stripe multi-merchant billing** (Claude, Cursor, Notion, OpenAI, Duolingo, and more). Powered by a **Hybrid Rule + Optional BYOK AI Engine** with strict human-in-the-loop safety gates.

[![CI](https://github.com/maodiehaqi/claim-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/maodiehaqi/claim-ops/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## Why ClaimOps?

Dealing with unwanted auto-renewals, duplicate charges, or post-cancellation billing is tedious: digging through Gmail for receipts and cancellation confirmations, finding the right refund portal, fact-checking invoice IDs, chasing slow support threads, and preparing bank chargeback packs when merchants stall.

ClaimOps automates the repetitive evidence gathering and drafting **locally on your machine**, while keeping every high-stakes action behind explicit human confirmation.

### Key Features

- **Multi-Channel & Multi-Merchant Routing**
  - **Google Play**: Extracts `GPA.xxxx-xxxx-xxxx-xxxxx` order IDs and routes disputes based on charge timing (within 48h vs. overdue) to Google Play's refund portal or developer support.
  - **Stripe Multi-Merchant Detection**: Separates the Stripe payment rail from the actual merchant (e.g., **Claude / Anthropic**, **Cursor / Anysphere**, **Notion**, **OpenAI**, **Duolingo**), extracts `INV-...` invoice/receipt IDs, and links official refund policies with verification dates.
- **Hybrid Architecture (Zero-Key Rule Mode + Optional BYOK AI)**
  - **Works out of the box with no API key**: Deterministic rules handle receipt/cancellation extraction, ambiguous-order blocking, evidence timelines, official portal matching, bilingual templates, `FactChecker` verification, and follow-up scheduling.
  - **Optional BYOK AI enhancement**: Plug in any OpenAI-compatible API key for semantic support-reply classification and context-aware drafting, with automatic fallback to rule mode (`ai_fallback_notice`) on key/network/timeout failures.
- **Verifiable Evidence Chain & Anti-Hallucination FactChecker**
  - Every evidence item links directly back to the original Gmail permalink (`https://mail.google.com/mail/u/0/#all/<message_id>`).
  - Outbound drafts are validated by `FactChecker` against extracted amounts, dates, order/invoice IDs, and cancellation references so the AI cannot fabricate numbers.
- **Fail-Closed Safety & Atomic Idempotency**
  - First outbound contact, recipient changes, sensitive attachments, partial-refund offers, and bank chargeback escalations require explicit user confirmation.
  - Atomic persistent send reservations prevent duplicate sends under concurrency or uncertain network timeouts; duplicate synced replies are deduplicated by `message_id`.
- **Three Independent Milestones**
  - Tracks `renewal_canceled`, `refund_approved`, and `refund_settled` separately so you never lose track of a promised refund that hasn't actually settled.

---

## Quick Start

### Requirements

- **Python 3.10+** (Windows / macOS / Linux)

### 1. Install

```bash
git clone https://github.com/maodiehaqi/claim-ops.git
cd claim-ops
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -e ".[dev]"
```

### 2. Try the Offline Demo (No Gmail or API Key Required)

Run the built-in end-to-end demo using anonymized mock emails (`demo_data/mock_mailbox.json`):

```bash
python -m claim_ops demo
```

### 3. Launch the Local Web Console

- **Demo Mode (default — uses mock mailbox & isolated `data/claim_ops_demo.db`, never sends real emails)**:
  ```bash
  python -m claim_ops serve
  ```
- **Real Gmail Mode (uses isolated `data/claim_ops.db` and disables all mock/demo endpoints)**:
  ```bash
  python -m claim_ops serve --real-gmail
  ```

Open `http://127.0.0.1:8000` in your browser. Optional flags: `--sync-interval 60`, `--no-background-sync`, `--host 127.0.0.1`, `--port 8000`.

---

## Connecting Real Gmail (OAuth 2.0)

1. In [Google Cloud Console](https://console.cloud.google.com/), enable **Gmail API**, configure an **External** OAuth consent screen (add yourself under **Test users**, scopes `gmail.readonly` and optionally `gmail.send`), and create a **Desktop app** OAuth client ID.
2. Download the JSON as `client_secret.json` outside this repo (never commit it to Git).
3. Authenticate locally and launch real mode:
   ```bash
   python -m claim_ops auth-gmail --credentials /path/to/client_secret.json
   python -m claim_ops serve --real-gmail
   ```

Tokens are stored locally at `~/.claim-ops/gmail_token.json`.

### Local Data Storage & Privacy

- Local SQLite databases (`data/claim_ops.db` in real mode; `data/claim_ops_demo.db` in demo mode) store case states, extracted structured billing/cancellation fields, linked email metadata (`email_id`, `thread_id`, sender, subject, date, Gmail permalink) with a short text `snippet`, drafts, reminders, and audit events. ClaimOps does not mirror your entire Gmail inbox.
- All `data/`, `*.db`, `client_secret.json`, and token files are ignored by `.gitignore`. In Rule-Only Mode, zero email snippets or case records leave your machine.

---

## Hybrid Rule / BYOK AI Mode

| Capability | Rule-Only Mode (No API Key) | BYOK AI Mode |
| --- | --- | --- |
| Receipt / cancellation extraction | ✅ Deterministic parser | ✅ Same (facts always anchored to source emails) |
| Ambiguous order blocking & disambiguation | ✅ Full support | ✅ Full support |
| Official policy & portal routing | ✅ Local JSON knowledge base | ✅ Local JSON knowledge base |
| Outbound & follow-up drafting | ✅ Structured EN/ZH templates | ✅ Context-aware AI drafting |
| Support reply classification + auto evidence lookup | ✅ Keyword rules + auto lookup | ✅ Semantic classification + auto lookup |
| `FactChecker` verification | ✅ Strict amount/date/ID check | ✅ Strict anti-hallucination check |
| API error / timeout handling | — | ✅ Seamless fallback with `ai_fallback_notice` |

Configure or remove a BYOK key via the Web UI (`AI Config`) or CLI (input is masked and stored via OS `keyring`):

```bash
python -m claim_ops config-key --base-url https://api.openai.com/v1 --model gpt-4o-mini
python -m claim_ops config-key --delete
```

---

## Human-in-the-Loop Safety Gates

| Gate (`InterventionReason`) | Trigger | System Behavior |
| --- | --- | --- |
| `order_disambiguation` | Multiple similar charges found | Pauses in `NEEDS_DISAMBIGUATION` and blocks drafting until you pick the exact charge |
| `first_outbound_contact` | First email to a merchant | Shows recipient, subject, body, attachments, and FactCheck report; requires explicit approval |
| `recipient_change` | Support redirects to another contact/channel | Pauses and asks for confirmation before emailing a new recipient |
| `sensitive_material` | Card last-4, full statements, or ID requested | Marked `is_sensitive=True`; never attached automatically |
| `partial_refund_decision` | Merchant offers partial refund / credit | Enters `AWAITING_USER_DECISION` for accept vs. counter |
| `preauth_followup` | Optional one-time polite follow-up | Requires explicit opt-in; locked by idempotency key after 1 send |
| `chargeback_escalation` | Merchant refuses or ghosts | Generates Markdown/JSON chargeback evidence pack; never escalates without explicit confirmation |

---

## Testing & Verification

Run the full offline deterministic acceptance suite (17 tests covering Gmail provider structure, rule mode, AI fallback, disambiguation, concurrency idempotency, crash recovery, fail-closed web gates, background polling, and chargeback export):

```bash
pytest -v
```

---

## Knowledge Base & Contributing

Official channel policies, reply playbooks, and anonymized reference cases live in `knowledge_base/*.json`. See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) for guidelines on adding new merchants, improving parsers, or reporting security issues.

---

## Disclaimer

ClaimOps is an open-source personal productivity tool for organizing billing evidence and drafting consumer support correspondence. It does **not** provide legal advice, financial advice, or automated legal representation. Always review all generated drafts and chargeback packs before submission.

## License

Released under the [MIT License](LICENSE).
