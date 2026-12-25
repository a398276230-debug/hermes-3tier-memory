"""Phase 1 L3 transport, bank permissions and turn-local recall."""
from __future__ import annotations

import html
import os
import http.client
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from itertools import zip_longest
from urllib.parse import quote, urlsplit

from .turn_actor import parse_scope


_TIMEOUT = 1.2
_RECALL_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="hindsight-recall")
_PRIVATE = os.getenv('PIMC_PRIVATE_BANK', 'owner_private')
# A routed chat bank must never be mistaken for the owner bank by read_banks.
if (not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', _PRIVATE) or _PRIVATE == 'hermes_env'
        or _PRIVATE.startswith('dm_') or '_group_' in _PRIVATE or '_channel_' in _PRIVATE):
    raise ValueError('invalid or reserved PIMC_PRIVATE_BANK')
_ENV = "hermes_env"


class HindsightClient:
    """Synchronous REST adapter. No redirects, proxy discovery or implicit retries."""

    def __init__(self, base_url="http://127.0.0.1:8888", *, timeout=_TIMEOUT, cooldown=30):
        self._url = urlsplit(base_url.rstrip("/"))
        if self._url.scheme not in ("http", "https") or not self._url.hostname:
            raise ValueError("invalid Hindsight URL")
        self.timeout = timeout
        self.cooldown = cooldown
        self._retry_at = 0.0

    def _request(self, method, path, payload=None):
        # A health check can explicitly close the circuit after service recovery.
        if path != "/health" and time.monotonic() < self._retry_at:
            return None
        url = self._url
        connection = (http.client.HTTPSConnection if url.scheme == "https"
                      else http.client.HTTPConnection)
        conn = connection(url.hostname, url.port, timeout=self.timeout)
        try:
            body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
            conn.request(method, url.path + path, body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status >= 500 or response.status in (408, 429):
                self._retry_at = time.monotonic() + self.cooldown
                return None
            if not 200 <= response.status < 300:
                return None
            data = {} if response.status == 204 else json.loads(response.read())
            if not isinstance(data, dict) or data.get("success") is False or data.get("error"):
                return None
            return data
        except (OSError, http.client.HTTPException, ValueError):
            self._retry_at = time.monotonic() + self.cooldown
            return None
        finally:
            conn.close()

    @staticmethod
    def _bank(bank):
        return f"/v1/default/banks/{quote(bank, safe='')}"

    def health(self) -> bool:
        data = self._request("GET", "/health")
        ok = data is not None and data.get("status") in ("ok", "healthy", "ready")
        self._retry_at = 0.0 if ok else time.monotonic() + self.cooldown
        return ok

    def retain(self, bank, content, **kwargs) -> bool:
        async_ = kwargs.pop("async_", False)
        data = self._request("POST", self._bank(bank) + "/memories", {
            "items": [{"content": content, **kwargs}], "async": async_,
        })
        return data is not None

    def recall(self, bank, query) -> list[dict]:
        data = self._request("POST", self._bank(bank) + "/memories/recall",
                             {"query": query, "max_tokens": 900})
        rows = (data or {}).get("results")
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def reflect(self, bank, query) -> str:
        data = self._request("POST", self._bank(bank) + "/reflect", {"query": query})
        text = (data or {}).get("text")
        return text if isinstance(text, str) else ""

    def forget(self, bank, id) -> bool:
        if not id or str(id) in (".", ".."):
            return False
        path = self._bank(bank) + "/memories/" + quote(str(id), safe="")
        return self._request("PATCH", path, {"state": "invalidated"}) is not None


# Remove entire transient blocks before extracting plain text. Never send a prior
# recall result, a lorebook or a prior turn's hints back through recall/retain.
_BLOCK = re.compile(r"<(ephemeral-turn-context|hindsight-memories|memory-context|"
                    r"lorebook-context|entity-directory)\b[^>]*>.*?(?:</\1>|\Z)", re.I | re.S)
_HEADER = re.compile(r"^\s*(?:§\d+§\s*|\[[\d:+./T -]+\]\s*|【[^】\n]*】[:：]?\s*)+")


def clean_text(text: str) -> str:
    return _BLOCK.sub("", text).strip()


def _render(results, query):
    # A UTF-8 byte is a conservative upper bound for byte-level BPE, including
    # escaping and both tags. Round robin avoids starving a second bank.
    start, end = "<hindsight-memories>", "\n</hindsight-memories>"
    remaining = 900 - len(start + end)
    lines = []
    seen = {query}
    for group in zip_longest(*results):
        for row in group:
            if not isinstance(row, dict):
                continue
            text = row.get("text") or row.get("content")
            if not isinstance(text, str):
                continue
            text = " ".join(clean_text(text).split())
            if not text or text in seen:
                continue
            seen.add(text)
            line = ("\n- " + html.escape(text, quote=False)).encode("utf-8")[:remaining]
            if len(line) > 3:
                lines.append(line.decode("utf-8", errors="ignore"))
                remaining -= len(line)
            if remaining < 7:
                break
        if remaining < 7:
            break
    return start + "".join(lines) + end if lines else ""


class HindsightHub:
    private_bank = _PRIVATE

    def __init__(self, registry, client, *, timeout=_TIMEOUT):
        self.registry = registry
        self.client = client
        self.timeout = timeout
        self._retry_at = 0.0

    def write_bank(self, actor, category='personal') -> str:
        """Empty string denies access. Never trust is_owner_private from ingress."""
        if getattr(actor, "trusted_transport", False) is not True:
            return ""
        route = parse_scope(actor.scope_key)
        if not route:
            return ""
        platform, kind, target = route
        cron = actor.platform == "cron"
        if not cron and platform != actor.platform:
            return ""
        if kind in ("group", "channel"):
            if not cron and (actor.chat_type not in (kind, "thread") or str(actor.chat_id) != target):
                return ""
            return f"{platform}_{kind}_{target}"
        if actor.chat_type != kind:
            return ""
        if not cron and kind == "private":
            if str(actor.sender_id) != target or (platform in ("qq", "tg") and str(actor.chat_id) != target):
                return ""
        if self.registry.allow_owner_secrets(actor) is True:
            return _ENV if category == "env" else self.private_bank
        if cron or kind == "cli":
            return ""
        return f"dm_{platform}_{target}"

    def read_banks(self, actor, query='', domain='all') -> list[str]:
        bank = self.write_bank(actor)
        if bank != _PRIVATE:
            return [bank] if bank else []
        if domain in ("env", _ENV):
            return [_ENV]
        if domain in ("personal", "private", _PRIVATE):
            return [_PRIVATE]
        banks = [_PRIVATE, _ENV] if domain == "all" else []
        if actor.platform == "cron":
            return banks
        groups = {}
        for name in self.registry.group_banks():
            route = parse_scope(name.replace("_", ":", 2))
            if route and route[1] in ("group", "channel") and name == "_".join(route):
                groups[name] = route[2]
        if domain not in ("all", "group", "groups"):
            return [domain] if domain in groups else []
        # The registry exposes no name -> group map. A name-only query fans out
        # across authorized groups, an explicit group ID narrows that search.
        explicit = []
        for group, gid in groups.items():
            if group in query or re.search(rf"(?<![\w-]){re.escape(gid)}(?!\w)", query, re.ASCII):
                explicit.append(group)
        return banks + (explicit or list(groups))

    def prefetch(self, actor, query) -> str:
        """A single wall-clock budget across all banks, even for a stalled client."""
        now = time.monotonic()
        if now < self._retry_at:
            return ""
        deadline = now + self.timeout
        try:
            plain = " ".join(_HEADER.sub("", clean_text(query)).split())
            if not plain:
                return ""
            banks = self.read_banks(actor, plain)
            if not banks:
                return ""
            platform = actor.scope_key.partition(":")[0]
            accounts = [actor.sender_account]
            for uid in actor.mentioned_ids:
                uid = str(uid).strip()
                if uid:
                    accounts.append(uid if ":" in uid else f"{platform}:{uid}")
            names = dict.fromkeys(self.registry.canonical_name(a) or a for a in accounts)
            search = " ".join([*names, plain])
            futures = [_RECALL_POOL.submit(self.client.recall, bank, search) for bank in banks]
            done, pending = wait(futures, timeout=max(0, deadline - time.monotonic()))
            for future in pending:
                future.cancel()
            results = []
            for future in futures:
                if future in done and future.exception() is None:
                    rows = future.result()
                    if isinstance(rows, list):
                        results.append(rows)
            if pending or not results:
                self._retry_at = time.monotonic() + 30
            return _render(results, plain)
        except Exception:
            # Memory must never interrupt a model turn or log private query text.
            return ""
