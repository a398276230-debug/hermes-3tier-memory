"""L2 registry. Only approved objects contribute to the stable prompt slots."""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from copy import deepcopy
from html import escape
from pathlib import Path

from .turn_actor import parse_scope

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_MAIN = "objects.json"
_OBSERVED = "objects.observed.json"
_QUEUE = "objects.proposals.json"
_REDO = ".approval.json"
_MUTEX = threading.Lock()
# Accept both scoped and unscoped private fields when reading existing registries.
_PRIVATE_FIELDS = tuple(prefix + 'private_only' for prefix in ('', 'owner_'))
_FIELDS = {"canonical_name", "accounts", "aliases", "is_owner", "public_static",
           "scope_overlays", *_PRIVATE_FIELDS}
_PERSON = re.compile(r"person:[\w.-]{1,128}")
_WINDOW = 8


class ConflictError(ValueError):
    """A write would overwrite an existing identity or account binding."""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConflictError("duplicate JSON key")
        result[key] = value
    return result


def _read(path):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("invalid registry table")
    return data


def _write(path, data):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".registry-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _exclusive(root):
    # Lock a stable inode, never a table that gets atomically replaced.
    with _MUTEX, (root / ".registry.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif type(value) in (int, float):
        yield str(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _normalize(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _windows(text):
    for i in range(len(text) - _WINDOW + 1):
        yield text[i:i + _WINDOW]


def _invariant(item):
    if isinstance(item, str):
        marker = re.match(r"\s*\[(?:private(?:_only)?|owner_private(?:_only)?)\]\s*", item, re.I)
        return (item[marker.end():], True) if marker else (item, False)
    if not isinstance(item, dict):
        raise ValueError("invalid invariant")
    text = item.get("text", item.get("content", next((item[k] for k in _PRIVATE_FIELDS if k in item), None)))
    if not isinstance(text, str):
        raise ValueError("invalid invariant text")
    # Unknown classifications are private by default.
    public = all(key in {"text", "content"} or
                 (key in {"private", *_PRIVATE_FIELDS} and value is False) or
                 (key in {"visibility", "scope"} and value == "public")
                 for key, value in item.items())
    return text, not public


def _string_list(items):
    if not isinstance(items, list) or any(not isinstance(x, str) or not x.strip() for x in items):
        raise ValueError("expected nonempty strings")
    return items


def _index(data):
    entities = data.get("entities", {})
    owner = data.get("owner_person_id")
    if not isinstance(entities, dict) or (owner is not None and not isinstance(owner, str)):
        raise ValueError("invalid registry")
    _string_list(data.get("trusted_owner_scopes", []))
    if type(data.get("slot1_max_pinned_per_scope", 25)) is not int:
        raise ValueError("invalid directory limit")
    index = {}
    for pid, row in entities.items():
        if not _PERSON.fullmatch(pid) or not isinstance(row, dict) or row.keys() - _FIELDS:
            raise ValueError("invalid entity")
        if row.get("is_owner", pid == owner) is not (pid == owner):
            raise ConflictError("owner mismatch")
        _string_list([row.get("canonical_name", pid)])
        _string_list(row.get("aliases", []))
        for account in _string_list(row.get("accounts", [])):
            platform, _, uid = account.partition(":")
            if account not in {"cli:local", "cron:system"} and not parse_scope(f"{platform}:private:{uid}"):
                raise ValueError("invalid account")
            if account in index:
                raise ConflictError("account already bound")
            index[account] = pid
        overlays = row.get("scope_overlays", {})
        if not isinstance(overlays, dict) or not isinstance(row.get("public_static", {}), dict):
            raise ValueError("invalid entity fields")
        for scope, overlay in overlays.items():
            if not parse_scope(scope) or not isinstance(overlay, dict):
                raise ValueError("invalid scope overlay")
            if type(overlay.get("pinned", False)) is not bool:
                raise ValueError("invalid pin")
            _string_list(overlay.get("local_aliases", []))
    return index


def _public_copy(value, secrets):
    """Remove private subtrees before searching or rendering, including nested fields."""
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            if key in _PRIVATE_FIELDS:
                secrets.extend(_strings(child))
            else:
                result[key] = _public_copy(child, secrets)
        return result
    if isinstance(value, list):
        return [_public_copy(child, secrets) for child in value]
    return value


class _Snapshot:
    """Build indices and both prompt views from the same file generation."""

    def __init__(self, data):
        self.data = data
        self.accounts = _index(data)
        self.owner = data.get("owner_person_id")
        self.entities = data.get("entities", {})
        self.limit = max(1, min(25, data.get("slot1_max_pinned_per_scope", 25)))
        secrets = []
        self.public = _public_copy(self.entities, secrets)
        self.rules, self.public_rules = [], []
        rules = data.get("system_invariants", [])
        if not isinstance(rules, list):
            raise ValueError("invalid invariants")
        for rule in rules:
            text, private = _invariant(rule)
            self.rules.append(text)
            (secrets if private else self.public_rules).append(text)
        public = _normalize(json.dumps([self.public, self.public_rules], ensure_ascii=False))
        self.fragments = set()
        self.short = set()
        for value in secrets:
            text = _normalize(value)
            if not text or text in public:
                continue
            if len(text) < _WINDOW:
                self.short.add(text)
            else:
                self.fragments.update(_windows(text))
                # Distinct short words can be leaked without the surrounding sentence.
                for word in re.findall(r"[a-z0-9]{6,}|[\u3400-\u9fff]{4,}", value.casefold()):
                    if len(word) < _WINDOW and word not in public:
                        self.short.add(word)
        # Remove shared fragments in one pass over the public corpus.
        if self.fragments:
            self.fragments.difference_update(_windows(public))

    def allowed(self, actor):
        if (actor is None or actor.trusted_transport is not True or not self.owner
                or actor.chat_type not in {"private", "cli"}
                or actor.scope_key not in self.data.get("trusted_owner_scopes", [])
                or self.accounts.get(actor.sender_account) != self.owner):
            return False
        route = parse_scope(actor.scope_key)
        if not route:
            return False
        platform, kind, target = route
        if kind != actor.chat_type or self.accounts.get(f"{platform}:{target}") != self.owner:
            return False
        if actor.platform == "cron":
            return actor.sender_account == "cron:system" and actor.chat_id == target
        return (actor.platform == platform and actor.sender_id == target
                and (platform in {"discord", "slack"} or actor.chat_id == target))

    def view(self, actor):
        rows = self.entities if self.allowed(actor) else self.public
        scope = actor.scope_key if actor and actor.trusted_transport is True else None
        for pid in sorted(rows):
            row = rows[pid].copy()
            overlay = row.pop("scope_overlays", {}).get(scope, {})
            yield pid, {"person_id": pid, **row, "overlay": overlay}

    def pinned(self, rows):
        ids = [pid for pid, row in rows.items()
               if pid != self.owner and row["overlay"].get("pinned")]
        if self.owner in rows:
            ids.insert(0, self.owner)
        return sorted(ids[:self.limit])

    def check(self, payload):
        if not self.fragments and not self.short:
            return
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                pass
        # Include keys, structured values and text split across content parts.
        for value in (json.dumps(payload, ensure_ascii=False), "".join(_strings(payload))):
            text = _normalize(value)
            if (any(short in text for short in self.short)
                    or not self.fragments.isdisjoint(_windows(text))):
                raise PermissionError("private content blocked")


def _merge(target, patch):
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            if not isinstance(target.get(key), dict):
                target[key] = {}
            _merge(target[key], value)
        else:
            target[key] = deepcopy(value)


def _line(data):
    return escape(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")), quote=False)


class EntityRegistry:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._raw = self._cached = None
        with self._locked():
            pass  # Validate account ownership and build fingerprints at startup.

    @contextmanager
    def _locked(self):
        with _exclusive(self.root):
            # Replay an interrupted two-table approval before exposing either table.
            journal = self.root / _REDO
            if journal.exists():
                self._finish(_read(journal))
            path = self.root / _MAIN
            raw = path.read_bytes() if path.exists() else b"{}"
            if raw != self._raw:
                data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
                if not isinstance(data, dict):
                    raise ValueError("invalid registry table")
                self._cached = _Snapshot(data)
                self._raw = raw
            yield self._cached

    def _finish(self, changes):
        for table in (_MAIN, _QUEUE):
            _write(self.root / table, changes[table])
        (self.root / _REDO).unlink()

    def resolve_person(self, account) -> str | None:
        with self._locked() as snap:
            return snap.accounts.get(account)

    def canonical_name(self, account) -> str:
        with self._locked() as snap:
            pid = snap.accounts.get(account)
            return snap.entities.get(pid, {}).get("canonical_name", account)

    def allow_owner_secrets(self, actor) -> bool:
        with self._locked() as snap:
            return snap.allowed(actor)

    def group_banks(self) -> list[str]:
        with self._locked() as snap:
            return sorted({scope.replace(":", "_") for row in snap.entities.values()
                           for scope in row.get("scope_overlays", {})
                           if scope.split(":")[1] in {"group", "channel"}})

    def assert_safe(self, actor, payload):
        with self._locked() as snap:
            if not snap.allowed(actor):
                snap.check(payload)

    def render_directory(self, actor) -> str:
        with self._locked() as snap:
            rows = dict(snap.view(actor))
            lines = [_line(rows[pid]) for pid in snap.pinned(rows)]
            return "\n".join(["<entity-directory>", *lines, "</entity-directory>"])

    def render_invariants(self, actor) -> str:
        with self._locked() as snap:
            rules = snap.rules if snap.allowed(actor) else snap.public_rules
            # UTF-8 byte count is a conservative upper bound for byte BPE.
            return "\n".join(rules).encode()[:300].decode(errors="ignore")

    def lookup(self, actor, query):
        needle = query.strip().casefold()
        with self._locked() as snap:
            matches = []
            for pid, row in snap.view(actor):
                names = [pid, row.get("canonical_name", pid), *row.get("aliases", []),
                         *row.get("accounts", []), *row["overlay"].get("local_aliases", [])]
                if not needle or any(needle in name.casefold() for name in names):
                    matches.append(deepcopy(row))
            return matches

    def observe(self, actor) -> str:
        if not actor or actor.trusted_transport is not True or actor.platform in {"cli", "cron"}:
            return ""
        account = actor.sender_account
        with self._locked() as snap:
            observed = _read(self.root / _OBSERVED)
            before = observed.get(account, {})
            current = {"display_name": actor.sender_name, "card": actor.sender_card}
            observed[account] = {**current, "updated_at": time.time()}
            _write(self.root / _OBSERVED, observed)
            rows = dict(snap.view(actor))
            pid = snap.accounts.get(account)
            row = rows.get(pid, {})
            known = {row.get("canonical_name"), *row.get("aliases", []),
                     *row.get("overlay", {}).get("local_aliases", [])}
            hints = []
            if row and pid not in snap.pinned(rows):
                hints.append("发言人：" + _line(row))
            change = {key: value for key, value in current.items()
                      if value and value not in known and value != before.get(key)}
            if change:
                hints.append("新名片（未确认）：" + _line({"account": account, **change}))
            return "\n".join(hints)

    def propose(self, actor, person_id, patch):
        if not actor or actor.trusted_transport is not True:
            raise PermissionError("trusted sender required")
        with self._locked():
            if not isinstance(person_id, str) or not _PERSON.fullmatch(person_id):
                raise ValueError("invalid person id")
            if not isinstance(patch, dict) or not patch or patch.keys() - _FIELDS:
                raise ValueError("invalid proposal")
            queue = _read(self.root / _QUEUE)
            key = uuid.uuid4().hex
            if key in queue:
                raise ConflictError("proposal id collision")
            queue[key] = {"proposal_id": key, "person_id": person_id, "patch": deepcopy(patch),
                          "sender_account": actor.sender_account, "scope_key": actor.scope_key,
                          "created_at": time.time()}
            _write(self.root / _QUEUE, queue)
            return {"proposal_id": key, "status": "pending"}

    def admin(self, actor, action, person_id=None, patch=None):
        with self._locked() as snap:
            if not snap.allowed(actor) or actor.platform == "cron":
                raise PermissionError("owner access required")
            if action == "list":
                return deepcopy(snap.entities)
            if action == "get":
                return deepcopy(snap.entities[person_id])
            if action in {"observed", "proposals"}:
                return _read(self.root / (_OBSERVED if action == "observed" else _QUEUE))
            queue = None
            if action in {"approve", "reject"}:
                key = (patch or {}).get("proposal_id", person_id)
                queue = _read(self.root / _QUEUE)
                proposal = queue.pop(key)
                if person_id not in {None, key, proposal["person_id"]}:
                    raise ConflictError("proposal target mismatch")
                if action == "reject":
                    _write(self.root / _QUEUE, queue)
                    return {"proposal_id": key, "status": "rejected"}
                person_id, patch = proposal["person_id"], proposal["patch"]
                action = "upsert"
            if not isinstance(person_id, str) or not _PERSON.fullmatch(person_id):
                raise ValueError("invalid person id")
            data = deepcopy(snap.data)
            entities = data.setdefault("entities", {})
            if action == "delete":
                if person_id == snap.owner:
                    raise ConflictError("cannot delete owner")
                del entities[person_id]
                result = {"person_id": person_id, "status": "deleted"}
            elif action in {"create", "update", "replace", "upsert"}:
                if not isinstance(patch, dict) or not patch or patch.keys() - _FIELDS:
                    raise ValueError("invalid patch")
                if action == "create" and person_id in entities:
                    raise ConflictError("person already exists")
                if action in {"update", "replace"} and person_id not in entities:
                    raise KeyError(person_id)
                if action == "replace":
                    entities[person_id] = {}
                result = entities.setdefault(person_id, {})
                _merge(result, patch)
            else:
                raise ValueError("unknown admin action")
            updated = _Snapshot(data)
            if person_id == snap.owner and not any(
                route and route[1] in {"cli", "private"}
                and updated.accounts.get(f"{route[0]}:{route[2]}") == snap.owner
                for route in map(parse_scope, data["trusted_owner_scopes"])
            ):
                raise ConflictError("cannot remove last owner binding")
            if queue is None:
                _write(self.root / _MAIN, data)
            else:
                changes = {_MAIN: data, _QUEUE: queue}
                _write(self.root / _REDO, changes)
                self._finish(changes)
            return result
