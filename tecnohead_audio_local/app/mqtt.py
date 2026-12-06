from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - the production image installs paho-mqtt
    mqtt = None  # type: ignore[assignment]

from app import __version__
from app.models import AppConfig
from app.raspberry import RaspberryClient, RaspberryError
from app.settings import EventLog, redact_text

LOGGER = logging.getLogger("tecnohead_audio_local.mqtt")


class MqttService:
    """Publishes MQTT discovery and bridges the local Raspberry player."""

    def __init__(
        self,
        config: AppConfig,
        events: EventLog,
        on_sync: Callable[[], None],
        client_factory: Callable[..., Any] | None = None,
        raspberry: RaspberryClient | None = None,
    ):
        self.config = config
        self.events = events
        self.on_sync = on_sync
        self.client_factory = client_factory
        self.raspberry = raspberry
        self.loop: asyncio.AbstractEventLoop | None = None
        self.client: Any | None = None
        self.started = False
        self.connected = False
        self.last_error: str | None = None
        self.raspberry_poll_task: asyncio.Task[Any] | None = None

    @property
    def mqtt_config(self):
        return self.config.mqtt

    @property
    def topic_prefix(self) -> str:
        return self.mqtt_config.topic_prefix.strip("/")

    @property
    def command_topic(self) -> str:
        return f"{self.topic_prefix}/sync/set"

    @property
    def state_topic(self) -> str:
        return f"{self.topic_prefix}/sync/state"

    @property
    def availability_topic(self) -> str:
        return f"{self.topic_prefix}/availability"

    @property
    def raspberry_device_id(self) -> str:
        return f"{self.device_id}_lavabo"

    @property
    def raspberry_prefix(self) -> str:
        return f"{self.topic_prefix}/raspberry/lavabo"

    @property
    def raspberry_availability_topic(self) -> str:
        return f"{self.raspberry_prefix}/availability"

    @property
    def raspberry_player_command_topic(self) -> str:
        return f"{self.raspberry_prefix}/player/set"

    @property
    def raspberry_power_command_topic(self) -> str:
        return f"{self.raspberry_prefix}/power/set"

    @property
    def raspberry_power_state_topic(self) -> str:
        return f"{self.raspberry_prefix}/power/state"

    @property
    def raspberry_volume_command_topic(self) -> str:
        return f"{self.raspberry_prefix}/volume/set"

    @property
    def raspberry_volume_state_topic(self) -> str:
        return f"{self.raspberry_prefix}/volume/state"

    @property
    def raspberry_state_topic(self) -> str:
        return f"{self.raspberry_prefix}/state"

    @property
    def raspberry_track_state_topic(self) -> str:
        return f"{self.raspberry_prefix}/track/state"

    @property
    def raspberry_sync_command_topic(self) -> str:
        return f"{self.raspberry_prefix}/sync/set"

    @property
    def raspberry_sync_state_topic(self) -> str:
        return f"{self.raspberry_prefix}/sync/state"

    @property
    def device_id(self) -> str:
        return f"tecnohead_audio_local_{self.config.installation_id}"

    def _make_client(self) -> Any:
        if self.client_factory:
            return self.client_factory(client_id=self.device_id)
        if mqtt is None:
            raise RuntimeError("dependência paho-mqtt não instalada")
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311, client_id=self.device_id)

    def _discovery_payloads(self) -> list[tuple[str, dict[str, Any]]]:
        device = {
            "identifiers": [self.device_id],
            "name": "TecnoHead Áudio Local",
            "manufacturer": "TecnoHead",
            "model": "App nativo Home Assistant",
            "sw_version": __version__,
        }
        common = {
            "availability_topic": self.availability_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device,
        }
        button = {
            **common,
            "name": "Sincronizar músicas",
            "unique_id": f"{self.device_id}_sync",
            "object_id": "tecnohead_audio_local_sync",
            "command_topic": self.command_topic,
            "payload_press": "SYNC",
            "icon": "mdi:music-sync",
        }
        status = {
            **common,
            "name": "Status da sincronização",
            "unique_id": f"{self.device_id}_sync_status",
            "object_id": "tecnohead_audio_local_sync_status",
            "state_topic": self.state_topic,
            "icon": "mdi:music-box-multiple",
        }
        discovery = self.mqtt_config.discovery_prefix.strip("/")
        payloads = [
            (f"{discovery}/button/{self.device_id}/sync/config", button),
            (f"{discovery}/sensor/{self.device_id}/sync_status/config", status),
        ]
        if self.raspberry:
            raspberry_device = {
                "identifiers": [self.raspberry_device_id],
                "name": self.raspberry.raspberry_config.name,
                "manufacturer": "TecnoHead",
                "model": "Raspberry Pi — player local",
                "sw_version": __version__,
            }
            raspberry_common = {
                "availability_topic": self.raspberry_availability_topic,
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": raspberry_device,
            }
            playlist = {
                **raspberry_common,
                "name": "Playlist Áudio lavabo",
                "unique_id": f"{self.raspberry_device_id}_playlist",
                "object_id": "tecnohead_audio_lavabo_playlist",
                "command_topic": self.raspberry_power_command_topic,
                "state_topic": self.raspberry_power_state_topic,
                "payload_on": "ON",
                "payload_off": "OFF",
                "state_on": "ON",
                "state_off": "OFF",
                "icon": "mdi:music-box-multiple",
            }
            volume = {
                **raspberry_common,
                "name": "Volume Áudio lavabo",
                "unique_id": f"{self.raspberry_device_id}_volume",
                "object_id": "tecnohead_audio_lavabo_volume",
                "command_topic": self.raspberry_volume_command_topic,
                "state_topic": self.raspberry_volume_state_topic,
                "min": 0,
                "max": 100,
                "step": 1,
                "unit_of_measurement": "%",
                "icon": "mdi:volume-high",
            }
            state_sensor = {
                **raspberry_common,
                "name": "Estado Áudio lavabo",
                "unique_id": f"{self.raspberry_device_id}_state",
                "object_id": "tecnohead_audio_lavabo_state",
                "state_topic": self.raspberry_state_topic,
                "icon": "mdi:play-circle-outline",
            }
            track_sensor = {
                **raspberry_common,
                "name": "Faixa Áudio lavabo",
                "unique_id": f"{self.raspberry_device_id}_track",
                "object_id": "tecnohead_audio_lavabo_track",
                "state_topic": self.raspberry_track_state_topic,
                "icon": "mdi:music-note",
            }
            sync_sensor = {
                **raspberry_common,
                "name": "Sincronização do lavabo",
                "unique_id": f"{self.raspberry_device_id}_sync_status",
                "object_id": "tecnohead_audio_lavabo_sync_status",
                "state_topic": self.raspberry_sync_state_topic,
                "icon": "mdi:sync",
            }
            payloads.extend(
                [
                    (f"{discovery}/switch/{self.raspberry_device_id}/playlist/config", playlist),
                    (f"{discovery}/number/{self.raspberry_device_id}/volume/config", volume),
                    (f"{discovery}/sensor/{self.raspberry_device_id}/state/config", state_sensor),
                    (f"{discovery}/sensor/{self.raspberry_device_id}/track/config", track_sensor),
                    (f"{discovery}/sensor/{self.raspberry_device_id}/sync_status/config", sync_sensor),
                ]
            )
            for action, label, icon in (
                ("PLAY", "Reproduzir lavabo", "mdi:play"),
                ("PAUSE", "Pausar lavabo", "mdi:pause"),
                ("STOP", "Parar lavabo", "mdi:stop"),
                ("NEXT", "Próxima faixa lavabo", "mdi:skip-next"),
                ("PREVIOUS", "Faixa anterior lavabo", "mdi:skip-previous"),
                ("SYNC", "Atualizar playlist do lavabo", "mdi:music-sync"),
            ):
                payloads.append(
                    (
                        f"{discovery}/button/{self.raspberry_device_id}/{action.casefold()}/config",
                        {
                            **raspberry_common,
                            "name": label,
                            "unique_id": f"{self.raspberry_device_id}_{action.casefold()}",
                            "object_id": f"tecnohead_audio_lavabo_{action.casefold()}",
                            "command_topic": self.raspberry_player_command_topic if action != "SYNC" else self.raspberry_sync_command_topic,
                            "payload_press": action,
                            "icon": icon,
                        },
                    )
                )
        return payloads

    def _publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
        if not self.client or not self.connected:
            return
        try:
            self.client.publish(topic, payload, qos=1, retain=retain)
        except Exception as exc:  # pragma: no cover - broker/client specific
            self.last_error = redact_text(str(exc))
            LOGGER.warning("falha ao publicar MQTT: %s", self.last_error)

    def _on_connect(self, client: Any, _userdata: Any, _flags: Any, reason_code: Any, _properties: Any = None) -> None:
        try:
            failed = bool(getattr(reason_code, "is_failure", False)) or int(reason_code) != 0
        except (TypeError, ValueError):
            failed = True
        if failed:
            self.connected = False
            self.last_error = redact_text(f"broker recusou conexão: {reason_code}")
            self.events.append("mqtt_connect_failed", "broker MQTT recusou a conexão", error=self.last_error)
            return
        self.connected = True
        self.last_error = None
        client.subscribe(self.command_topic, qos=1)
        if self.raspberry:
            client.subscribe(self.raspberry_player_command_topic, qos=1)
            client.subscribe(self.raspberry_power_command_topic, qos=1)
            client.subscribe(self.raspberry_volume_command_topic, qos=1)
            client.subscribe(self.raspberry_sync_command_topic, qos=1)
        self._publish(self.availability_topic, "online", retain=True)
        for topic, payload in self._discovery_payloads():
            self._publish(topic, json.dumps(payload, ensure_ascii=False, separators=(",", ":")), retain=True)
        self.publish_sync_status("idle")
        if self.raspberry:
            self._publish_raspberry_availability("offline")
            self._schedule(self._poll_raspberry_once)
        self.events.append("mqtt_connected", "publicação MQTT e botão Home Assistant disponíveis", topic=self.command_topic)

    def _on_disconnect(self, _client: Any, _userdata: Any, _disconnect_flags: Any = None, reason_code: Any = None, _properties: Any = None) -> None:
        self.connected = False
        if self.started and reason_code not in (None, 0):
            self.last_error = redact_text(f"desconectado do broker MQTT: {reason_code}")
            LOGGER.warning("%s", self.last_error)

    def _on_message(self, _client: Any, _userdata: Any, message: Any) -> None:
        try:
            payload = message.payload.decode("utf-8", errors="replace").strip().upper()
        except Exception:
            payload = ""
        if message.topic == self.command_topic:
            if payload not in {"SYNC", "1", "ON", "TRUE"}:
                return
            self.events.append("mqtt_sync_requested", "sincronização solicitada pelo botão MQTT")
            if self.loop and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.on_sync)
            return
        if not self.raspberry:
            return
        if message.topic == self.raspberry_player_command_topic:
            actions = {"PLAY": "play", "PAUSE": "pause", "STOP": "stop", "NEXT": "next", "PREVIOUS": "previous"}
            action = actions.get(payload)
            if action:
                self._schedule(lambda: self._run_raspberry_action(action))
            return
        if message.topic == self.raspberry_power_command_topic:
            action = "play" if payload in {"ON", "1", "TRUE"} else "stop" if payload in {"OFF", "0", "FALSE"} else None
            if action:
                self._schedule(lambda: self._run_raspberry_action(action))
            return
        if message.topic == self.raspberry_volume_command_topic:
            try:
                volume = int(float(payload))
            except ValueError:
                return
            if 0 <= volume <= 100:
                self._schedule(lambda: self._run_raspberry_volume(volume))
            return
        if message.topic == self.raspberry_sync_command_topic and payload in {"SYNC", "1", "ON", "TRUE"}:
            self._schedule(self._run_raspberry_sync)

    def _schedule(self, factory: Callable[[], Any]) -> None:
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(factory()))

    def _publish_raspberry_availability(self, value: str) -> None:
        self._publish(self.raspberry_availability_topic, value, retain=True)

    def _publish_raspberry_state(self, state: dict[str, Any]) -> None:
        if not self.raspberry:
            return
        airplay_active = bool(state.get("airplay_active"))
        running = bool(state.get("local_player_running"))
        player_state = "airplay" if airplay_active else "playing" if running else "idle"
        self._publish_raspberry_availability("online")
        self._publish(self.raspberry_power_state_topic, "ON" if running else "OFF", retain=True)
        self._publish(self.raspberry_state_topic, player_state, retain=True)
        self._publish(self.raspberry_volume_state_topic, str(state.get("volume_percent", 60)), retain=True)
        self._publish(self.raspberry_track_state_topic, str(state.get("current_track") or "—"), retain=True)
        sync = state.get("sync") if isinstance(state.get("sync"), dict) else {}
        self._publish(self.raspberry_sync_state_topic, str(sync.get("status") or "idle"), retain=True)

    async def _poll_raspberry_once(self) -> None:
        if not self.raspberry or not self.connected or not self.raspberry.enabled:
            return
        try:
            state = await self.raspberry.state()
            self._publish_raspberry_state(state)
        except RaspberryError:
            self._publish_raspberry_availability("offline")

    async def _raspberry_poll_loop(self) -> None:
        while self.started:
            await self._poll_raspberry_once()
            if not self.raspberry:
                return
            try:
                await asyncio.sleep(self.raspberry.raspberry_config.state_poll_seconds)
            except asyncio.CancelledError:
                return

    async def _run_raspberry_action(self, action: str) -> None:
        if not self.raspberry:
            return
        try:
            result = await self.raspberry.command(action)
            state = result.get("state") if isinstance(result.get("state"), dict) else await self.raspberry.state()
            self._publish_raspberry_state({"ok": True, **state})
        except RaspberryError:
            self._publish_raspberry_availability("offline")

    async def _run_raspberry_volume(self, volume: int) -> None:
        if not self.raspberry:
            return
        try:
            result = await self.raspberry.set_volume(volume)
            state = result.get("state") if isinstance(result.get("state"), dict) else await self.raspberry.state()
            self._publish_raspberry_state({"ok": True, **state, "volume_percent": volume})
        except RaspberryError:
            self._publish_raspberry_availability("offline")

    async def _run_raspberry_sync(self) -> None:
        if not self.raspberry:
            return
        self._publish(self.raspberry_sync_state_topic, "running", retain=True)
        try:
            result = await self.raspberry.sync()
            state = result.get("state") if isinstance(result.get("state"), dict) else await self.raspberry.state()
            self._publish_raspberry_state({"ok": True, **state})
        except RaspberryError:
            self._publish(self.raspberry_sync_state_topic, "failed", retain=True)
            self._publish_raspberry_availability("offline")

    def sync_raspberry(self) -> None:
        if self.raspberry:
            self._schedule(self._run_raspberry_sync)

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if self.started:
            return
        self.started = True
        self.loop = loop or asyncio.get_event_loop()
        if not self.mqtt_config.enabled:
            return
        try:
            client = self._make_client()
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            if self.mqtt_config.username:
                client.username_pw_set(self.mqtt_config.username, self.mqtt_config.password or None)
            client.will_set(self.availability_topic, payload="offline", qos=1, retain=True)
            client.connect_async(self.mqtt_config.host, self.mqtt_config.port, keepalive=60)
            client.loop_start()
            self.client = client
            if self.raspberry:
                self.raspberry_poll_task = self.loop.create_task(self._raspberry_poll_loop())
        except Exception as exc:  # pragma: no cover - network/client specific
            self.client = None
            self.last_error = redact_text(str(exc))
            self.events.append("mqtt_start_failed", "não foi possível iniciar o MQTT", error=self.last_error)
            LOGGER.warning("MQTT indisponível: %s", self.last_error)

    def stop(self) -> None:
        self.started = False
        self.connected = False
        if self.raspberry_poll_task:
            self.raspberry_poll_task.cancel()
            self.raspberry_poll_task = None
        client, self.client = self.client, None
        if not client:
            return
        try:
            client.disconnect()
            client.loop_stop()
        except Exception as exc:  # pragma: no cover - client specific
            LOGGER.debug("falha ao encerrar MQTT: %s", redact_text(str(exc)))

    def update_config(self, config: AppConfig) -> None:
        previous = self.config.mqtt.model_dump(mode="json")
        current = config.mqtt.model_dump(mode="json")
        should_restart = self.started and previous != current
        self.config = config
        if self.raspberry and self.connected:
            for topic, payload in self._discovery_payloads():
                self._publish(topic, json.dumps(payload, ensure_ascii=False, separators=(",", ":")), retain=True)
        if should_restart:
            self.stop()
            self.start(self.loop)

    def publish_sync_status(self, status: str) -> None:
        self._publish(self.state_topic, status, retain=True)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "enabled": self.mqtt_config.enabled,
            "host": self.mqtt_config.host,
            "port": self.mqtt_config.port,
            "connected": self.connected,
            "command_topic": self.command_topic,
            "discovery_prefix": self.mqtt_config.discovery_prefix,
            "password_configured": bool(self.mqtt_config.password),
            "last_error": self.last_error,
            "raspberry": {
                "enabled": bool(self.raspberry and self.raspberry.enabled),
                "host": self.raspberry.raspberry_config.host if self.raspberry else None,
                "port": self.raspberry.raspberry_config.port if self.raspberry else None,
                "connected": bool(self.raspberry and self.raspberry.last_state is not None and not self.raspberry.last_error),
                "control_token_configured": bool(self.raspberry and self.raspberry.raspberry_config.control_token),
                "last_error": self.raspberry.last_error if self.raspberry else None,
                "state_topic": self.raspberry_state_topic if self.raspberry else None,
            },
        }
