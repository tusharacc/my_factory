"""Hindsight's HTTP API (1.3.x, from hindsight.ai/oss/openapi.json). The only module that
knows its paths and bodies, so a new Hindsight version touches this file alone (design §21.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from factory.chat.memory.base import MemoryError

PREFIX = "/v1/default/banks"


@dataclass
class Fact:
    id: str
    text: str
    type: str = ""
    when: str = ""


class HindsightClient:
    def __init__(
        self, base_url: str, *, timeout: float = 8.0, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ calls

    def healthy(self) -> bool:
        try:
            return self._http.get("/health", timeout=2.0).status_code == 200
        except httpx.HTTPError:
            return False

    def ensure_bank(self, bank: str) -> None:
        """Create the bank, or leave it as it is (create-or-update with defaults)."""
        self._call("PUT", self._bank(bank), json={})

    def recall(self, bank: str, query: str, *, budget: str, max_tokens: int) -> list[Fact]:
        data = self._call(
            "POST",
            f"{self._bank(bank)}/memories/recall",
            json={"query": query, "budget": budget, "max_tokens": max_tokens},
        )
        return [_fact(r) for r in data.get("results") or [] if isinstance(r, dict)]

    def retain(
        self,
        bank: str,
        content: str,
        *,
        context: str,
        document_id: str,
        timestamp: str,
        metadata: dict[str, str],
    ) -> None:
        """Hand an exchange to Hindsight; fact extraction (an LLM call) runs in its queue."""
        item = {
            "content": content,
            "context": context,
            "document_id": document_id,
            "timestamp": timestamp,
            "metadata": metadata,
        }
        self._call("POST", f"{self._bank(bank)}/memories", json={"items": [item], "async": True})

    def list(self, bank: str, limit: int = 200) -> tuple[list[Fact], int]:
        data = self._call("GET", f"{self._bank(bank)}/memories/list", params={"limit": limit})
        inner = data.get("memories")
        box: dict[str, Any] = inner if isinstance(inner, dict) else data
        rows = box.get("items") or []
        facts = [_fact(r) for r in rows if isinstance(r, dict)]
        total = box.get("total", data.get("total"))
        return facts, int(total) if isinstance(total, int) else len(facts)

    def pending(self, bank: str) -> int:
        """Retains not yet done (fact extraction queued or running)."""
        n = 0
        for status in ("pending", "processing"):
            data = self._call(
                "GET",
                f"{self._bank(bank)}/operations",
                params={"status": status, "type": "retain", "limit": 1},
            )
            n += int(data.get("total") or 0)
        return n

    def failed(self, bank: str) -> int:
        """Retains whose fact extraction failed (kept by Hindsight with the error)."""
        data = self._call(
            "GET",
            f"{self._bank(bank)}/operations",
            params={"status": "failed", "type": "retain", "limit": 1},
        )
        return int(data.get("total") or 0)

    def clear(self, bank: str) -> None:
        self._call("DELETE", f"{self._bank(bank)}/memories")

    def delete_bank(self, bank: str) -> None:
        """Everything in the bank, queued operations included; recreated on the next retain."""
        self._call("DELETE", self._bank(bank))

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _bank(bank: str) -> str:
        return f"{PREFIX}/{quote(bank, safe='')}"

    def _call(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        try:
            res = self._http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise MemoryError(f"Hindsight didn't answer: {exc}") from exc
        if res.status_code == 404 and "bank" in res.text.lower():
            return {}  # no bank yet: nothing remembered
        if res.status_code >= 400:
            raise MemoryError(f"Hindsight: {method} {path} → {res.status_code} {res.text[:200]}")
        try:
            data = res.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


def _fact(r: dict[str, Any]) -> Fact:
    when = r.get("occurred_start") or r.get("mentioned_at") or r.get("created_at") or ""
    return Fact(
        id=str(r.get("id", "")),
        text=str(r.get("text", "")).strip(),
        type=str(r.get("type") or r.get("fact_type") or ""),
        when=str(when)[:10],
    )
