"""Exercise the distributed blueprint templates without sending radio traffic."""
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest
import yaml


class BlueprintLoader(yaml.SafeLoader):
    pass


BlueprintLoader.add_constructor("!input", lambda loader, node: loader.construct_scalar(node))
BLUEPRINT = yaml.load(
    (Path(__file__).parents[1] / "blueprints/automation/meshcore_channel_pong.yaml").read_text(),
    Loader=BlueprintLoader,
)
ENV = jinja2.Environment(undefined=jinja2.StrictUndefined)


def render(template, data, **variables):
    trigger = SimpleNamespace(event=SimpleNamespace(data=data))
    return ENV.from_string(template).render(trigger=trigger, **variables).strip()


@pytest.mark.parametrize("message, outgoing, expected", [
    ("ping", False, "True"), (" PING ", False, "True"),
    ("pong", False, "False"), ("ping please", False, "False"),
    ("ping", True, "False"), ("", False, "False"),
])
def test_exact_incoming_ping(message, outgoing, expected):
    assert render(BLUEPRINT["conditions"][0]["value_template"],
                  {"message": message, "outgoing": outgoing}) == expected


def test_missing_optional_reception_data():
    reply = render(BLUEPRINT["actions"][0]["variables"]["reply"],
                   {"hop_count": 0}, station="Test station")
    assert "Pong! Test station" in reply
    assert "Hops 0" in reply
    assert "Path" not in reply
    assert "RSSI" not in reply
    assert "SNR" not in reply


def test_path_hash_width_and_zero_snr_are_preserved():
    reply = render(BLUEPRINT["actions"][0]["variables"]["reply"],
                   {"hop_count": 2, "snr": 0, "rx_log_data": [
                       {"rssi": -100, "path": "aabbccdd", "path_hash_size": 2}]},
                   station="Test station")
    assert "SNR 0 dB" in reply
    assert "RSSI -100 dBm" in reply
    assert "Path aabbccdd (2 B/hop)" in reply


def test_companion_channel_scope_and_cooldown():
    event = BLUEPRINT["triggers"][0]["event_data"]
    assert event == {"message_type": "channel", "device_id": "companion",
                     "channel_idx": "channel_idx"}
    send = BLUEPRINT["actions"][1]["data"]
    assert render(send["entry_id"], {"entry_id": "other-companion"}) == "other-companion"
    assert send["scope"] == "{{ reply_scope }}"
    assert BLUEPRINT["mode"] == "single"
    assert BLUEPRINT["actions"][-1] == {"delay": {"seconds": "cooldown"}}
