from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from claim_ops.mail.base import MailProvider
from claim_ops.models import EmailMessage


def _default_demo_mailbox_path() -> Path:
    """Resolve the default demo_data/mock_mailbox.json path."""
    try:
        from claim_ops import config

        configured = getattr(config, "DEMO_DATA_PATH", None)
        if configured is not None:
            path = Path(configured)
            if path.is_dir():
                return path / "mock_mailbox.json"
            return path
    except Exception:
        pass
    return Path(__file__).resolve().parents[3] / "demo_data" / "mock_mailbox.json"


_TOKEN_RE = re.compile(r'\(|\)|"[^"]*"|\'[^\']*\'|\S+')


class _QueryMatcher:
    """Simple Gmail-style query evaluator supporting OR, space-separated AND,
    parentheses, quoted phrases, and optional field prefixes (from:, to:, subject:).
    """

    def __init__(self, query: str) -> None:
        self.tokens = _TOKEN_RE.findall(query.strip())
        self.pos = 0

    def matches(self, msg: EmailMessage) -> bool:
        if not self.tokens:
            return True
        self.pos = 0
        try:
            return self._parse_or(msg)
        except Exception:
            # Fallback: plain case-insensitive token substring match
            haystack = self._full_text(msg)
            return all(t.strip("\"'").lower() in haystack for t in self.tokens if t.upper() not in {"OR", "AND", "(", ")"})

    @staticmethod
    def _full_text(msg: EmailMessage) -> str:
        return f"{msg.subject}\n{msg.sender}\n{msg.to}\n{msg.body}".lower()

    def _peek(self) -> str | None:
        if self.pos < len(self.tokens):
            return self.tokens[self.pos]
        return None

    def _consume(self) -> str:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def _parse_or(self, msg: EmailMessage) -> bool:
        result = self._parse_and(msg)
        while self._peek() is not None and self._peek().upper() == "OR":
            self._consume()
            right = self._parse_and(msg)
            result = result or right
        return result

    def _parse_and(self, msg: EmailMessage) -> bool:
        terms: list[bool] = []
        while True:
            tok = self._peek()
            if tok is None or tok == ")" or tok.upper() == "OR":
                break
            if tok.upper() == "AND":
                self._consume()
                continue
            terms.append(self._parse_primary(msg))
        return all(terms) if terms else True

    def _parse_primary(self, msg: EmailMessage) -> bool:
        tok = self._peek()
        if tok is None:
            return True
        if tok == "(":
            self._consume()
            val = self._parse_or(msg)
            if self._peek() == ")":
                self._consume()
            return val
        self._consume()
        return self._match_term(tok, msg)

    def _match_term(self, raw_token: str, msg: EmailMessage) -> bool:
        negate = False
        token = raw_token
        if token.startswith("-") and len(token) > 1:
            negate = True
            token = token[1:]

        field: str | None = None
        for prefix in ("from:", "to:", "subject:"):
            if token.lower().startswith(prefix):
                field = prefix[:-1]
                token = token[len(prefix):]
                break

        if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
            token = token[1:-1]

        needle = token.lower()
        if not needle:
            return True

        if field == "from":
            matched = needle in msg.sender.lower()
        elif field == "to":
            matched = needle in msg.to.lower()
        elif field == "subject":
            matched = needle in msg.subject.lower()
        else:
            matched = needle in self._full_text(msg)

        return (not matched) if negate else matched


class MockGmailProvider(MailProvider):
    """In-memory simulated Gmail provider backed by demo_data/mock_mailbox.json."""

    def __init__(
        self,
        mailbox_path: str | Path | None = None,
        user_email: str = "demo.user@gmail.com",
    ) -> None:
        self.mailbox_path = Path(mailbox_path) if mailbox_path is not None else _default_demo_mailbox_path()
        self.user_email = user_email
        self.dataset_notice: str = ""
        self._messages: dict[str, EmailMessage] = {}
        self._simulated_replies: dict[str, dict[str, Any]] = {}
        self.sent_messages: list[EmailMessage] = []
        self._load_mailbox()

    def _load_mailbox(self) -> None:
        if not self.mailbox_path.exists():
            return
        raw_data = json.loads(self.mailbox_path.read_text(encoding="utf-8"))
        self.dataset_notice = raw_data.get("dataset_notice", "")
        self._simulated_replies = dict(raw_data.get("simulated_support_replies", {}))

        for item in raw_data.get("messages", []):
            msg = self._build_simulated_message(item)
            self._messages[msg.id] = msg

    def _build_simulated_message(self, data: dict[str, Any] | EmailMessage) -> EmailMessage:
        if isinstance(data, EmailMessage):
            msg = data.model_copy(deep=True)
        else:
            msg = EmailMessage(**data)
        msg.is_simulated = True
        msg.permalink = self.get_permalink(msg.id)
        return msg

    def get_permalink(self, message_id: str) -> str:
        return f"mock://mail/{message_id}"

    def search(self, query: str, max_results: int = 20) -> list[EmailMessage]:
        matcher = _QueryMatcher(query or "")
        matched = [msg for msg in self._messages.values() if matcher.matches(msg)]
        matched.sort(key=lambda m: m.date, reverse=True)
        return matched[:max_results]

    def get_message(self, message_id: str) -> EmailMessage | None:
        return self._messages.get(message_id)

    def get_thread(self, thread_id: str) -> list[EmailMessage]:
        thread_msgs = [msg for msg in self._messages.values() if msg.thread_id == thread_id]
        thread_msgs.sort(key=lambda m: m.date)
        return thread_msgs

    def send_email(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: str | None = None,
        attachments: list[str] | None = None,
    ) -> EmailMessage:
        msg_id = f"msg-sent-{uuid.uuid4().hex[:12]}"
        resolved_thread_id = thread_id or f"thr-sent-{uuid.uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        msg = EmailMessage(
            id=msg_id,
            thread_id=resolved_thread_id,
            sender=self.user_email,
            to=to,
            subject=subject,
            date=now_iso,
            body=body,
            labels=["SENT"],
            attachments=list(attachments or []),
            permalink=self.get_permalink(msg_id),
            is_simulated=True,
        )
        self.sent_messages.append(msg)
        self._messages[msg.id] = msg
        return msg

    def inject_simulated_reply(
        self,
        reply_key_or_message: str | EmailMessage | dict[str, Any],
        thread_id: str | None = None,
    ) -> EmailMessage:
        """Append a simulated support reply (by key from mock_mailbox.json or custom EmailMessage/dict)."""
        if isinstance(reply_key_or_message, str):
            if reply_key_or_message not in self._simulated_replies:
                available = ", ".join(sorted(self._simulated_replies.keys()))
                raise KeyError(
                    f"Unknown simulated reply key '{reply_key_or_message}'. Available keys: {available}"
                )
            msg = self._build_simulated_message(self._simulated_replies[reply_key_or_message])
        elif isinstance(reply_key_or_message, (EmailMessage, dict)):
            msg = self._build_simulated_message(reply_key_or_message)
        else:
            raise TypeError(
                "reply_key_or_message must be a reply key str, EmailMessage, or dict"
            )

        if thread_id is not None:
            msg.thread_id = thread_id

        self._messages[msg.id] = msg
        return msg

    def list_simulated_reply_keys(self) -> list[str]:
        """Return available simulated support reply template keys."""
        return list(self._simulated_replies.keys())
