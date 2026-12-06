from __future__ import annotations

import httpx

from app.models import AppConfig
from app.settings import EventLog, redact_text


class RaspberryError(RuntimeError):
    """A local Raspberry player could not be reached or accepted a command."""


class RaspberryClient:
    """Small authenticated HTTP bridge to the local Raspberry player."""

    def __init__(self, config: AppConfig, events: EventLog):
        self.config = config
        self.events = events
        self.last_error: str | None = None
        self.last_state: dict | None = None

    @property
    def raspberry_config(self):
        return self.config.raspberry

    @property
    def base_url(self) -> str:
        return f"http://{self.raspberry_config.host}:{self.raspberry_config.port}"

    @property
    def enabled(self) -> bool:
        return self.raspberry_config.enabled

    def update_config(self, config: AppConfig) -> None:
        self.config = config

    def _headers(self, *, authenticated: bool) -> dict[str, str]:
        if not authenticated:
            return {}
        token = self.raspberry_config.control_token.strip()
        if not token:
            raise RaspberryError("token de controle do Raspberry não configurado")
        return {"X-TecnoHead-Token": token}

    def _remember_error(self, exc: Exception) -> None:
        message = redact_text(str(exc))[:500] or "falha de comunicação com o Raspberry"
        if message != self.last_error:
            self.events.append("raspberry_unreachable", "não foi possível comunicar com o player Áudio lavabo", error=message)
        self.last_error = message

    async def _request(self, method: str, path: str, *, payload: dict | None = None, authenticated: bool = False) -> dict:
        if not self.enabled:
            raise RaspberryError("player Raspberry desabilitado")
        try:
            async with httpx.AsyncClient(timeout=self.raspberry_config.timeout_seconds, follow_redirects=False) as client:
                response = await client.request(method, self.base_url + path, headers=self._headers(authenticated=authenticated), json=payload)
                response.raise_for_status()
                value = response.json() if response.content else {}
            if not isinstance(value, dict):
                raise RaspberryError("resposta inválida do player Raspberry")
            self.last_error = None
            return value
        except (httpx.HTTPError, ValueError, RaspberryError) as exc:
            self._remember_error(exc)
            if isinstance(exc, RaspberryError):
                raise
            raise RaspberryError("falha de comunicação com o player Raspberry") from exc

    async def state(self) -> dict:
        value = await self._request("GET", "/api/state")
        self.last_state = value
        return value

    async def command(self, action: str) -> dict:
        value = await self._request("POST", "/api/playback/action", payload={"action": action}, authenticated=True)
        state = value.get("state")
        if isinstance(state, dict):
            self.last_state = {"ok": True, **state}
        return value

    async def set_volume(self, volume_percent: int) -> dict:
        value = await self._request("POST", "/api/playback/volume", payload={"volume_percent": volume_percent}, authenticated=True)
        state = value.get("state")
        if isinstance(state, dict):
            self.last_state = {"ok": True, **state}
        return value

    async def sync(self) -> dict:
        value = await self._request("POST", "/api/sync", authenticated=True)
        state = value.get("state")
        if isinstance(state, dict):
            self.last_state = {"ok": True, **state}
        return value
