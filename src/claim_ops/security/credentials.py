"""BYOK credential storage (OS keyring with safe local fallback) and secret redaction."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_SERVICE_NAME = "claim-ops"
KEYRING_API_KEY_USERNAME = "llm_api_key"

# Patterns for redacting sensitive credentials from logs and error messages.
_BEARER_PATTERN = re.compile(
    r"(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}",
    re.IGNORECASE,
)
_OPENAI_STYLE_KEY_PATTERN = re.compile(
    r"\bsk-(?:proj-|ant-|or-|live-|test-)?[A-Za-z0-9_-]{8,}\b"
)
_GOOGLE_API_KEY_PATTERN = re.compile(r"\bAIza[0-9A-Za-z_-]{10,}\b")
_KV_SECRET_PATTERN = re.compile(
    r'((?:api[_-]?key|x-api-key|authorization)["\']?\s*[:=]\s*["\']?)'
    r"(?!\[REDACTED)([A-Za-z0-9._~+/=-]{12,})",
    re.IGNORECASE,
)


def mask_key(key: str | None) -> str:
    """Return a masked representation of an API key suitable for UI display."""
    if not key:
        return ""
    cleaned = key.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "****"
    if len(cleaned) <= 12:
        return f"{cleaned[:3]}...{cleaned[-3:]}"
    return f"{cleaned[:4]}...{cleaned[-4:]}"


def redact_secrets(text: str | None) -> str:
    """Redact API keys and bearer tokens so secrets never leak into logs or UI."""
    if not text:
        return ""
    redacted = _BEARER_PATTERN.sub(r"\1[REDACTED]", text)
    redacted = _OPENAI_STYLE_KEY_PATTERN.sub("[REDACTED_API_KEY]", redacted)
    redacted = _GOOGLE_API_KEY_PATTERN.sub("[REDACTED_API_KEY]", redacted)
    redacted = _KV_SECRET_PATTERN.sub(r"\1[REDACTED]", redacted)
    return redacted


class CredentialStore:
    """Manages user-supplied LLM API keys and cloud AI consent outside the git repo.

    Uses the OS native keyring via ``keyring`` as primary storage for the secret
    API key, with an automatic fallback to ``~/.claim-ops/credentials.json`` if
    the keyring backend is unavailable.
    """

    def __init__(
        self,
        fallback_path: str | Path | None = None,
        service_name: str = DEFAULT_SERVICE_NAME,
        use_keyring: bool = True,
    ) -> None:
        self.service_name = service_name
        self.use_keyring = use_keyring
        if fallback_path is not None:
            self._fallback_path = Path(fallback_path).expanduser()
        else:
            self._fallback_path = Path.home() / ".claim-ops" / "credentials.json"

    @property
    def fallback_path(self) -> Path:
        """Path to the local fallback credentials/config file."""
        return self._fallback_path

    @staticmethod
    def mask_key(key: str | None) -> str:
        """Mask an API key for safe display."""
        return mask_key(key)

    @staticmethod
    def redact_secrets(text: str | None) -> str:
        """Redact API keys and bearer tokens from text."""
        return redact_secrets(text)

    # ------------------------------------------------------------------
    # Internal storage helpers
    # ------------------------------------------------------------------

    def _read_local_data(self) -> dict[str, Any]:
        if not self._fallback_path.exists():
            return {}
        try:
            raw = self._fallback_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_local_data(self, data: dict[str, Any]) -> None:
        self._fallback_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(data, ensure_ascii=False, indent=2)
        self._fallback_path.write_text(serialized, encoding="utf-8")
        try:
            os.chmod(self._fallback_path, 0o600)
        except OSError:
            # Windows ACLs or restricted filesystems may not support POSIX chmod.
            pass

    def _keyring_set(self, secret: str) -> bool:
        if not self.use_keyring:
            return False
        try:
            import keyring

            keyring.set_password(self.service_name, KEYRING_API_KEY_USERNAME, secret)
            return True
        except Exception:
            return False

    def _keyring_get(self) -> str | None:
        if not self.use_keyring:
            return None
        try:
            import keyring

            value = keyring.get_password(self.service_name, KEYRING_API_KEY_USERNAME)
            return value.strip() if isinstance(value, str) and value.strip() else None
        except Exception:
            return None

    def _keyring_delete(self) -> None:
        if not self.use_keyring:
            return
        try:
            import keyring

            keyring.delete_password(self.service_name, KEYRING_API_KEY_USERNAME)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public LLM credential API
    # ------------------------------------------------------------------

    def set_llm_config(
        self,
        api_key: str,
        base_url: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Store the user's LLM API key and optional base_url / model."""
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise ValueError("API key must not be empty.")

        cleaned_base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/") or DEFAULT_BASE_URL
        cleaned_model = (model or DEFAULT_MODEL).strip() or DEFAULT_MODEL

        data = self._read_local_data()
        stored_in_keyring = self._keyring_set(cleaned_key)

        data["base_url"] = cleaned_base_url
        data["model"] = cleaned_model
        if stored_in_keyring:
            # Remove any stale plaintext key from the fallback file.
            data.pop("api_key", None)
            data["key_storage"] = "keyring"
        else:
            data["api_key"] = cleaned_key
            data["key_storage"] = "file"

        self._write_local_data(data)

        return {
            "base_url": cleaned_base_url,
            "model": cleaned_model,
            "masked_key": mask_key(cleaned_key),
            "storage": data["key_storage"],
        }

    def get_llm_config(self) -> dict[str, Any] | None:
        """Retrieve the configured LLM settings, or None if no API key is stored."""
        data = self._read_local_data()
        api_key = self._keyring_get()
        storage = "keyring"

        if not api_key:
            file_key = data.get("api_key")
            if isinstance(file_key, str) and file_key.strip():
                api_key = file_key.strip()
                storage = "file"

        if not api_key:
            return None

        base_url = (
            str(data.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
            or DEFAULT_BASE_URL
        )
        model = str(data.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL

        return {
            "api_key": api_key,
            "base_url": base_url,
            "model": model,
            "masked_key": mask_key(api_key),
            "storage": storage,
        }

    def delete_llm_config(self) -> None:
        """Delete stored LLM API key and endpoint settings."""
        self._keyring_delete()
        data = self._read_local_data()
        changed = False
        for key in ("api_key", "base_url", "model", "key_storage"):
            if key in data:
                data.pop(key, None)
                changed = True
        if changed:
            self._write_local_data(data)

    def has_api_key(self) -> bool:
        """Return True if a non-empty LLM API key is currently stored."""
        return self.get_llm_config() is not None

    # ------------------------------------------------------------------
    # Cloud AI data transmission consent
    # ------------------------------------------------------------------

    def set_ai_consent(self, consented: bool) -> bool:
        """Persist whether the user has consented to cloud AI data transmission."""
        flag = bool(consented)
        data = self._read_local_data()
        data["ai_consent"] = flag
        self._write_local_data(data)
        return flag

    def has_ai_consent(self) -> bool:
        """Return True if the user has explicitly consented to cloud AI transmission."""
        data = self._read_local_data()
        return bool(data.get("ai_consent", False))
