#!/usr/bin/env python3
"""TecnoHead local player for a Raspberry Pi.

The agent deliberately uses only the Python standard library.  It keeps a
local copy of the Home Assistant app's M3U playlist, plays that copy through
mpv with a gapless playlist loop, and exposes a small local HTTP API for the
appliance UI and the AirPlay session hooks.

The AirPlay receiver itself is Shairport Sync.  Its session hooks call the
internal endpoint below, so an AirPlay session takes priority over the local
playlist and the local player resumes afterwards.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

VERSION = "0.2.15"
LOGGER = logging.getLogger("tecnohead_player")
TOKEN_KEYS = {"token", "access_token", "secret", "password", "auth"}
SAFE_EXTENSIONS = {".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav", ".aac"}
MAX_TRACK_BYTES = 300 * 1024 * 1024


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def redact_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        query = [
            (key, "[redigido]" if key.casefold() in TOKEN_KEYS else item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        ]
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))
    except ValueError:
        return "[redigido]"


def safe_source_url(value: str) -> str:
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
        raise ValueError("a origem deve ser uma URL HTTP(S) válida")
    return value


def add_token(url: str, token: str) -> str:
    if not token:
        return url
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.setdefault("token", token)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))


def parse_extinf(line: str) -> tuple[float | None, str, str]:
    value = line[len("#EXTINF:") :]
    duration_text, _, label = value.partition(",")
    try:
        duration = float(duration_text)
    except ValueError:
        duration = None
    label = label.strip()
    artist = ""
    title = label
    if " - " in label:
        artist, title = label.split(" - ", 1)
    return duration if duration is not None and duration >= 0 else None, title.strip(), artist.strip()


@dataclass
class PlayerConfig:
    display_name: str = "Áudio lavabo"
    source_playlist_url: str = ""
    source_token: str = ""
    bind_address: str = "0.0.0.0"
    http_port: int = 8765
    control_token: str = ""
    library_dir: str = "/var/lib/tecnohead-audio-player/library"
    state_dir: str = "/var/lib/tecnohead-audio-player/state"
    mpv_socket: str = "/run/tecnohead-audio-player/mpv.sock"
    mpv_log: str = "/var/log/tecnohead-audio-player/mpv.log"
    audio_device: str = "auto"
    volume_percent: int = 60
    autoplay: bool = False
    control_mode: str = "home_assistant"
    window_start: str = "05:30"
    window_end: str = "21:30"
    timezone: str = "America/Sao_Paulo"
    sync_interval_minutes: int = 360
    sync_on_start: bool = True

    @classmethod
    def load(cls, path: Path) -> PlayerConfig:
        if not path.exists():
            config = cls(control_token=secrets.token_urlsafe(32))
            config.save(path)
            return config
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("configuração do player deve ser um objeto JSON")
        allowed = {field_name for field_name in cls.__dataclass_fields__}
        values = {key: value for key, value in raw.items() if key in allowed}
        config = cls(**values)
        config.validate()
        if not config.control_token:
            config.control_token = secrets.token_urlsafe(32)
            config.save(path)
        return config

    def validate(self) -> None:
        if self.source_playlist_url:
            safe_source_url(self.source_playlist_url)
        if not self.display_name.strip() or len(self.display_name) > 80:
            raise ValueError("nome AirPlay inválido")
        if not 1 <= self.http_port <= 65535:
            raise ValueError("porta HTTP inválida")
        if not 0 <= self.volume_percent <= 100:
            raise ValueError("volume inválido")
        if self.control_mode not in {"home_assistant", "local_schedule"}:
            raise ValueError("modo de controle inválido")
        if not 1 <= self.sync_interval_minutes <= 7 * 24 * 60:
            raise ValueError("intervalo de sincronização inválido")
        ZoneInfo(self.timezone)
        for value in (self.window_start, self.window_end):
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("janela deve usar HH:MM")

    def save(self, path: Path) -> None:
        self.validate()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def public(self) -> dict[str, Any]:
        result = dict(self.__dict__)
        result["source_playlist_url"] = redact_url(self.source_playlist_url) if self.source_playlist_url else ""
        result["source_token"] = "[configurado]" if self.source_token else ""
        result["control_token"] = "[configurado]" if self.control_token else ""
        return result


@dataclass
class SyncState:
    status: str = "idle"
    started_at: str | None = None
    finished_at: str | None = None
    total: int = 0
    ready: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    error: str | None = None
    current: str | None = None


class MpvController:
    def __init__(self, config: PlayerConfig, playlist_file: Path):
        self.config = config
        self.playlist_file = playlist_file
        self.process: subprocess.Popen[bytes] | None = None
        self.lock = threading.RLock()

    def _send(self, command: list[Any]) -> bool:
        if not hasattr(socket, "AF_UNIX"):
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(1.5)
                connection.connect(self.config.mpv_socket)
                connection.sendall((json.dumps({"command": command}) + "\n").encode("utf-8"))
            return True
        except OSError:
            return False

    def running(self) -> bool:
        with self.lock:
            return self.process is not None and self.process.poll() is None

    def start(self) -> bool:
        with self.lock:
            if self.running():
                self._send(["set_property", "pause", False])
                return True
            if not self.playlist_file.exists() or not self.playlist_file.read_text(encoding="utf-8").strip():
                return False
            Path(self.config.mpv_socket).parent.mkdir(parents=True, exist_ok=True)
            Path(self.config.mpv_log).parent.mkdir(parents=True, exist_ok=True)
            log_handle = open(self.config.mpv_log, "ab", buffering=0)
            command = [
                "mpv",
                "--no-video",
                "--force-window=no",
                "--audio-display=no",
                "--no-terminal",
                "--really-quiet",
                "--idle=yes",
                "--input-ipc-server=" + self.config.mpv_socket,
                "--loop-playlist=inf",
                "--gapless-audio=yes",
                "--ao=alsa",
                "--audio-device=" + self.config.audio_device,
                "--volume=" + str(self.config.volume_percent),
                "--playlist=" + str(self.playlist_file),
            ]
            try:
                self.process = subprocess.Popen(command, stdout=log_handle, stderr=log_handle, close_fds=True)
            except OSError:
                log_handle.close()
                LOGGER.exception("não foi possível iniciar mpv")
                return False
            return True

    def stop(self) -> None:
        with self.lock:
            self._send(["stop"])
            process = self.process
            if process and process.poll() is None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
            self.process = None
            try:
                Path(self.config.mpv_socket).unlink(missing_ok=True)
            except OSError:
                pass

    def action(self, action: str) -> bool:
        if action == "play":
            return self.start()
        if action == "pause":
            return self._send(["set_property", "pause", True])
        if action == "stop":
            self.stop()
            return True
        if action in {"next", "previous"}:
            return self._send(["playlist-next", "force-play"] if action == "next" else ["playlist-prev", "force-play"])
        raise ValueError("ação de reprodução inválida")

    def set_volume(self, volume: int) -> bool:
        self.config.volume_percent = volume
        return self._send(["set_property", "volume", volume])


class Agent:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.config = PlayerConfig.load(config_path)
        self.config.validate()
        self.state_path = Path(self.config.state_dir)
        self.library_path = Path(self.config.library_dir)
        self.playlist_path = self.library_path / "playlist.m3u"
        self.manifest_path = self.state_path / "manifest.json"
        self.state_path.mkdir(parents=True, exist_ok=True)
        self.library_path.mkdir(parents=True, exist_ok=True)
        self.manifest: list[dict[str, Any]] = self._load_manifest()
        self.sync_state = SyncState()
        self.state_lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.sync_thread: threading.Thread | None = None
        self.airplay_active = False
        self.stop_event = threading.Event()
        self.mpv = MpvController(self.config, self.playlist_path)

    def _load_manifest(self) -> list[dict[str, Any]]:
        try:
            value = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            return value if isinstance(value, list) else []
        except (OSError, ValueError, TypeError):
            return []

    def _save_manifest(self) -> None:
        temporary = self.manifest_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, self.manifest_path)

    def _in_window(self) -> bool:
        now = datetime.now(ZoneInfo(self.config.timezone)).strftime("%H:%M")
        return self.config.window_start <= now < self.config.window_end

    def _playlist_from_manifest(self) -> None:
        lines = ["#EXTM3U"]
        for item in self.manifest:
            path = Path(str(item.get("file", "")))
            if not path.is_file():
                continue
            duration = item.get("duration")
            duration_text = str(int(round(duration))) if isinstance(duration, (int, float)) else "-1"
            label = str(item.get("label") or item.get("title") or path.name).replace("\n", " ")
            lines.append(f"#EXTINF:{duration_text},{label}")
            lines.append(str(path))
        temporary = self.playlist_path.with_suffix(".tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(temporary, self.playlist_path)

    def _parse_playlist(self, text: str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        pending: dict[str, Any] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.upper().startswith("#EXTINF:"):
                duration, title, artist = parse_extinf(line)
                pending = {"duration": duration, "title": title, "artist": artist, "label": f"{artist} - {title}".strip(" -")}
            elif line.startswith("#"):
                continue
            else:
                try:
                    source_url = safe_source_url(line)
                except ValueError:
                    pending = {}
                    continue
                entry = dict(pending)
                entry["source_key"] = hashlib.sha256(source_url.encode("utf-8")).hexdigest()
                entry["source_url"] = source_url
                entries.append(entry)
                pending = {}
        return entries

    def _download(self, source_url: str, destination: Path) -> str:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(destination.suffix + ".part")
        request = Request(source_url, headers={"User-Agent": "TecnoHead-Raspberry/" + VERSION})
        total = 0
        digest = hashlib.sha256()
        with urlopen(request, timeout=60) as response, temporary.open("wb") as output:
            declared = response.headers.get("Content-Length")
            if declared and int(declared) > MAX_TRACK_BYTES:
                raise ValueError("faixa maior que o limite de segurança")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_TRACK_BYTES:
                    raise ValueError("faixa maior que o limite de segurança")
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
        return digest.hexdigest()

    def sync_now(self) -> bool:
        with self.sync_lock:
            if self.sync_thread and self.sync_thread.is_alive():
                return False
            self.sync_thread = threading.Thread(target=self._sync_worker, name="tecnohead-sync", daemon=True)
            self.sync_thread.start()
            return True

    def _sync_worker(self) -> None:
        with self.sync_lock:
            self.sync_state = SyncState(status="running", started_at=now_iso())
        if not self.config.source_playlist_url:
            self.sync_state.status = "waiting_source"
            self.sync_state.error = "configure a URL da playlist do TecnoHead"
            self.sync_state.finished_at = now_iso()
            return
        try:
            playlist_url = add_token(self.config.source_playlist_url, self.config.source_token)
            request = Request(playlist_url, headers={"User-Agent": "TecnoHead-Raspberry/" + VERSION})
            with urlopen(request, timeout=30) as response:
                text = response.read(2 * 1024 * 1024).decode("utf-8-sig")
            incoming = self._parse_playlist(text)
            previous = {str(item.get("source_key")): item for item in self.manifest}
            updated: list[dict[str, Any]] = []
            self.sync_state.total = len(incoming)
            for index, item in enumerate(incoming, 1):
                label = str(item.get("label") or f"faixa {index}")
                self.sync_state.current = label[:120]
                source_url = str(item["source_url"])
                source_path = Path(urlsplit(source_url).path)
                extension = source_path.suffix.casefold() if source_path.suffix.casefold() in SAFE_EXTENSIONS else ".mp3"
                destination = self.library_path / (str(item["source_key"]) + extension)
                old = previous.get(str(item["source_key"]))
                try:
                    if old and Path(str(old.get("file", ""))).is_file():
                        file_path = Path(str(old["file"]))
                        checksum = str(old.get("sha256", ""))
                        self.sync_state.skipped += 1
                    else:
                        checksum = self._download(source_url, destination)
                        file_path = destination
                        self.sync_state.downloaded += 1
                    saved = {key: value for key, value in item.items() if key != "source_url"}
                    saved.update({"file": str(file_path), "sha256": checksum, "status": "ready"})
                    updated.append(saved)
                    self.sync_state.ready += 1
                except (HTTPError, URLError, OSError, ValueError) as exc:
                    LOGGER.warning("falha ao baixar faixa %s: %s", label[:80], redact_url(str(exc)))
                    self.sync_state.failed += 1
                    if old and Path(str(old.get("file", ""))).is_file():
                        saved = dict(old)
                        saved.update({key: value for key, value in item.items() if key != "source_url"})
                        updated.append(saved)
                        self.sync_state.ready += 1
            self.manifest = updated
            self._save_manifest()
            self._playlist_from_manifest()
            self.sync_state.status = "completed" if self.sync_state.failed == 0 else "completed_with_errors"
            self.sync_state.error = None if self.sync_state.failed == 0 else "uma ou mais faixas não foram baixadas"
            if self.config.control_mode == "local_schedule" and self.config.autoplay and not self.airplay_active and self._in_window():
                self.mpv.start()
        except (HTTPError, URLError, OSError, UnicodeError, ValueError) as exc:
            self.sync_state.status = "failed"
            self.sync_state.error = redact_url(str(exc))[:500]
        finally:
            self.sync_state.finished_at = now_iso()
            self.sync_state.current = None

    def state(self) -> dict[str, Any]:
        with self.state_lock:
            return {
                "version": VERSION,
                "name": self.config.display_name,
                "airplay_active": self.airplay_active,
                "window_open": self._in_window(),
                "local_player_running": self.mpv.running(),
                "control_mode": self.config.control_mode,
                "volume_percent": self.config.volume_percent,
                "current_track": None,
                "tracks": len(self.manifest),
                "ready_tracks": sum(1 for item in self.manifest if item.get("status") == "ready" and Path(str(item.get("file", ""))).is_file()),
                "sync": self.sync_state.__dict__.copy(),
            }

    def configure(self, updates: dict[str, Any]) -> None:
        allowed = {
            "display_name",
            "source_playlist_url",
            "source_token",
            "volume_percent",
            "autoplay",
            "control_mode",
            "window_start",
            "window_end",
            "sync_interval_minutes",
            "audio_device",
        }
        values = {key: value for key, value in updates.items() if key in allowed}
        candidate = PlayerConfig(**{**self.config.__dict__, **values})
        candidate.save(self.config_path)
        self.config = candidate
        self.mpv.config = candidate

    def handle_airplay(self, active: bool) -> None:
        self.airplay_active = active
        if active:
            self.mpv.stop()
        elif self.config.control_mode == "local_schedule" and self.config.autoplay and self._in_window():
            self.mpv.start()

    def run_scheduler(self) -> None:
        last_sync = 0.0
        while not self.stop_event.wait(15):
            now = time.monotonic()
            if self.config.sync_on_start and not self.manifest and self.config.source_playlist_url:
                if self.sync_now():
                    last_sync = now
            if self.config.source_playlist_url and now - last_sync >= self.config.sync_interval_minutes * 60:
                if self.sync_now():
                    last_sync = now
            if self.airplay_active or self.config.control_mode != "local_schedule":
                continue
            if self._in_window() and self.config.autoplay and self.playlist_path.exists():
                if not self.mpv.running():
                    self.mpv.start()
            elif not self._in_window() and self.mpv.running():
                self.mpv.stop()

    def close(self) -> None:
        self.stop_event.set()
        self.mpv.stop()


class Handler(BaseHTTPRequestHandler):
    server_version = "TecnoHeadPlayer/" + VERSION

    @property
    def agent(self) -> Agent:
        return self.server.agent  # type: ignore[attr-defined]

    def _json(self, payload: dict[str, Any], status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        if self.path.startswith("/internal/airplay/") and self.client_address[0] in {"127.0.0.1", "::1"}:
            return True
        token = self.headers.get("X-TecnoHead-Token", "")
        return bool(token) and secrets.compare_digest(token, self.agent.config.control_token)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 256_000:
            raise ValueError("corpo excede o limite")
        raw = self.rfile.read(length)
        value = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(value, dict):
            raise ValueError("corpo deve ser um objeto")
        return value

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health" or self.path == "/api/state":
            self._json({"ok": True, **self.agent.state()})
            return
        if self.path == "/api/config":
            self._json(self.agent.config.public())
            return
        if self.path == "/":
            setup_hint = ""
            if not self.agent.config.source_playlist_url:
                setup_hint = (
                    "<p><strong>Configuração inicial:</strong> token de controle "
                    f"<code>{html.escape(self.agent.config.control_token)}</code>. "
                    "Guarde-o na rede local e configure a URL da playlist do Home Assistant.</p>"
                )
            body = (
                "<!doctype html><html lang='pt-BR'><meta charset='utf-8'>"
                "<title>TecnoHead Áudio Local</title>"
                "<style>body{font-family:system-ui;background:#061d20;color:#f4ffff;max-width:760px;margin:3rem auto;padding:0 1rem}"
                "main{border:1px solid #184449;border-radius:16px;padding:1.5rem;background:#0b292d}"
                "button{background:#20d9c2;border:0;border-radius:10px;padding:.7rem 1rem;font-weight:700}"
                "pre{white-space:pre-wrap;background:#061d20;padding:1rem;border-radius:10px}</style>"
                f"<main><h1>TecnoHead Áudio Local</h1><p>Receptor AirPlay 2 e biblioteca offline — {html.escape(self.agent.config.display_name)}</p>{setup_hint}"
                "<pre id='state'>carregando…</pre>"
                "<button onclick='fetch(\"/api/sync\",{method:\"POST\",headers:{\"X-TecnoHead-Token\":prompt(\"Token de controle\")}}).then(refresh)'>"
                "Sincronizar músicas</button> "
                "<button onclick='fetch(\"/api/playback/play\",{method:\"POST\",headers:{\"X-TecnoHead-Token\":prompt(\"Token de controle\")}}).then(refresh)'>"
                "Reproduzir</button>"
                "<script>async function refresh(){document.querySelector(\"#state\").textContent=JSON.stringify(await (await fetch(\"/api/state\")).json(),null,2)}"
                "refresh();setInterval(refresh,5000)</script></main>"
            )
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self._json({"detail": "não encontrado"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        if not self._authorized():
            self._json({"detail": "token de controle inválido"}, 401)
            return
        try:
            if self.path == "/api/sync":
                self._json({"accepted": self.agent.sync_now(), "state": self.agent.state()})
                return
            actions = {
                "/api/playback/play": "play",
                "/api/playback/pause": "pause",
                "/api/playback/stop": "stop",
                "/api/playback/next": "next",
                "/api/playback/previous": "previous",
            }
            if self.path in actions:
                accepted = self.agent.mpv.action(actions[self.path])
                self._json({"accepted": accepted, "state": self.agent.state()})
                return
            if self.path == "/internal/airplay/begin":
                self.agent.handle_airplay(True)
                self._json({"ok": True})
                return
            if self.path == "/internal/airplay/end":
                self.agent.handle_airplay(False)
                self._json({"ok": True})
                return
            if self.path == "/api/config":
                self.agent.configure(self._body())
                self._json(self.agent.config.public())
                return
            if self.path == "/api/playback/volume":
                value = self._body().get("volume_percent")
                if not isinstance(value, int) or not 0 <= value <= 100:
                    raise ValueError("volume inválido")
                self.agent.config.volume_percent = value
                self.agent.config.save(self.agent.config_path)
                self.agent.mpv.set_volume(value)
                self._json({"ok": True, "state": self.agent.state()})
                return
            self._json({"detail": "não encontrado"}, 404)
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            self._json({"detail": str(exc)[:500]}, 400)

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.info("%s %s", self.address_string(), format % args)


class AgentServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], agent: Agent):
        super().__init__(address, Handler)
        self.agent = agent


def main() -> int:
    parser = argparse.ArgumentParser(description="TecnoHead Áudio Local — player Raspberry")
    parser.add_argument("--config", default="/etc/tecnohead-audio-player/config.json")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    agent = Agent(Path(args.config))
    scheduler = threading.Thread(target=agent.run_scheduler, name="tecnohead-scheduler", daemon=True)
    scheduler.start()
    server = AgentServer((agent.config.bind_address, agent.config.http_port), agent)

    def stop(*_signals: int) -> None:
        server.shutdown()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    LOGGER.info("TecnoHead player iniciado: %s", agent.config.display_name)
    try:
        server.serve_forever()
    finally:
        agent.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
