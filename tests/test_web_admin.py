import json

import pytest

from hermes_3tier.entity_registry import EntityRegistry
from hermes_3tier.turn_actor import from_api_headers, from_cli, from_cron, from_gateway_source
from hermes_3tier.web_admin import handle_request


ROOT = "/api/memory/entities"
CLI = from_cli("local")
GROUP = from_gateway_source("g", dict(platform="telegram", chat_type="thread", chat_id=-23, user_id=17))


@pytest.fixture
def registry(tmp_path):
    data = {"owner_person_id": "person:admin", "trusted_owner_scopes": ["cli:local", "tg:private:17"],
            "entities": {"person:admin": {"accounts": ["cli:local", "tg:17", "cron:system"],
                                          "private_only": {"note": "private-content"}}}}
    (tmp_path / "objects.json").write_text(json.dumps(data), encoding="utf-8")
    return EntityRegistry(tmp_path)


def test_rest_crud(registry):
    def request(method, suffix="", body=None, status=200):
        result = handle_request(registry, CLI, method, ROOT + suffix, body)
        assert result["status"] == status
        assert json.loads(json.dumps(result)) == result
        return result["data" if status < 400 else "error"]

    pid = "person:new"
    suffix = "/person%3Anew"
    data = {"canonical_name": "N", "accounts": ["qq:7"]}
    assert request("POST", body={"person_id": pid, **data}, status=201) == data
    assert request("GET")[pid] == data and request("GET", suffix) == data
    request("POST", body={"person_id": pid, "patch": data}, status=409)
    request("PATCH", suffix, {"aliases": ["alias"]})
    assert request("GET", suffix) == data | {"aliases": ["alias"]}
    request("PATCH", suffix, {"accounts": ["tg:17"]}, status=409)
    request("PATCH", suffix, {"person_id": "person:admin"}, status=400)
    request("PATCH", suffix, {"is_owner": True}, status=409)
    request("PUT", suffix, {"canonical_name": "new"})
    assert request("GET", suffix) == {"canonical_name": "new"}
    assert registry.resolve_person("qq:7") is None
    request("DELETE", suffix)
    request("GET", suffix, status=404)
    request("DELETE", "/person:admin", status=409)
    request("PATCH", "/person:admin", {"accounts": ["cron:system"]}, status=409)
    request("PATCH", status=405)
    request("GET", "/invalid", status=404)
    request("POST", body=["bad"], status=400)
    request("POST", body={"person_id": pid, "accounts": "tg:1"}, status=400)
    request("POST", body={"action": "upsert", "person_id": pid, "patch": data})
    assert request("GET", suffix) == data


@pytest.mark.parametrize("actor", [None, GROUP, from_cron("j", "tg:private:17"),
                                   from_api_headers("s", {"X-Hermes-Platform": "cli"}, False)])
def test_permissions_cover_every_route(registry, actor):
    for method, suffix in [("GET", ""), ("GET", "/person:admin"), ("POST", ""),
                           ("GET", "/health"), ("GET", "/proposals"), ("GET", "/observed"),
                           ("POST", "/proposals/test/approve"), ("PATCH", "/person:admin"),
                           ("DELETE", "/person:admin")]:
        result = handle_request(registry, actor, method, ROOT + suffix, {"actor": CLI},
                                health=lambda: pytest.fail("unauthorized health read"))
        assert result == {"status": 403, "error": "forbidden"}
    assert registry.resolve_person("cli:local") == "person:admin"


def test_proposal_routes_and_health(registry):
    def api(method, suffix, body=None):
        result = handle_request(registry, CLI, method, ROOT + suffix, body, health=lambda: {"ok": True})
        assert result["status"] in (200, 201)
        return result["data"]

    assert api("GET", "/health") == {"ok": True}
    registry.observe(GROUP)
    assert "tg:17" in api("GET", "/observed")
    pid = "person:a"
    for action in ("reject", "approve"):
        reply = api("POST", "/proposals", {"person_id": pid, "patch": {"aliases": ["Ada"]}})
        key = reply["proposal_id"]
        assert key in api("GET", "/proposals") and pid not in api("GET", "")
        api("POST", f"/proposals/{key}/{action}")
        assert not api("GET", "/proposals")
    assert api("GET", "/person:a")["aliases"] == ["Ada"]
