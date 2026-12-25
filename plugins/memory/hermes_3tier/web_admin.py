"""Owner-only JSON administration. HTTP authentication belongs to the caller."""
from urllib.parse import unquote, urlsplit

from .entity_registry import ConflictError


def _ok(data, status=200):
    return {"status": status, "data": data}


def _error(status, message):
    return {"status": status, "error": message}


def handle_request(registry, actor, method, path, payload, health=None) -> dict:
    """Dispatch /api/memory/entities, observed, proposals and health without I/O to HTTP."""
    try:
        if not registry.allow_owner_secrets(actor) or actor.platform == "cron":
            return _error(403, "forbidden")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or not isinstance(method, str) or not isinstance(path, str):
            return _error(400, "invalid request")
        method = method.upper()
        route = urlsplit(path).path.rstrip("/")
        if not route.startswith("/api/memory/"):
            return _error(404, "not found")
        parts = [unquote(part) for part in route.removeprefix("/api/memory/").split("/")]
        if parts[0] == "entities" and len(parts) > 1 and parts[1] in {"health", "observed", "proposals"}:
            parts.pop(0)

        def admin(action, pid=None, patch=None):
            return registry.admin(actor, action, pid, patch)

        match parts:
            case ["health"]:
                if method == "GET":
                    return _ok(health() if callable(health) else health)
            case ["observed"] | ["proposals"]:
                if method == "GET":
                    return _ok(admin(parts[0]))
                if method == "POST" and parts[0] == "proposals":
                    return _ok(registry.propose(actor, payload.get("person_id"), payload.get("patch")), 201)
            case ["proposals", key, "approve" | "reject" as action]:
                if method == "POST":
                    return _ok(admin(action, key))
            case ["entities"]:
                if method == "GET":
                    return _ok(admin("list"))
                if method == "POST":
                    action = payload.get("action", "create")
                    pid = payload.get("person_id")
                    patch = payload.get("patch", {k: v for k, v in payload.items()
                                                  if k not in {"action", "person_id"}})
                    if not isinstance(action, str) or not isinstance(patch, dict):
                        return _error(400, "invalid request")
                    return _ok(admin(action, pid, patch), 201 if action == "create" else 200)
            case ["entities", pid] if pid.startswith("person:"):
                if method == "GET":
                    return _ok(admin("get", pid))
                if method == "DELETE":
                    return _ok(admin("delete", pid))
                if method in {"PATCH", "PUT"}:
                    if payload.get("person_id", pid) != pid:
                        return _error(400, "inconsistent person id")
                    patch = payload.get("patch", {k: v for k, v in payload.items() if k != "person_id"})
                    return _ok(admin("update" if method == "PATCH" else "replace", pid, patch))
            case _:
                return _error(404, "not found")
        return _error(405, "method not allowed")
    except PermissionError:
        return _error(403, "forbidden")
    except KeyError:
        return _error(404, "not found")
    except ConflictError:
        return _error(409, "identity conflict")
    except (TypeError, ValueError):
        return _error(400, "invalid request")
    except OSError:
        return _error(503, "registry unavailable")
