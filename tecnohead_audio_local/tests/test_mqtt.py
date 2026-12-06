from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.models import AppConfig
from app.mqtt import MqttService
from app.settings import EventLog


class FakeMqttClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.published: list[tuple[str, str, bool]] = []
        self.subscriptions: list[str] = []
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None

    def username_pw_set(self, username, password):
        self.username = username
        self.password = password

    def will_set(self, topic, payload, qos, retain):
        self.will = (topic, payload, qos, retain)

    def connect_async(self, host, port, keepalive):
        self.connection = (host, port, keepalive)

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_started = False

    def disconnect(self):
        self.disconnected = True

    def subscribe(self, topic, qos):
        self.subscriptions.append(topic)

    def publish(self, topic, payload, qos, retain):
        self.published.append((topic, payload, retain))


class FakeRaspberry:
    def __init__(self, config: AppConfig):
        self.raspberry_config = config.raspberry
        self.last_state = None
        self.last_error = None
        self.actions: list[str] = []
        self.volumes: list[int] = []
        self.syncs = 0

    @property
    def enabled(self):
        return True

    async def state(self):
        self.last_state = {"ok": True, "local_player_running": False, "airplay_active": False, "volume_percent": 60, "sync": {"status": "idle"}}
        return self.last_state

    async def command(self, action):
        self.actions.append(action)
        return {"state": await self.state()}

    async def set_volume(self, volume):
        self.volumes.append(volume)
        state = await self.state()
        state["volume_percent"] = volume
        return {"state": state}

    async def sync(self):
        self.syncs += 1
        return {"state": await self.state()}


@pytest.mark.asyncio
async def test_mqtt_discovery_and_sync_button(paths):
    client = FakeMqttClient()
    requested = []
    service = MqttService(AppConfig(), EventLog(paths), lambda: requested.append(True), client_factory=lambda **kwargs: client)
    service.start(asyncio.get_running_loop())
    client.on_connect(client, None, {}, 0, None)

    assert client.subscriptions == ["tecnohead/audio_local/sync/set"]
    assert any(topic.endswith("/button/tecnohead_audio_local_" + service.config.installation_id + "/sync/config") for topic, _payload, _retain in client.published)
    assert ("tecnohead/audio_local/availability", "online", True) in client.published

    client.on_message(client, None, SimpleNamespace(topic=service.command_topic, payload=b"SYNC"))
    await asyncio.sleep(0)
    assert requested == [True]

    service.publish_sync_status("running")
    assert (service.state_topic, "running", True) in client.published
    service.stop()


@pytest.mark.asyncio
async def test_mqtt_discovers_raspberry_controls_and_bridges_commands(paths):
    client = FakeMqttClient()
    config = AppConfig()
    raspberry = FakeRaspberry(config)
    service = MqttService(config, EventLog(paths), lambda: None, client_factory=lambda **kwargs: client, raspberry=raspberry)
    service.start(asyncio.get_running_loop())
    client.on_connect(client, None, {}, 0, None)
    await asyncio.sleep(0)

    discovery_topics = {topic for topic, _payload, _retain in client.published}
    assert any("/switch/" in topic and topic.endswith("/playlist/config") for topic in discovery_topics)
    assert any("/number/" in topic and topic.endswith("/volume/config") for topic in discovery_topics)
    assert any("/button/" in topic and topic.endswith("/sync/config") for topic in discovery_topics)
    assert any("/sensor/" in topic and topic.endswith("/state/config") for topic in discovery_topics)

    player_config = next(json.loads(payload) for topic, payload, _retain in client.published if topic.endswith("/switch/" + service.raspberry_device_id + "/playlist/config"))
    assert player_config["command_topic"] == service.raspberry_power_command_topic
    assert player_config["payload_on"] == "ON"

    client.on_message(client, None, SimpleNamespace(topic=service.raspberry_power_command_topic, payload=b"ON"))
    client.on_message(client, None, SimpleNamespace(topic=service.raspberry_volume_command_topic, payload=b"42"))
    client.on_message(client, None, SimpleNamespace(topic=service.raspberry_sync_command_topic, payload=b"SYNC"))
    await asyncio.sleep(0.05)
    assert raspberry.actions == ["play"]
    assert raspberry.volumes == [42]
    assert raspberry.syncs == 1
    assert (service.raspberry_availability_topic, "online", True) in client.published
    service.stop()
