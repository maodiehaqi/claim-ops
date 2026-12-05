# Security & Privacy Policy

## Local-First Privacy Model

ClaimOps is designed to run locally on the user's machine:

- **Credentials**: BYOK LLM API keys are stored in the OS keyring (`keyring`) when available, with a local user-only fallback (`~/.claim-ops/credentials.json`). Gmail OAuth tokens are stored locally (`~/.claim-ops/gmail_token.json`).
- **Rule-Only Mode**: When no LLM API key is configured, ClaimOps sends zero email content or case data to third-party AI providers.
- **Fail-Closed Outbound Safety**: First-time outbound emails, recipient changes, sensitive material attachments, and chargeback escalations require explicit user confirmation.

## Reporting a Vulnerability

If you discover a security vulnerability (such as credential leakage, confirmation-gate bypass, or unsafe outbound dispatch), please **do not** open a public issue with exploit details.

Instead, please report it via GitHub Security Advisories on this repository (Security → Advisories → Report a vulnerability) or contact the maintainer privately. Please include steps to reproduce and the affected version/commit.
