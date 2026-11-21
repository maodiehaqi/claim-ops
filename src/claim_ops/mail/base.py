from __future__ import annotations

from abc import ABC, abstractmethod

from claim_ops.models import EmailMessage


class MailProvider(ABC):
    """Abstract interface for mail providers (real Gmail OAuth or local Mock)."""

    @abstractmethod
    def search(self, query: str, max_results: int = 20) -> list[EmailMessage]:
        """Search messages matching a query string."""

    @abstractmethod
    def get_message(self, message_id: str) -> EmailMessage | None:
        """Fetch a single email message by ID, or None if not found."""

    @abstractmethod
    def get_thread(self, thread_id: str) -> list[EmailMessage]:
        """Fetch all messages belonging to a thread in chronological order."""

    @abstractmethod
    def send_email(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: str | None = None,
        attachments: list[str] | None = None,
    ) -> EmailMessage:
        """Send an email (optionally within an existing thread) and return the sent message."""

    @abstractmethod
    def get_permalink(self, message_id: str) -> str:
        """Return a stable permalink URL for the given message ID."""
