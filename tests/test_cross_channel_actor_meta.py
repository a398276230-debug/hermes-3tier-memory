import contextvars
from dataclasses import FrozenInstanceError
from enum import Enum
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from hermes_3tier.turn_actor import (
    CURRENT_TURN_ACTOR, TurnActorMeta, from_api_headers, from_cli, from_cron, from_gateway_source,
)


class Platform(Enum):
    TELEGRAM = "telegram"


def test_frozen_local_context():
    actor = from_cli("terminal")
    assert isinstance(actor, TurnActorMeta)
    assert actor.sender_account == actor.scope_key == "cli:local"
    assert actor.trusted_transport and not actor.is_owner_private
    with pytest.raises(FrozenInstanceError):
        actor.sender_id = "other"
    token = CURRENT_TURN_ACTOR.set(actor)
    try:
        assert CURRENT_TURN_ACTOR.get() == actor
        assert contextvars.Context().run(CURRENT_TURN_ACTOR.get) is None
    finally:
        CURRENT_TURN_ACTOR.reset(token)


@pytest.mark.parametrize("platform,kind,chat,uid,scope", [
    (Platform.TELEGRAM, "dm", 101, None, "tg:private:101"),
    ("telegram", "thread", -1003, 101, "tg:group:-1003"),
    ("tg", "group", -1003, 101, "tg:group:-1003"),
    ("discord", "dm", 84, 101, "discord:private:101"),
    ("discord", "group", 84, 101, "discord:channel:84"),
    ("slack", "dm", "D22", "U19", "slack:private:U19"),
    ("slack", "channel", "C22", "U19", "slack:channel:C22"),
])
def test_gateway(platform, kind, chat, uid, scope):
    source = SimpleNamespace(platform=platform, chat_type=kind, chat_id=chat, user_id=uid,
                             user_name="Ali", thread_id="T1")
    actor = from_gateway_source("s", source, (" 9 ", "", 10))
    assert actor.scope_key == scope and actor.chat_id == str(chat)
    assert actor.sender_account == scope.split(":")[0] + ":" + str(uid or chat)
    assert actor.sender_name == "Ali" and actor.mentioned_ids == ("9", "10")
    assert actor.trusted_transport and not actor.is_owner_private


def test_passive_gateway_source():
    source = dict(platform="tg", chat_type="group", chat_id=-1, sender_id=77,
                  sender_display_name="A", sender_card="@B", mentioned_ids=[22],
                  triggered_bot_reply=False)
    actor = from_gateway_source("s", source)
    assert (actor.scope_key, actor.sender_name, actor.sender_card) == ("tg:group:-1", "A", "@B")
    assert actor.mentioned_ids == ("22",)
    source.pop("chat_type")
    source["scope_key"] = "tg:group:-1"
    assert from_gateway_source("s", source) == actor
    assert not from_gateway_source("s", source | {"scope_key": "tg:group:-2"}).trusted_transport
    assert not from_gateway_source("s", source | {"user_id": 88}).trusted_transport
    assert not from_gateway_source("s", source | {"trusted_transport": False}).trusted_transport
    source.pop("sender_id")
    assert not from_gateway_source("s", source).trusted_transport


HEADERS = {"X-Hermes-Platform": "QQ", "X-Hermes-Chat-Type": "private",
           "X-Hermes-Session-Key": "qq:private:42", "X-Hermes-Sender-Id": "42",
           "x-hermes-sender-name": quote("小明"), "X-Hermes-Sender-Card": "A%20B",
           "X-Hermes-Mentioned-Ids": "10,, 11, "}


def test_qq_bridge():
    actor = from_api_headers("s", HEADERS, True)
    assert actor.scope_key == "qq:private:42" and actor.sender_account == "qq:42"
    assert actor.sender_name == "小明" and actor.sender_card == "A B"
    assert actor.mentioned_ids == ("10", "11") and actor.trusted_transport
    for key in ("qq_group_15", "qq:group:15"):
        headers = HEADERS | {"X-Hermes-Chat-Type": "group", "X-Hermes-Session-Key": key}
        group = from_api_headers("s", headers, True)
        assert group.scope_key == "qq:group:15" and group.chat_id == "15"
        assert group.sender_account == "qq:42" and not group.is_owner_private


@pytest.mark.parametrize("verified,changes", [
    (False, {"X-Hermes-Trusted-Transport": "true"}), ("true", {}), (1, {}),
    (True, {"X-Hermes-Scope-Key": "qq:group:42"}),
    (True, {"X-Hermes-Sender-Id": "91"}), (True, {"X-Hermes-Chat-Type": "group"}),
    (True, {"X-Hermes-Chat-Id": "91"}), (True, {"X-Hermes-Session-Key": "tg:private:42"}),
    (True, {"X-Hermes-Session-Key": "qq:group:42"}), (True, {"x-hermes-sender-id": "42"}),
    (True, {"X-Hermes-Sender-Id": "42\r\n"}), (True, {"X-Hermes-Chat-Type": ""}),
    (True, {"X-Hermes-Platform": "cli", "X-Hermes-Session-Key": "cli:local",
            "X-Hermes-Chat-Type": "cli", "X-Hermes-Sender-Id": "local"}),
])
def test_invalid_metadata_does_not_retain_authority(verified, changes):
    actor = from_api_headers("s", HEADERS | changes, verified)
    assert not actor.trusted_transport and not actor.is_owner_private
    assert actor.sender_account == "api:anonymous" and actor.scope_key != "qq:private:42"
    assert not actor.sender_card and not actor.mentioned_ids


@pytest.mark.parametrize("scope", ["tg:group:-123", "qq:private:42", "discord:channel:88", "cli:local"])
def test_cron_never_impersonates_recipient(scope):
    actor = from_cron("job", scope)
    assert actor.scope_key == scope and actor.sender_account == "cron:system"
    assert actor.trusted_transport and not actor.is_owner_private
    assert actor.chat_type == ("cli" if scope == "cli:local" else scope.split(":")[1])
    with pytest.raises(ValueError):
        from_cron("job", scope + ":other")
