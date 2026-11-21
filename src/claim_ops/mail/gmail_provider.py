from __future__ import annotations

import base64
import html
import mimetypes
import re
from datetime import datetime, timezone
from email.message import EmailMessage as MimeEmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from claim_ops.mail.base import MailProvider
from claim_ops.models import EmailMessage

GMAIL_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]

DEFAULT_TOKEN_PATH: Path = Path.home() / ".claim-ops" / "gmail_token.json"

_GOOGLE_INSTALL_HINT = (
    "Google Gmail API dependencies are not installed. "
    "Install them with:\n"
    "  pip install google-auth google-auth-oauthlib google-api-python-client"
)

try:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2.credentials import Credentials as GoogleCredentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build as google_api_build
    from googleapiclient.errors import HttpError as GoogleHttpError

    _GOOGLE_LIBS_AVAILABLE = True
except ImportError:  # pragma: no cover - optional runtime dependency guard
    GoogleAuthRequest = None  # type: ignore[assignment]
    GoogleCredentials = None  # type: ignore[assignment]
    InstalledAppFlow = None  # type: ignore[assignment]
    google_api_build = None  # type: ignore[assignment]
    GoogleHttpError = Exception  # type: ignore[assignment,misc]
    _GOOGLE_LIBS_AVAILABLE = False


def _ensure_google_libs() -> None:
    if not _GOOGLE_LIBS_AVAILABLE:
        raise ImportError(_GOOGLE_INSTALL_HINT)


def _decode_base64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
    return raw_bytes.decode("utf-8", errors="replace")


def _html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", raw_html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _parse_iso_date(date_header: str, internal_date_ms: str | None = None) -> str:
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass
    if internal_date_ms:
        try:
            ts = int(internal_date_ms) / 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            pass
    return date_header or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GmailProvider(MailProvider):
    """Real Gmail provider using Google OAuth 2.0 InstalledAppFlow and Gmail API v1."""

    def __init__(
        self,
        token_path: str | Path | None = None,
        client_secrets_path: str | Path | None = None,
        scopes: list[str] | None = None,
        service: Any = None,
    ) -> None:
        self.token_path = Path(token_path) if token_path is not None else DEFAULT_TOKEN_PATH
        self.client_secrets_path = Path(client_secrets_path) if client_secrets_path is not None else None
        self.scopes = list(scopes) if scopes is not None else list(GMAIL_SCOPES)
        self._creds: Any = None
        self._service: Any = service
        self._injected_service: bool = service is not None

    def get_permalink(self, message_id: str) -> str:
        return f"https://mail.google.com/mail/u/0/#all/{message_id}"

    def _load_credentials(self) -> Any:
        if not _GOOGLE_LIBS_AVAILABLE:
            return None
        if not self.token_path.exists():
            return None
        try:
            creds = GoogleCredentials.from_authorized_user_file(str(self.token_path), self.scopes)
        except Exception:
            return None
        return creds

    def _save_credentials(self, creds: Any) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")

    def is_authorized(self) -> bool:
        """Return True if a valid or refreshable local OAuth token is available."""
        if not _GOOGLE_LIBS_AVAILABLE:
            return False
        creds = self._creds or self._load_credentials()
        if creds is None:
            return False
        if creds.valid:
            self._creds = creds
            return True
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(GoogleAuthRequest())
                self._save_credentials(creds)
                self._creds = creds
                return True
            except Exception:
                return False
        return False

    def authorize_interactive(
        self,
        client_secrets_path: str | Path | None = None,
        port: int = 0,
    ) -> bool:
        """Run local browser OAuth flow and save token to ~/.claim-ops/gmail_token.json."""
        _ensure_google_libs()
        secrets_path = Path(client_secrets_path) if client_secrets_path is not None else self.client_secrets_path
        if secrets_path is None:
            raise ValueError("client_secrets_path is required for interactive Gmail OAuth authorization.")
        if not secrets_path.exists():
            raise FileNotFoundError(f"Google OAuth client secrets file not found: {secrets_path}")

        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), self.scopes)
        creds = flow.run_local_server(port=port)
        self._save_credentials(creds)
        self._creds = creds
        self._service = None
        return True

    def _get_service(self) -> Any:
        if self._injected_service and self._service is not None:
            return self._service
        _ensure_google_libs()
        if self._service is not None and self._creds is not None and self._creds.valid:
            return self._service

        if not self.is_authorized():
            raise RuntimeError(
                f"Gmail OAuth token not found or invalid at {self.token_path}. "
                "Call authorize_interactive(client_secrets_path) first."
            )

        self._service = google_api_build("gmail", "v1", credentials=self._creds, cache_discovery=False)
        return self._service

    def _parse_gmail_message(self, raw: dict[str, Any]) -> EmailMessage:
        msg_id = str(raw.get("id", ""))
        thread_id = str(raw.get("threadId", ""))
        labels = list(raw.get("labelIds", []))
        payload = raw.get("payload", {}) or {}

        headers_map: dict[str, str] = {}
        for header in payload.get("headers", []):
            name = str(header.get("name", "")).lower()
            if name and name not in headers_map:
                headers_map[name] = str(header.get("value", ""))

        sender = headers_map.get("from", "")
        to = headers_map.get("to", "")
        subject = headers_map.get("subject", "")
        date_iso = _parse_iso_date(headers_map.get("date", ""), raw.get("internalDate"))

        plain_parts: list[str] = []
        html_parts: list[str] = []
        attachments: list[str] = []

        def _walk_part(part: dict[str, Any]) -> None:
            filename = str(part.get("filename", "") or "").strip()
            if filename:
                attachments.append(filename)

            mime_type = str(part.get("mimeType", "")).lower()
            body_info = part.get("body", {}) or {}
            data = body_info.get("data")

            if data and not filename:
                decoded = _decode_base64url(data)
                if mime_type == "text/plain":
                    plain_parts.append(decoded)
                elif mime_type == "text/html":
                    html_parts.append(decoded)

            for child in part.get("parts", []) or []:
                _walk_part(child)

        _walk_part(payload)

        if plain_parts:
            body_text = "\n".join(p.strip() for p in plain_parts if p.strip()).strip()
        elif html_parts:
            body_text = "\n".join(_html_to_text(h) for h in html_parts if h.strip()).strip()
        else:
            body_text = str(raw.get("snippet", "") or "").strip()

        return EmailMessage(
            id=msg_id,
            thread_id=thread_id,
            sender=sender,
            to=to,
            subject=subject,
            date=date_iso,
            body=body_text,
            labels=labels,
            attachments=attachments,
            permalink=self.get_permalink(msg_id),
            is_simulated=False,
        )

    def search(self, query: str, max_results: int = 20) -> list[EmailMessage]:
        service = self._get_service()
        response = (
            service.users()
            .messages()
            .list(userId="me", q=query, maxResults=max_results)
            .execute()
        )
        items = response.get("messages", []) or []
        results: list[EmailMessage] = []
        for item in items[:max_results]:
            msg = self.get_message(item["id"])
            if msg is not None:
                results.append(msg)
        return results

    def get_message(self, message_id: str) -> EmailMessage | None:
        service = self._get_service()
        try:
            raw = (
                service.users()
                .messages()
                .get(userId="me", id=message_id, format="full")
                .execute()
            )
        except GoogleHttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status == 404:
                return None
            raise
        return self._parse_gmail_message(raw)

    def get_thread(self, thread_id: str) -> list[EmailMessage]:
        service = self._get_service()
        try:
            raw_thread = (
                service.users()
                .threads()
                .get(userId="me", id=thread_id, format="full")
                .execute()
            )
        except GoogleHttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status == 404:
                return []
            raise

        messages = [self._parse_gmail_message(m) for m in raw_thread.get("messages", []) or []]
        messages.sort(key=lambda m: m.date)
        return messages

    def send_email(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: str | None = None,
        attachments: list[str] | None = None,
    ) -> EmailMessage:
        service = self._get_service()

        mime_msg = MimeEmailMessage()
        mime_msg["To"] = to
        mime_msg["Subject"] = subject
        mime_msg.set_content(body)

        attached_names: list[str] = []
        for attachment in attachments or []:
            att_path = Path(attachment)
            if att_path.is_file():
                ctype, encoding = mimetypes.guess_type(str(att_path))
                if ctype is None or encoding is not None:
                    ctype = "application/octet-stream"
                maintype, subtype = ctype.split("/", 1)
                mime_msg.add_attachment(
                    att_path.read_bytes(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=att_path.name,
                )
                attached_names.append(att_path.name)

        encoded_raw = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")
        send_body: dict[str, Any] = {"raw": encoded_raw}
        if thread_id:
            send_body["threadId"] = thread_id

        sent = service.users().messages().send(userId="me", body=send_body).execute()
        sent_id = str(sent.get("id", ""))
        sent_thread_id = str(sent.get("threadId", thread_id or ""))

        fetched = self.get_message(sent_id) if sent_id else None
        if fetched is not None:
            return fetched

        return EmailMessage(
            id=sent_id,
            thread_id=sent_thread_id,
            sender="me",
            to=to,
            subject=subject,
            date=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            body=body,
            labels=["SENT"],
            attachments=attached_names,
            permalink=self.get_permalink(sent_id),
            is_simulated=False,
        )
