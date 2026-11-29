"""Doorbell triggers and live-view sessions for opted-in browsers."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import uuid4

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import DOMAIN

DEFAULT_DOORBELL_TIMEOUT = 60
DOORBELL_SESSION_SIGNAL = f"{DOMAIN}_doorbell_session"
DOORBELL_ENTITY_DOMAINS = {
    "doorbell_trigger_entity": {"binary_sensor", "event"},
    "doorbell_camera_entity": {"camera"},
    "doorbell_presence_entity": {"binary_sensor"},
}
DOORBELL_CONFIG_KEYS = {*DOORBELL_ENTITY_DOMAINS, "doorbell_timeout"}


@dataclass(frozen=True, slots=True)
class DoorbellConfig:
    """Shared entities and fallback timeout."""

    trigger: str
    camera: str
    presence: str = ""
    timeout: int = DEFAULT_DOORBELL_TIMEOUT


@dataclass(slots=True)
class DoorbellSession:
    """A live view on one browser, tracked while its tab is disconnected."""

    id: str
    camera: str
    presence_confirmed: bool = False
    expires_at: datetime | None = None
    cancel_timeout: CALLBACK_TYPE | None = None

    def payload(self) -> dict:
        """Return the data needed to present the current session."""
        remaining = self.expires_at - dt_util.utcnow() if self.expires_at else None
        return {
            "id": self.id,
            "camera": self.camera,
            "timeout_remaining_ms": (
                max(0, int(remaining.total_seconds() * 1000)) if remaining is not None else None
            ),
        }


class DoorbellRuntime:
    """Listen to Home Assistant entities and manage per-browser doorbell sessions."""

    def __init__(self, hass: HomeAssistant, session_changed: Callable[[str, dict, bool], None]):
        self.hass = hass
        self._session_changed = session_changed
        self._config: DoorbellConfig | None = None
        self._clients: dict[str, dict] = {}
        self._sessions: dict[str, DoorbellSession] = {}
        self._unsubscribe: CALLBACK_TYPE | None = None
        self._last_ring: datetime | None = None

    @callback
    def configure(self, config: DoorbellConfig | None, clients: dict[str, dict]) -> None:
        """Update subscriptions and remove sessions for disabled browsers."""
        previous_clients = self._clients
        config_changed = config != self._config
        if self._unsubscribe and (config_changed or not clients):
            self._unsubscribe()
            self._unsubscribe = None
        for client_id in tuple(self._sessions):
            if config_changed or client_id not in clients:
                self._close(client_id, previous_clients[client_id])

        self._clients = clients if config else {}
        self._config = config
        if not self._unsubscribe and config and clients:
            self._last_ring = dt_util.utcnow()
            entities = [config.trigger]
            if config.presence:
                entities.append(config.presence)
            self._unsubscribe = async_track_state_change_event(
                self.hass, entities, self._state_changed
            )

    @callback
    def is_active(self, client_id: str | None) -> bool:
        return client_id in self._sessions

    @callback
    def current_session(self, client_id: str) -> dict | None:
        """Return a snapshot of the browser's current session."""
        session = self._sessions.get(client_id)
        return session.payload() if session else None

    @callback
    def dismiss(self, client_id: str, session_id: str, can_read: Callable[[str], bool]) -> None:
        """Dismiss the requested session if it still belongs to the browser."""
        session = self._sessions.get(client_id)
        if session and session.id == session_id and can_read(session.camera):
            self._close(client_id, self._clients[client_id])

    @callback
    def _publish(self, client_id: str, session: DoorbellSession | None) -> None:
        async_dispatcher_send(
            self.hass,
            f"{DOORBELL_SESSION_SIGNAL}_{client_id}",
            session.payload() if session else None,
        )

    @callback
    def _state_changed(self, event: Event) -> None:
        config = self._config
        if not config:
            return
        new_state = event.data["new_state"]
        old_state = event.data["old_state"]
        if event.data["entity_id"] == config.trigger:
            if not new_state:
                return
            if config.trigger.startswith("event."):
                if new_state.attributes.get("event_type") != "ring":
                    return
                timestamp = dt_util.parse_datetime(new_state.state)
                if not timestamp or not timestamp.tzinfo:
                    return
                if self._last_ring and timestamp <= self._last_ring:
                    return
                self._last_ring = timestamp
            elif not old_state or old_state.state != "off" or new_state.state != "on":
                return
            self._ring(config)
        else:
            self._presence_changed(config, new_state.state if new_state else None)

    @callback
    def _ring(self, config: DoorbellConfig) -> None:
        presence = self.hass.states.get(config.presence) if config.presence else None
        for client_id, device_config in self._clients.items():
            previous = self._sessions.get(client_id)
            if previous:
                self._cancel_timeout(previous)
            session = DoorbellSession(uuid4().hex, config.camera)
            self._sessions[client_id] = session
            if presence and presence.state == "on":
                session.presence_confirmed = True
            else:
                self._start_timeout(client_id, session, config.timeout)
            self._publish(client_id, session)
            self._session_changed(client_id, device_config, True)

    @callback
    def _presence_changed(self, config: DoorbellConfig, state: str | None) -> None:
        for client_id, session in tuple(self._sessions.items()):
            if state == "on":
                session.presence_confirmed = True
                self._cancel_timeout(session)
                self._publish(client_id, session)
            elif state == "off" and session.presence_confirmed:
                self._close(client_id, self._clients[client_id])
            elif state != "off" and not session.cancel_timeout:
                self._start_timeout(client_id, session, config.timeout)
                self._publish(client_id, session)

    @callback
    def _start_timeout(self, client_id: str, session: DoorbellSession, timeout: int) -> None:
        session.expires_at = dt_util.utcnow() + timedelta(seconds=timeout)
        session.cancel_timeout = async_call_later(
            self.hass, timeout, partial(self._expire, client_id, session.id)
        )

    @callback
    def _cancel_timeout(self, session: DoorbellSession) -> None:
        if session.cancel_timeout:
            session.cancel_timeout()
        session.cancel_timeout = None
        session.expires_at = None

    @callback
    def _expire(self, client_id: str, session_id: str, _now: datetime) -> None:
        session = self._sessions.get(client_id)
        if session and session.id == session_id and session.cancel_timeout:
            session.cancel_timeout = None
            self._close(client_id, self._clients[client_id])

    @callback
    def _close(self, client_id: str, config: dict) -> None:
        self._cancel_timeout(self._sessions.pop(client_id))
        self._publish(client_id, None)
        self._session_changed(client_id, config, False)
