from claim_ops.mail.base import MailProvider
from claim_ops.mail.gmail_provider import GMAIL_SCOPES, GmailProvider
from claim_ops.mail.mock_provider import MockGmailProvider

__all__ = [
    "MailProvider",
    "MockGmailProvider",
    "GmailProvider",
    "GMAIL_SCOPES",
]
