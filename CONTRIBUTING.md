# Contributing to ClaimOps

Thank you for your interest in contributing to **ClaimOps**! Contributions of all kinds—bug fixes, new merchant/channel rules, email parser improvements, tests, and documentation—are welcome.

## Development Setup

```bash
git clone https://github.com/maodiehaqi/claim-ops.git
cd claim-ops
python -m venv .venv
# Windows (PowerShell): .\.venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```

## Ways to Contribute

1. **Add or update merchant/channel policies (`knowledge_base/*.json`)**
   - `knowledge_base/official_rules.json`: Add official refund portals and policy URLs with `verified_at` (`YYYY-MM-DD`).
   - `knowledge_base/reply_playbooks.json`: Refine support reply intent playbooks and human-confirmation triggers.
   - `knowledge_base/cases_library.json`: Add anonymized or officially referenced cases (always label `source_type` accurately; never include real personal data).
2. **Improve email/invoice parsing (`src/claim_ops/engine/extractor.py`)**
   - Add anonymized test fixtures in `tests/` alongside any parser fix.
3. **Add new payment channels or mail providers**
   - Follow the interfaces in `src/claim_ops/mail/base.py` and `docs/INTERFACE_CONTRACT.md`.

## Pull Request Guidelines

- Keep all automated tests offline and deterministic (`pytest -v` must pass without real Gmail credentials or external API keys).
- Never commit personal emails, SQLite databases (`data/*.db`), OAuth credentials (`client_secret.json`, `token.json`), or API keys.
- Preserve fail-closed human-confirmation boundaries for outbound email dispatch and chargeback escalation.
