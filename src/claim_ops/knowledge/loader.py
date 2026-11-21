from __future__ import annotations

import json
import re
from enum import Enum
from pathlib import Path
from typing import Any

from claim_ops.models import SupportIntent


def _default_kb_dir() -> Path:
    repo_candidate = Path(__file__).resolve().parents[3] / "knowledge_base"
    if repo_candidate.is_dir():
        return repo_candidate
    cwd_candidate = Path.cwd() / "knowledge_base"
    if cwd_candidate.is_dir():
        return cwd_candidate
    return repo_candidate


class KnowledgeBase:
    """Loads official rules, reply playbooks, and reference cases from knowledge_base/."""

    def __init__(self, kb_dir: str | Path | None = None) -> None:
        self.kb_dir = Path(kb_dir) if kb_dir is not None else _default_kb_dir()
        self._official_rules: dict[str, Any] = self._load_json("official_rules.json")
        self._reply_playbooks: dict[str, Any] = self._load_json("reply_playbooks.json")
        self._cases_library: dict[str, Any] = self._load_json("cases_library.json")
        self._alias_index: list[tuple[str, str, re.Pattern[str]]] = self._build_alias_index()

    def _load_json(self, filename: str) -> dict[str, Any]:
        path = self.kb_dir / filename
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in {path}")
        return data

    def _build_alias_index(self) -> list[tuple[str, str, re.Pattern[str]]]:
        entries: list[tuple[str, str]] = []
        merchants = self._official_rules.get("merchants", {})
        for merchant_key, merchant_dict in merchants.items():
            candidates: set[str] = {merchant_key.replace("_", " ")}
            display_name = merchant_dict.get("display_name")
            if isinstance(display_name, str) and display_name.strip():
                candidates.add(display_name.strip())
            for alias in merchant_dict.get("aliases", []):
                if isinstance(alias, str) and alias.strip():
                    candidates.add(alias.strip())
            for term in candidates:
                entries.append((term.lower(), merchant_key))

        # Prefer longer, more specific aliases first.
        entries.sort(key=lambda item: len(item[0]), reverse=True)
        compiled: list[tuple[str, str, re.Pattern[str]]] = []
        for term, merchant_key in entries:
            pattern = re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", re.IGNORECASE)
            compiled.append((term, merchant_key, pattern))
        return compiled

    def resolve_merchant(self, text: str) -> tuple[str | None, dict[str, Any] | None]:
        """Match merchant aliases (case-insensitive) and return (merchant_key, merchant_dict)."""
        if not text:
            return None, None
        merchants = self._official_rules.get("merchants", {})
        for _term, merchant_key, pattern in self._alias_index:
            if pattern.search(text):
                merchant_dict = merchants.get(merchant_key)
                if merchant_dict is not None:
                    return merchant_key, dict(merchant_dict)
        return None, None

    def get_merchant(self, merchant_key: str) -> dict[str, Any] | None:
        if not merchant_key:
            return None
        merchant = self._official_rules.get("merchants", {}).get(merchant_key)
        return dict(merchant) if isinstance(merchant, dict) else None

    def get_channel_rules(self, channel: str | Enum) -> dict[str, Any]:
        channel_key = channel.value if isinstance(channel, Enum) else str(channel)
        channel_data = self._official_rules.get("channels", {}).get(channel_key.lower())
        return dict(channel_data) if isinstance(channel_data, dict) else {}

    def get_official_rules(self) -> dict[str, Any]:
        return self._official_rules

    def get_playbooks(self) -> dict[str, Any]:
        return self._reply_playbooks

    def get_playbook(self, intent: SupportIntent | str) -> dict[str, Any]:
        intent_key = intent.value if isinstance(intent, Enum) else str(intent)
        playbooks = self._reply_playbooks.get("playbooks", {})
        if intent_key in playbooks and isinstance(playbooks[intent_key], dict):
            return dict(playbooks[intent_key])
        if intent_key == SupportIntent.OTHER.value:
            return {
                "label": "其他客服回复",
                "description": "客服回复未归类到常见标准意图，建议结合原始邮件人工核对。",
                "auto_action": "manual_review",
                "requires_user_confirmation": True,
                "confirmation_trigger": "非标准客服回复，发送后续回复前建议由用户确认。",
                "recommended_next_step": "查看客服回复原文，确认是否需要补充材料或直接沟通。",
                "verified_at": self._reply_playbooks.get("last_updated", ""),
            }
        return {}

    def get_cases_library(
        self,
        channel: str | Enum | None = None,
        outcome: str | None = None,
    ) -> list[dict[str, Any]]:
        cases = self._cases_library.get("cases", [])
        channel_filter = (
            (channel.value if isinstance(channel, Enum) else str(channel)).lower()
            if channel is not None
            else None
        )
        outcome_filter = outcome.lower() if outcome is not None else None

        result: list[dict[str, Any]] = []
        for item in cases:
            if not isinstance(item, dict):
                continue
            if channel_filter is not None and str(item.get("channel", "")).lower() != channel_filter:
                continue
            if outcome_filter is not None and str(item.get("outcome", "")).lower() != outcome_filter:
                continue
            result.append(dict(item))
        return result
