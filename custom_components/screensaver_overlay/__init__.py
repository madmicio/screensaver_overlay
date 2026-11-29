"""Screensaver Overlay integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import partial
import logging
import math
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientTimeout
from homeassistant.components import frontend, panel_custom
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

try:
    from homeassistant.components.http import StaticPathConfig
except ImportError:
    StaticPathConfig = None

from .browser_store import (
    async_load_browser_data,
    build_effective_config,
    build_entry_config,
)
from .const import (
    ADAPTIVE_BRIGHTNESS_FILTER_NEW_WEIGHT,
    ADAPTIVE_BRIGHTNESS_FILTER_OLD_WEIGHT,
    ADAPTIVE_BRIGHTNESS_UPDATE_THRESHOLD,
    BRIGHTNESS_MODE_COMPANION,
    BRIGHTNESS_MODE_DISABLED,
    BRIGHTNESS_MODE_FULLY,
    BRIGHTNESS_MODES,
    BRIGHTNESS_STRATEGIES,
    BRIGHTNESS_STRATEGY_ADAPTIVE,
    BRIGHTNESS_STRATEGY_FIXED,
    BRIGHTNESS_STRATEGY_LOGARITHMIC,
    BRIGHTNESS_STRATEGY_PERCENTAGE,
    BRIGHTNESS_WAKE_REAPPLY_DELAY,
    BRIGHTNESS_WAKE_REAPPLY_INTERVAL,
    BRIGHTNESS_WAKE_REAPPLY_MAX_ATTEMPTS,
    CONF_BRIGHTNESS_MODE,
    CONF_BRIGHTNESS_LOGARITHMIC_MIN_VALUE,
    CONF_BRIGHTNESS_REDUCTION_PERCENTAGE,
    CONF_BRIGHTNESS_SCREEN_VALUE,
    CONF_BRIGHTNESS_SCREENSAVER_VALUE,
    CONF_BRIGHTNESS_STRATEGY,
    CONF_ADAPTIVE_AMBIENT_LIGHT_SENSOR,
    CONF_ADAPTIVE_CALIBRATION_BRIGHTNESS,
    CONF_ADAPTIVE_CALIBRATION_LUX,
    CONF_ADAPTIVE_GAMMA,
    CONF_ADAPTIVE_SCREENSAVER_OFFSET,
    CONF_ADAPTIVE_UPDATE_INTERVAL,
    CONF_COMPANION_BRIGHTNESS_SENSOR,
    CONF_COMPANION_NOTIFY_SERVICE,
    CONF_FULLY_HOST,
    CONF_FULLY_PASSWORD,
    CONF_FULLY_PORT,
    CONF_FULLY_USE_HTTPS,
    CONF_MOTION_SENSOR,
    CONF_RESTORE_AUTO_BRIGHTNESS,
    CONF_SCREEN_OFF_TIMEOUT,
    CONF_SCREEN_SWITCH,
    DEFAULT_BRIGHTNESS_MODE,
    DEFAULT_BRIGHTNESS_LOGARITHMIC_MIN_VALUE,
    DEFAULT_BRIGHTNESS_REDUCTION_PERCENTAGE,
    DEFAULT_BRIGHTNESS_SCREEN_VALUE,
    DEFAULT_BRIGHTNESS_SCREENSAVER_VALUE,
    DEFAULT_BRIGHTNESS_STRATEGY,
    DEFAULT_ADAPTIVE_GAMMA,
    DEFAULT_ADAPTIVE_SCREENSAVER_OFFSET,
    DEFAULT_ADAPTIVE_UPDATE_INTERVAL,
    DEFAULT_FULLY_PORT,
    DEFAULT_FULLY_TIMEOUT,
    DEFAULT_FULLY_USE_HTTPS,
    DOMAIN,
    FRONTEND_URL,
    PANEL_ELEMENT,
    PANEL_PATH,
    PANEL_URL,
    STATIC_URL_PATH,
)
from .doorbell import DEFAULT_DOORBELL_TIMEOUT, DoorbellConfig, DoorbellRuntime
from .websocket_api import async_register_websocket_api

_LOGGER = logging.getLogger(__name__)
FRONTEND_REGISTERED = "_frontend_registered"
PANEL_REGISTERED = "_panel_registered"
WEBSOCKET_REGISTERED = "_websocket_registered"
ENTITY_LIST_CONFIG_KEYS = ("calendars", "value_entities")
PLATFORMS = (Platform.BINARY_SENSOR,)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@callback
def _normalize_entity_list(value) -> list[str]:
    """Normalize entity-list config values."""
    if isinstance(value, list):
        items = value
    elif isinstance(value, str):
        items = value.replace(",", "\n").splitlines()
    else:
        items = []

    normalized = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("entity") or item.get("value")
        item = str(item or "").strip()
        if item:
            normalized.append(item)
    return normalized


@callback
def _normalize_status_icon_list(value) -> list[dict[str, str]]:
    """Normalize status icon entries while preserving optional icon overrides."""
    if isinstance(value, list):
        items = value
    elif isinstance(value, str):
        items = value.replace(",", "\n").splitlines()
    else:
        items = []

    normalized = []
    for item in items:
        if isinstance(item, dict):
            entity = str(item.get("entity") or item.get("value") or "").strip()
            icon = str(item.get("icon") or "").strip()
        else:
            entity = str(item or "").strip()
            icon = ""
        if entity:
            entry = {"entity": entity}
            if icon:
                entry["icon"] = icon
            normalized.append(entry)
    return normalized


@dataclass(slots=True)
class BrightnessSnapshot:
    """Brightness values for one overlay cycle."""

    mode: str
    overlay_value: float
    restore_value: float | None = None


@dataclass(slots=True)
class ClientRuntimeState:
    """Runtime state for one browser client."""

    active: bool = False
    screen_sleeping: bool = False
    config: dict | None = None
    screen_off_unsub: CALLBACK_TYPE | None = None
    motion_unsub: CALLBACK_TYPE | None = None
    brightness_reapply_unsub: CALLBACK_TYPE | None = None
    brightness_reapply_attempts: int = 0
    active_brightness_snapshot: BrightnessSnapshot | None = None
    adaptive_unsub: CALLBACK_TYPE | None = None
    adaptive_filtered_lux: float | None = None
    adaptive_last_applied_value: float | None = None
    screen_power_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    doorbell_wake_task: asyncio.Task | None = None


class ScreensaverOverlayRuntime:
    """Runtime controller for screen switch and motion wake behavior."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize runtime controller."""
        self.hass = hass
        self.entry = entry
        self._client_states: dict[str, ClientRuntimeState] = {}
        self._state_listeners: list[CALLBACK_TYPE] = []
        self.doorbell = DoorbellRuntime(hass, self._doorbell_session_changed)

    async def async_refresh_doorbell(self, browser_data: dict | None = None) -> None:
        """Apply shared entities and the current browser opt-ins."""
        config = build_entry_config(self.entry)
        trigger = config.get("doorbell_trigger_entity")
        camera = config.get("doorbell_camera_entity")
        if not trigger or not camera:
            self.doorbell.configure(None, {})
            return

        if browser_data is None:
            browser_data = await async_load_browser_data(self.hass)
        clients = {}
        for client_id, client in browser_data["clients"].items():
            if client["doorbell_enabled"]:
                clients[client_id] = build_effective_config(
                    config,
                    browser_data,
                    client_id,
                    include_device_config=True,
                    allow_disabled_client=True,
                )
        self.doorbell.configure(
            DoorbellConfig(
                trigger,
                camera,
                config.get("doorbell_presence_entity") or "",
                config.get("doorbell_timeout") or DEFAULT_DOORBELL_TIMEOUT,
            ),
            clients,
        )

    @callback
    def _doorbell_session_changed(self, client_id: str, config: dict, active: bool) -> None:
        state = self._state_for(client_id)
        if active:
            self._cancel_screen_off(state)
            if self._has_screen_control(config) and state.doorbell_wake_task is None:
                state.doorbell_wake_task = self.hass.async_create_task(
                    self._async_wake_for_doorbell(client_id, state, config)
                )
            return

        if state.doorbell_wake_task is not None:
            state.doorbell_wake_task.cancel()
            state.doorbell_wake_task = None
        if state.config and not state.screen_sleeping:
            self._schedule_screen_off(client_id, state)

    async def _async_wake_for_doorbell(
        self, client_id: str, state: ClientRuntimeState, config: dict
    ) -> None:
        """Wake a sleeping display even if its webview is suspended."""
        try:
            async with state.screen_power_lock:
                screen_switch = self._screen_switch(config)
                switch_state = self.hass.states.get(screen_switch) if screen_switch else None
                fully_rest = self._has_fully_rest_config(config)
                screen_on = bool(switch_state and switch_state.state == "on")
                fully_saver_on = False
                if not state.screen_sleeping and fully_rest:
                    info = await self._async_read_fully_device_info(config)
                    if isinstance(info, dict):
                        power = info.get("screenOn", info.get("isScreenOn"))
                        if power is not None:
                            screen_on = power in (True, "true", "on")
                        fully_saver_on = info.get(
                            "isInScreensaver", info.get("currentFragment") == "screensaver"
                        ) in (True, "true", "on")
                if state.screen_sleeping:
                    screen_on = False

                if not screen_on:
                    await self._async_set_screen_power(config, True)
                state.screen_sleeping = False
                if fully_rest and (not screen_on or fully_saver_on):
                    await self._async_restore_fully_after_screen_wake(config)
        except HomeAssistantError:
            _LOGGER.exception("Could not wake browser %s for the doorbell", client_id)
        finally:
            if state.doorbell_wake_task is asyncio.current_task():
                state.doorbell_wake_task = None

    @property
    def config(self) -> dict:
        """Return merged entry data and options."""
        config = {**self.entry.data, **self.entry.options}
        for key in ENTITY_LIST_CONFIG_KEYS:
            data_values = _normalize_entity_list(self.entry.data.get(key))
            option_values = _normalize_entity_list(self.entry.options.get(key))
            config[key] = option_values or data_values
        data_status_icons = _normalize_status_icon_list(
            self.entry.data.get("status_icon_entities")
        )
        option_status_icons = _normalize_status_icon_list(
            self.entry.options.get("status_icon_entities")
        )
        config["status_icon_entities"] = option_status_icons or data_status_icons
        return config

    def _state_for(self, client_id: str | None) -> ClientRuntimeState:
        """Return runtime state for a browser client."""
        key = str(client_id or "default").strip() or "default"
        if key not in self._client_states:
            self._client_states[key] = ClientRuntimeState()
        return self._client_states[key]

    @callback
    def is_overlay_active(self, client_id: str | None) -> bool:
        """Return whether the overlay is active for a browser client."""
        return self._state_for(client_id).active

    @callback
    def async_subscribe_state_changes(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Subscribe to overlay runtime state changes."""
        self._state_listeners.append(listener)

        @callback
        def unsubscribe() -> None:
            if listener in self._state_listeners:
                self._state_listeners.remove(listener)

        return unsubscribe

    @callback
    def _async_notify_state_listeners(self) -> None:
        """Notify entities that expose overlay runtime state."""
        for listener in list(self._state_listeners):
            listener()

    def _screen_switch(self, config: dict) -> str | None:
        """Return configured screen switch."""
        return config.get(CONF_SCREEN_SWITCH)

    def _has_screen_control(self, config: dict) -> bool:
        """Return whether the config can turn the screen on/off."""
        return bool(self._screen_switch(config)) or self._has_fully_rest_config(config)

    def _companion_notify_service(self, config: dict) -> str | None:
        """Return configured Companion App notify service."""
        service = str(config.get(CONF_COMPANION_NOTIFY_SERVICE) or "").strip()
        if not service:
            return None
        return service if "." in service else f"notify.{service}"

    def _companion_brightness_sensor(self, config: dict) -> str | None:
        """Return configured Companion App brightness sensor."""
        return config.get(CONF_COMPANION_BRIGHTNESS_SENSOR)

    def _motion_sensor(self, config: dict) -> str | None:
        """Return configured motion sensor."""
        return config.get(CONF_MOTION_SENSOR)

    def _brightness_mode(self, config: dict) -> str:
        """Return configured brightness mode."""
        mode = config.get(CONF_BRIGHTNESS_MODE)
        if mode in BRIGHTNESS_MODES:
            return mode
        return DEFAULT_BRIGHTNESS_MODE

    def _brightness_strategy(self, config: dict) -> str:
        """Return configured brightness strategy."""
        strategy = config.get(CONF_BRIGHTNESS_STRATEGY)
        if strategy in BRIGHTNESS_STRATEGIES:
            return strategy
        return DEFAULT_BRIGHTNESS_STRATEGY

    def _brightness_reduction_percentage(self, config: dict) -> float:
        """Return configured overlay brightness reduction percentage."""
        try:
            value = float(
                config.get(
                    CONF_BRIGHTNESS_REDUCTION_PERCENTAGE,
                    DEFAULT_BRIGHTNESS_REDUCTION_PERCENTAGE,
                )
            )
        except (TypeError, ValueError):
            return DEFAULT_BRIGHTNESS_REDUCTION_PERCENTAGE
        return min(max(value, 0), 100)

    def _brightness_logarithmic_min_value(self, config: dict) -> float:
        """Return minimum target brightness for logarithmic reduction."""
        return self._clamp_brightness_value(
            config.get(
                CONF_BRIGHTNESS_LOGARITHMIC_MIN_VALUE,
                DEFAULT_BRIGHTNESS_LOGARITHMIC_MIN_VALUE,
            ),
            DEFAULT_BRIGHTNESS_LOGARITHMIC_MIN_VALUE,
        )

    def _brightness_screen_value(self, config: dict) -> float:
        """Return fixed dashboard brightness value."""
        return self._clamp_brightness_value(
            config.get(CONF_BRIGHTNESS_SCREEN_VALUE, DEFAULT_BRIGHTNESS_SCREEN_VALUE),
            DEFAULT_BRIGHTNESS_SCREEN_VALUE,
        )

    def _brightness_screensaver_value(self, config: dict) -> float:
        """Return fixed screensaver brightness value."""
        return self._clamp_brightness_value(
            config.get(
                CONF_BRIGHTNESS_SCREENSAVER_VALUE,
                DEFAULT_BRIGHTNESS_SCREENSAVER_VALUE,
            ),
            DEFAULT_BRIGHTNESS_SCREENSAVER_VALUE,
        )

    def _restore_auto_brightness(self, config: dict) -> bool:
        """Return whether automatic brightness should be restored after overlay."""
        return bool(config.get(CONF_RESTORE_AUTO_BRIGHTNESS))

    def _adaptive_ambient_light_sensor(self, config: dict) -> str | None:
        """Return configured adaptive ambient light sensor."""
        sensor = str(config.get(CONF_ADAPTIVE_AMBIENT_LIGHT_SENSOR) or "").strip()
        return sensor or None

    def _adaptive_screensaver_offset(self, config: dict) -> float:
        """Return adaptive screensaver brightness offset."""
        return self._clamp_brightness_value(
            config.get(
                CONF_ADAPTIVE_SCREENSAVER_OFFSET,
                DEFAULT_ADAPTIVE_SCREENSAVER_OFFSET,
            ),
            DEFAULT_ADAPTIVE_SCREENSAVER_OFFSET,
        )

    def _adaptive_update_interval(self, config: dict) -> int:
        """Return adaptive brightness update interval in seconds."""
        try:
            value = int(
                config.get(
                    CONF_ADAPTIVE_UPDATE_INTERVAL,
                    DEFAULT_ADAPTIVE_UPDATE_INTERVAL,
                )
            )
        except (TypeError, ValueError):
            value = DEFAULT_ADAPTIVE_UPDATE_INTERVAL
        return max(value, 5)

    def _adaptive_gamma(self, config: dict) -> float:
        """Return adaptive brightness response gamma."""
        try:
            value = float(config.get(CONF_ADAPTIVE_GAMMA, DEFAULT_ADAPTIVE_GAMMA))
        except (TypeError, ValueError):
            value = DEFAULT_ADAPTIVE_GAMMA
        return min(max(value, 0.1), 1)

    def _adaptive_calibration_lux(self, config: dict) -> float | None:
        """Return adaptive calibration lux."""
        return self._positive_float(config.get(CONF_ADAPTIVE_CALIBRATION_LUX))

    def _adaptive_calibration_brightness(self, config: dict) -> float | None:
        """Return adaptive calibration screen brightness."""
        value = self._positive_float(config.get(CONF_ADAPTIVE_CALIBRATION_BRIGHTNESS))
        if value is None:
            return None
        return self._clamp_adaptive_brightness_value(value)

    def _fully_host(self, config: dict) -> str | None:
        """Return configured Fully Kiosk host."""
        host = str(config.get(CONF_FULLY_HOST) or "").strip().rstrip("/")
        return host or None

    def _fully_port(self, config: dict) -> int:
        """Return configured Fully Kiosk Remote Admin port."""
        try:
            return int(config.get(CONF_FULLY_PORT) or DEFAULT_FULLY_PORT)
        except (TypeError, ValueError):
            return DEFAULT_FULLY_PORT

    def _fully_password(self, config: dict) -> str | None:
        """Return configured Fully Kiosk Remote Admin password."""
        password = str(config.get(CONF_FULLY_PASSWORD) or "").strip()
        return password or None

    def _fully_use_https(self, config: dict) -> bool:
        """Return whether Fully Kiosk REST should use HTTPS."""
        return bool(config.get(CONF_FULLY_USE_HTTPS, DEFAULT_FULLY_USE_HTTPS))

    def _has_fully_rest_config(self, config: dict) -> bool:
        """Return whether Fully Kiosk REST is configured enough for commands."""
        return bool(self._fully_host(config) and self._fully_password(config))

    def _screen_off_timeout(self, config: dict) -> int:
        """Return screen off timeout in seconds."""
        try:
            return int(config.get(CONF_SCREEN_OFF_TIMEOUT) or 0)
        except (TypeError, ValueError):
            return 0

    async def async_client_config_updated(
        self, client_id: str | None, config: dict | None
    ) -> None:
        """Handle an updated browser client device config."""
        state = self._state_for(client_id)
        state.config = config
        if config is None or not self._uses_adaptive_brightness(config):
            self._cancel_adaptive_brightness_loop(state)
            return

        state.active_brightness_snapshot = None
        self._cancel_overlay_brightness_reapply(state)
        await self._async_set_auto_brightness(
            config, self._brightness_mode(config), False
        )
        await self._async_apply_adaptive_brightness(client_id, state)
        self._schedule_adaptive_brightness_loop(client_id, state)

    async def async_client_removed(self, client_id: str | None) -> None:
        """Cancel runtime state for a removed or disabled client."""
        state = self._state_for(client_id)
        state.active = False
        state.screen_sleeping = False
        self._cancel_screen_off(state)
        self._remove_motion_listener(state)
        self._cancel_overlay_brightness_reapply(state)
        self._cancel_adaptive_brightness_loop(state)
        self._async_notify_state_listeners()

    async def async_calibrate_adaptive_brightness(self, config: dict) -> dict:
        """Read current lux and brightness for adaptive brightness calibration."""
        mode = self._brightness_mode(config)
        if mode == BRIGHTNESS_MODE_DISABLED:
            raise HomeAssistantError("Brightness control is disabled")

        lux = await self._async_read_ambient_lux(config)
        if lux is None or lux <= 0:
            raise HomeAssistantError("Unable to read a valid ambient light value")

        brightness = await self._async_read_current_brightness(config, mode)
        if brightness is None:
            raise HomeAssistantError("Unable to read current screen brightness")

        return {
            "lux": lux,
            "brightness": self._clamp_adaptive_brightness_value(brightness),
        }

    async def async_overlay_shown(
        self, client_id: str | None = None, config: dict | None = None
    ) -> None:
        """Handle overlay shown in frontend."""
        state = self._state_for(client_id)
        state.config = config or self.config
        if self._uses_adaptive_brightness(state.config):
            state.active = True
            state.active_brightness_snapshot = None
            self._cancel_overlay_brightness_reapply(state)
            await self._async_set_auto_brightness(
                state.config, self._brightness_mode(state.config), False
            )
            await self._async_apply_adaptive_brightness(client_id, state)
            self._schedule_adaptive_brightness_loop(client_id, state)
            self._async_notify_state_listeners()
            self._ensure_motion_listener(client_id, state)
            self._schedule_screen_off(client_id, state)
            return

        if not state.active:
            self._cancel_overlay_brightness_reapply(state)
            await self._async_apply_overlay_brightness(state)
        else:
            await self._async_reapply_overlay_brightness(state)
            self._schedule_overlay_brightness_reapply(state)
        state.active = True
        self._async_notify_state_listeners()
        self._ensure_motion_listener(client_id, state)
        self._schedule_screen_off(client_id, state)

    async def async_overlay_hidden(
        self, client_id: str | None = None, config: dict | None = None
    ) -> None:
        """Handle overlay hidden in frontend."""
        state = self._state_for(client_id)
        if config is not None:
            state.config = config
        elif state.config is None:
            state.config = self.config
        state.active = False
        state.screen_sleeping = False
        self._cancel_screen_off(state)
        self._remove_motion_listener(state)
        self._cancel_overlay_brightness_reapply(state)
        self._async_notify_state_listeners()
        if self._uses_adaptive_brightness(state.config):
            await self._async_apply_adaptive_brightness(client_id, state, force=True)
            self._schedule_adaptive_brightness_loop(client_id, state)
            return

        await self._async_restore_screen_brightness(state)

    async def async_unload(self) -> None:
        """Unload runtime listeners and timers."""
        self.doorbell.configure(None, {})
        for state in list(self._client_states.values()):
            state.active = False
            state.screen_sleeping = False
            self._cancel_screen_off(state)
            self._remove_motion_listener(state)
            self._cancel_overlay_brightness_reapply(state)
            self._cancel_adaptive_brightness_loop(state)
        self._async_notify_state_listeners()

    @callback
    def _cancel_screen_off(self, state: ClientRuntimeState) -> None:
        if state.screen_off_unsub is not None:
            state.screen_off_unsub()
            state.screen_off_unsub = None

    @callback
    def _schedule_screen_off(
        self, client_id: str | None, state: ClientRuntimeState
    ) -> None:
        self._cancel_screen_off(state)

        config = state.config or self.config
        screen_off_timeout = self._screen_off_timeout(config)

        if (
            not state.active
            or self.doorbell.is_active(client_id)
            or not self._has_screen_control(config)
            or screen_off_timeout <= 0
        ):
            return

        if not self._motion_allows_screen_off(config):
            return

        state.screen_off_unsub = async_call_later(
            self.hass,
            screen_off_timeout,
            partial(self._async_turn_screen_off, client_id),
        )

    async def _async_turn_screen_off(self, client_id: str | None, now) -> None:
        state = self._state_for(client_id)
        state.screen_off_unsub = None
        async with state.screen_power_lock:
            config = state.config or self.config
            if not state.active or self.doorbell.is_active(client_id):
                return
            if (
                not self._has_screen_control(config)
                or not self._motion_allows_screen_off(config)
            ):
                return

            self.hass.bus.async_fire(
                f"{DOMAIN}_screen_sleep",
                {
                    "client_id": str(client_id or ""),
                    "screen_control": "fully_rest"
                    if self._has_fully_rest_config(config)
                    else self._screen_switch(config),
                },
            )
            await asyncio.sleep(0.2)
            if not state.active or self.doorbell.is_active(client_id):
                return
            await self._async_set_screen_power(config, False)
            state.screen_sleeping = True

    @callback
    def _ensure_motion_listener(
        self, client_id: str | None, state: ClientRuntimeState
    ) -> None:
        config = state.config or self.config
        motion_sensor = self._motion_sensor(config)
        if state.motion_unsub is not None or not motion_sensor:
            return

        state.motion_unsub = async_track_state_change_event(
            self.hass,
            [motion_sensor],
            partial(self._async_motion_changed, client_id),
        )

    @callback
    def _remove_motion_listener(self, state: ClientRuntimeState) -> None:
        if state.motion_unsub is not None:
            state.motion_unsub()
            state.motion_unsub = None

    @callback
    def _motion_allows_screen_off(self, config: dict) -> bool:
        """Return whether the motion sensor allows turning the screen off."""
        motion_sensor = self._motion_sensor(config)
        if not motion_sensor:
            return True

        state = self.hass.states.get(motion_sensor)
        return state is not None and state.state == "off"

    async def _async_apply_overlay_brightness(self, state: ClientRuntimeState) -> None:
        """Build a brightness snapshot and apply screensaver brightness."""
        config = state.config or self.config
        mode = self._brightness_mode(config)
        if mode == BRIGHTNESS_MODE_DISABLED:
            return

        snapshot = await self._async_build_brightness_snapshot(config, mode)
        if snapshot is None:
            return

        state.active_brightness_snapshot = snapshot

        if self._restore_auto_brightness(config) and mode == BRIGHTNESS_MODE_COMPANION:
            await self._async_set_companion_auto_brightness(config, False)

        await self._async_set_brightness_value(config, snapshot.mode, snapshot.overlay_value)

    async def _async_restore_screen_brightness(self, state: ClientRuntimeState) -> None:
        """Restore brightness or automatic brightness after the overlay hides."""
        config = state.config or self.config
        snapshot = state.active_brightness_snapshot
        state.active_brightness_snapshot = None
        if snapshot is None:
            return

        if (
            self._brightness_strategy(config) != BRIGHTNESS_STRATEGY_FIXED
            and self._restore_auto_brightness(config)
        ):
            await self._async_set_auto_brightness(config, snapshot.mode, True)
            return

        if snapshot.restore_value is not None:
            await self._async_set_brightness_value(
                config, snapshot.mode, snapshot.restore_value
            )

    async def _async_reapply_overlay_brightness(
        self, state: ClientRuntimeState
    ) -> None:
        """Reapply screensaver brightness without changing the restore snapshot."""
        if not state.active:
            return

        config = state.config or self.config
        snapshot = state.active_brightness_snapshot
        if snapshot is None:
            return

        if self._restore_auto_brightness(config) and snapshot.mode == BRIGHTNESS_MODE_COMPANION:
            await self._async_set_companion_auto_brightness(config, False)

        await self._async_set_brightness_value(
            config, snapshot.mode, snapshot.overlay_value
        )

    @callback
    def _cancel_overlay_brightness_reapply(
        self, state: ClientRuntimeState
    ) -> None:
        """Cancel delayed screensaver brightness reapply."""
        if state.brightness_reapply_unsub is not None:
            state.brightness_reapply_unsub()
            state.brightness_reapply_unsub = None
        state.brightness_reapply_attempts = 0

    @callback
    def _schedule_overlay_brightness_reapply(
        self, state: ClientRuntimeState
    ) -> None:
        """Schedule screensaver brightness reapply after screen wake."""
        self._cancel_overlay_brightness_reapply(state)
        self._schedule_next_overlay_brightness_reapply(
            state, BRIGHTNESS_WAKE_REAPPLY_DELAY
        )

    @callback
    def _schedule_next_overlay_brightness_reapply(
        self, state: ClientRuntimeState, delay: int
    ) -> None:
        """Schedule the next screensaver brightness reapply attempt."""
        state.brightness_reapply_unsub = async_call_later(
            self.hass,
            delay,
            partial(self._async_reapply_overlay_brightness_after_wake, state),
        )

    async def _async_reapply_overlay_brightness_after_wake(
        self, state: ClientRuntimeState, now
    ) -> None:
        """Reapply screensaver brightness after the display has had time to wake."""
        state.brightness_reapply_unsub = None
        await self._async_reapply_overlay_brightness(state)
        if not state.active:
            return
        state.brightness_reapply_attempts += 1
        if state.brightness_reapply_attempts < BRIGHTNESS_WAKE_REAPPLY_MAX_ATTEMPTS:
            self._schedule_next_overlay_brightness_reapply(
                state, BRIGHTNESS_WAKE_REAPPLY_INTERVAL
            )

    async def _async_build_brightness_snapshot(
        self, config: dict, mode: str
    ) -> BrightnessSnapshot | None:
        """Build brightness values for the current overlay cycle."""
        strategy = self._brightness_strategy(config)
        if strategy == BRIGHTNESS_STRATEGY_ADAPTIVE:
            return None

        if strategy == BRIGHTNESS_STRATEGY_FIXED:
            return BrightnessSnapshot(
                mode=mode,
                overlay_value=self._brightness_screensaver_value(config),
                restore_value=self._brightness_screen_value(config),
            )

        current = await self._async_read_current_brightness(config, mode)
        if current is None:
            _LOGGER.warning("Unable to read current screen brightness for %s", mode)
            return None

        if strategy == BRIGHTNESS_STRATEGY_LOGARITHMIC:
            overlay_value = self._calculate_logarithmic_reduced_brightness(
                config, current
            )
        else:
            overlay_value = self._calculate_reduced_brightness(config, current)
        _LOGGER.debug(
            "Calculated overlay brightness from current=%s to target=%s",
            current,
            overlay_value,
        )
        return BrightnessSnapshot(
            mode=mode,
            overlay_value=overlay_value,
            restore_value=current,
        )

    @callback
    def _calculate_reduced_brightness(self, config: dict, current_value: float) -> float:
        """Calculate overlay brightness from current value and reduction percent."""
        multiplier = (100 - self._brightness_reduction_percentage(config)) / 100
        return self._clamp_brightness_value(current_value * multiplier)

    @callback
    def _calculate_logarithmic_reduced_brightness(
        self, config: dict, current_value: float
    ) -> float:
        """Calculate overlay brightness with stronger reduction at low values."""
        current_value = self._clamp_brightness_value(current_value)
        reduction = self._brightness_reduction_percentage(config) / 100
        normalized_log = math.log1p(current_value) / math.log1p(255)
        target = current_value * (1 - reduction) * normalized_log
        target = max(target, self._brightness_logarithmic_min_value(config))
        return self._clamp_brightness_value(target)

    @callback
    def _uses_adaptive_brightness(self, config: dict | None) -> bool:
        """Return whether config should use the adaptive brightness loop."""
        if not config:
            return False
        return (
            self._brightness_mode(config) != BRIGHTNESS_MODE_DISABLED
            and self._brightness_strategy(config) == BRIGHTNESS_STRATEGY_ADAPTIVE
        )

    @callback
    def _calculate_adaptive_dashboard_brightness(
        self, config: dict, lux: float
    ) -> float | None:
        """Calculate dashboard brightness from calibrated ambient lux."""
        calibration_lux = self._adaptive_calibration_lux(config)
        calibration_brightness = self._adaptive_calibration_brightness(config)
        if calibration_lux is None or calibration_brightness is None:
            return None

        lux = max(float(lux), 0)
        target = calibration_brightness * (
            lux / calibration_lux
        ) ** self._adaptive_gamma(config)
        return self._clamp_adaptive_brightness_value(target)

    @callback
    def _calculate_adaptive_target_brightness(
        self, config: dict, lux: float, overlay_active: bool
    ) -> float | None:
        """Calculate adaptive brightness for dashboard or overlay state."""
        dashboard = self._calculate_adaptive_dashboard_brightness(config, lux)
        if dashboard is None:
            return None
        if overlay_active:
            dashboard -= self._adaptive_screensaver_offset(config)
        return self._clamp_adaptive_brightness_value(dashboard)

    async def _async_apply_adaptive_brightness(
        self,
        client_id: str | None,
        state: ClientRuntimeState,
        force: bool = False,
    ) -> None:
        """Read ambient light, calculate adaptive brightness, and apply it."""
        config = state.config or self.config
        if not self._uses_adaptive_brightness(config):
            self._cancel_adaptive_brightness_loop(state)
            return

        lux = await self._async_read_ambient_lux(config)
        if lux is None:
            _LOGGER.debug("Unable to read ambient light for adaptive brightness")
            return

        if state.adaptive_filtered_lux is None:
            state.adaptive_filtered_lux = lux
        else:
            state.adaptive_filtered_lux = (
                state.adaptive_filtered_lux * ADAPTIVE_BRIGHTNESS_FILTER_OLD_WEIGHT
                + lux * ADAPTIVE_BRIGHTNESS_FILTER_NEW_WEIGHT
            )

        target = self._calculate_adaptive_target_brightness(
            config, state.adaptive_filtered_lux, state.active
        )
        if target is None:
            _LOGGER.debug(
                "Adaptive brightness is not calibrated for client %s",
                client_id or "default",
            )
            return

        if (
            not force
            and state.adaptive_last_applied_value is not None
            and abs(target - state.adaptive_last_applied_value)
            < ADAPTIVE_BRIGHTNESS_UPDATE_THRESHOLD
        ):
            return

        mode = self._brightness_mode(config)
        await self._async_set_brightness_value(config, mode, target)
        state.adaptive_last_applied_value = target

    @callback
    def _schedule_adaptive_brightness_loop(
        self, client_id: str | None, state: ClientRuntimeState
    ) -> None:
        """Schedule the next adaptive brightness update."""
        if not self._uses_adaptive_brightness(state.config):
            self._cancel_adaptive_brightness_loop(state)
            return
        if state.adaptive_unsub is not None:
            return

        state.adaptive_unsub = async_call_later(
            self.hass,
            self._adaptive_update_interval(state.config or self.config),
            partial(self._async_adaptive_brightness_tick, client_id),
        )

    async def _async_adaptive_brightness_tick(
        self, client_id: str | None, now
    ) -> None:
        """Run one adaptive brightness loop tick and reschedule."""
        state = self._state_for(client_id)
        state.adaptive_unsub = None
        if not self._uses_adaptive_brightness(state.config):
            self._cancel_adaptive_brightness_loop(state)
            return

        await self._async_apply_adaptive_brightness(client_id, state)
        self._schedule_adaptive_brightness_loop(client_id, state)

    @callback
    def _cancel_adaptive_brightness_loop(self, state: ClientRuntimeState) -> None:
        """Cancel adaptive brightness loop and reset transient filter state."""
        if state.adaptive_unsub is not None:
            state.adaptive_unsub()
            state.adaptive_unsub = None
        state.adaptive_filtered_lux = None
        state.adaptive_last_applied_value = None

    async def _async_read_current_brightness(
        self, config: dict, mode: str
    ) -> float | None:
        """Read current brightness from the configured mode."""
        if mode == BRIGHTNESS_MODE_FULLY:
            return await self._async_read_fully_brightness(config)

        if mode == BRIGHTNESS_MODE_COMPANION:
            source = self._companion_brightness_sensor(config)
            if not source:
                return None
            return self._read_numeric_state(source)

        return None

    async def _async_read_ambient_lux(self, config: dict) -> float | None:
        """Read ambient light from an HA sensor or Fully Kiosk deviceInfo."""
        source = self._adaptive_ambient_light_sensor(config)
        if source:
            value = self._read_numeric_state(source)
            if value is not None:
                return value

        if self._brightness_mode(config) == BRIGHTNESS_MODE_FULLY:
            return await self._async_read_fully_ambient_lux(config)

        return None

    @callback
    def _read_numeric_state(self, entity_id: str) -> float | None:
        """Read a numeric state value."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    @callback
    def _positive_float(self, value) -> float | None:
        """Return a positive finite float or None."""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if number <= 0 or not math.isfinite(number):
            return None
        return number

    @callback
    def _clamp_brightness_value(
        self, value, fallback: float = DEFAULT_BRIGHTNESS_SCREENSAVER_VALUE
    ) -> float:
        """Clamp Android brightness values to the 0-255 range."""
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = fallback
        return min(max(number, 0), 255)

    @callback
    def _clamp_adaptive_brightness_value(
        self, value, fallback: float = DEFAULT_BRIGHTNESS_SCREENSAVER_VALUE
    ) -> float:
        """Clamp adaptive brightness values to the readable 1-255 range."""
        return min(max(self._clamp_brightness_value(value, fallback), 1), 255)

    async def _async_set_brightness_value(
        self, config: dict, mode: str, value: float
    ) -> None:
        """Set brightness through the configured mode."""
        value = self._clamp_brightness_value(value)
        if mode == BRIGHTNESS_MODE_FULLY:
            await self._async_set_fully_brightness_value(config, value)
            return

        if mode == BRIGHTNESS_MODE_COMPANION:
            await self._async_send_companion_command(
                config,
                "command_screen_brightness_level",
                round(value),
            )

    async def _async_set_auto_brightness(
        self, config: dict, mode: str, enabled: bool
    ) -> None:
        """Set automatic brightness through the configured mode."""
        if mode == BRIGHTNESS_MODE_FULLY:
            if enabled:
                await self._async_set_fully_auto_brightness(config)
            return

        if mode == BRIGHTNESS_MODE_COMPANION:
            await self._async_set_companion_auto_brightness(config, enabled)

    async def _async_set_companion_auto_brightness(
        self, config: dict, enabled: bool
    ) -> None:
        """Set Android automatic brightness through Companion App."""
        await self._async_send_companion_command(
            config,
            "command_auto_screen_brightness",
            "turn_on" if enabled else "turn_off",
        )

    async def _async_read_fully_brightness(self, config: dict) -> float | None:
        """Read current brightness through Fully Kiosk REST deviceInfo."""
        data = await self._async_read_fully_device_info(config)
        if not isinstance(data, dict):
            return None
        value = data.get("screenBrightness")
        if value is None:
            return None
        brightness = self._clamp_brightness_value(value)
        _LOGGER.debug("Fully Kiosk reported screenBrightness=%s", brightness)
        return brightness

    async def _async_read_fully_ambient_lux(self, config: dict) -> float | None:
        """Read ambient light sensor lux through Fully Kiosk deviceInfo."""
        data = await self._async_read_fully_device_info(config)
        if not isinstance(data, dict):
            return None
        return self._extract_fully_ambient_lux(data)

    async def _async_read_fully_device_info(self, config: dict):
        """Read Fully Kiosk REST deviceInfo JSON."""
        return await self._async_fully_request(
            config,
            {"cmd": "deviceInfo", "type": "json"},
            expect_json=True,
        )

    @callback
    def _extract_fully_ambient_lux(self, data: dict) -> float | None:
        """Extract the preferred Android ambient light sensor value from Fully data."""
        sensor_info = data.get("sensorInfo")
        if not isinstance(sensor_info, list):
            return None

        candidates = []
        for sensor in sensor_info:
            if not isinstance(sensor, dict) or sensor.get("type") != 5:
                continue
            values = sensor.get("values")
            if not isinstance(values, list) or not values:
                continue
            try:
                value = float(values[0])
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            name = str(sensor.get("name") or "").lower()
            preferred = "ambient light sensor non-wakeup" in name
            candidates.append((0 if preferred else 1, value))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    async def _async_set_fully_brightness_value(
        self, config: dict, value: float
    ) -> None:
        """Set manual brightness through Fully Kiosk REST."""
        value = round(self._clamp_brightness_value(value))
        _LOGGER.debug("Setting Fully Kiosk screenBrightness=%s", value)
        await self._async_fully_request(
            config,
            {
                "cmd": "setStringSetting",
                "key": "screenBrightness",
                "value": str(value),
            },
        )

    async def _async_set_fully_auto_brightness(self, config: dict) -> None:
        """Restore automatic brightness through Fully Kiosk REST."""
        await self._async_fully_request(
            config,
            {
                "cmd": "setStringSetting",
                "key": "screenBrightness",
                "value": "",
            },
        )

    async def _async_set_screen_power(self, config: dict, turn_on: bool) -> None:
        """Turn screen on/off through Fully REST or the configured HA switch."""
        if self._has_fully_rest_config(config):
            await self._async_fully_request(
                config, {"cmd": "screenOn" if turn_on else "screenOff"}
            )
            return

        screen_switch = self._screen_switch(config)
        if not screen_switch:
            return

        domain = screen_switch.split(".", 1)[0]
        await self.hass.services.async_call(
            domain,
            "turn_on" if turn_on else "turn_off",
            {"entity_id": screen_switch},
            blocking=True,
        )

    async def _async_restore_fully_after_screen_wake(self, config: dict) -> None:
        """Nudge Fully and Android WebView after screen wake."""
        await asyncio.sleep(0.25)
        _LOGGER.debug("Restoring Fully Kiosk foreground state after screen wake")
        await self._async_fully_request(config, {"cmd": "stopScreensaver"})
        await self._async_fully_request(config, {"cmd": "toForeground"})

    def _fully_base_url(self, config: dict) -> str | None:
        """Return Fully Kiosk REST base URL."""
        host = self._fully_host(config)
        if not host:
            return None
        if "://" in host:
            return host
        scheme = "https" if self._fully_use_https(config) else "http"
        parsed = urlsplit(f"//{host}")
        if parsed.hostname and parsed.port:
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{self._fully_port(config)}"

    async def _async_fully_request(
        self, config: dict, params: dict[str, str], expect_json: bool = False
    ):
        """Call Fully Kiosk Remote Admin REST API."""
        base_url = self._fully_base_url(config)
        password = self._fully_password(config)
        if not base_url or password is None:
            _LOGGER.warning(
                "Fully Kiosk brightness mode requires host and Remote Admin password"
            )
            return None

        request_params = {**params, "password": password}
        session = async_get_clientsession(self.hass)
        try:
            response = await session.get(
                base_url,
                params=request_params,
                timeout=ClientTimeout(total=DEFAULT_FULLY_TIMEOUT),
            )
            async with response:
                if response.status >= 400:
                    _LOGGER.warning(
                        "Fully Kiosk REST request failed with HTTP %s for %s",
                        response.status,
                        params.get("cmd"),
                    )
                    return None
                if expect_json:
                    return await response.json(content_type=None)
                return await response.text()
        except (ClientError, TimeoutError, ValueError):
            _LOGGER.exception("Unable to call Fully Kiosk REST API at %s", base_url)
            return None

    async def _async_send_companion_command(
        self, config: dict, message: str, command
    ) -> None:
        """Send a notification command to the configured Companion App notify service."""
        notify_service = self._companion_notify_service(config)
        if not notify_service or "." not in notify_service:
            return

        domain, service = notify_service.split(".", 1)
        try:
            await self.hass.services.async_call(
                domain,
                service,
                {"message": message, "data": {"command": command}},
                blocking=True,
            )
        except HomeAssistantError:
            _LOGGER.exception(
                "Unable to send Companion App command to %s", notify_service
            )

    async def _async_motion_changed(self, client_id: str | None, event: Event) -> None:
        state = self._state_for(client_id)
        config = state.config or self.config
        if (
            not state.active
            or self.doorbell.is_active(client_id)
            or not self._has_screen_control(config)
        ):
            return

        new_state = event.data.get("new_state")
        if new_state is None:
            return

        if new_state.state == "off":
            self._schedule_screen_off(client_id, state)
            return

        if new_state.state != "on":
            return

        self._cancel_screen_off(state)
        fully_rest = self._has_fully_rest_config(config)
        restore_after_wake = state.screen_sleeping and fully_rest
        state.screen_sleeping = False
        await self._async_set_screen_power(config, True)
        if not state.active:
            return

        # Let the browser render while Fully and brightness finish restoring.
        self.hass.bus.async_fire(
            f"{DOMAIN}_screen_wake",
            {
                "client_id": str(client_id or ""),
                "screen_control": "fully_rest" if fully_rest else self._screen_switch(config),
            },
        )
        if restore_after_wake:
            await self._async_restore_fully_after_screen_wake(config)
            if not state.active:
                return

        if self._uses_adaptive_brightness(config):
            await self._async_apply_adaptive_brightness(client_id, state)
            self._schedule_adaptive_brightness_loop(client_id, state)
        else:
            await self._async_reapply_overlay_brightness(state)
            if state.active:
                self._schedule_overlay_brightness_reapply(state)


async def _async_register_frontend_and_api(hass: HomeAssistant) -> None:
    """Register frontend resources and websocket API once."""
    hass.data.setdefault(DOMAIN, {})

    if not hass.data[DOMAIN].get(FRONTEND_REGISTERED):
        await _async_register_frontend(hass)
        hass.data[DOMAIN][FRONTEND_REGISTERED] = True

    if not hass.data[DOMAIN].get(PANEL_REGISTERED):
        await _async_register_panel(hass)
        hass.data[DOMAIN][PANEL_REGISTERED] = True

    if not hass.data[DOMAIN].get(WEBSOCKET_REGISTERED):
        async_register_websocket_api(hass)
        hass.data[DOMAIN][WEBSOCKET_REGISTERED] = True


async def _async_register_frontend(hass: HomeAssistant) -> None:
    """Register frontend static files and module."""
    www_path = Path(__file__).parent / "www"

    if hasattr(hass.http, "async_register_static_paths") and StaticPathConfig:
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    STATIC_URL_PATH,
                    str(www_path),
                    cache_headers=False,
                )
            ]
        )
    elif hasattr(hass.http, "register_static_path"):
        hass.http.register_static_path(STATIC_URL_PATH, str(www_path), False)
    else:
        _LOGGER.error("Unable to register static path for Screensaver Overlay frontend")

    try:
        frontend.add_extra_js_url(hass, FRONTEND_URL)
    except Exception:
        _LOGGER.exception("Unable to register Screensaver Overlay frontend module")


async def _async_register_panel(hass: HomeAssistant) -> None:
    """Register Screensaver Overlay sidebar panel."""
    try:
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_PATH,
            webcomponent_name=PANEL_ELEMENT,
            sidebar_title="Screensaver Overlay",
            sidebar_icon="mdi:monitor-dashboard",
            module_url=PANEL_URL,
            require_admin=True,
        )
    except ValueError:
        _LOGGER.exception("Unable to register Screensaver Overlay panel")


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up integration-level resources."""
    await _async_register_frontend_and_api(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:
    """Set up Screensaver Overlay from a config entry."""
    await _async_register_frontend_and_api(hass)
    hass.data.setdefault(DOMAIN, {})
    runtime = hass.data[DOMAIN][entry.entry_id] = ScreensaverOverlayRuntime(hass, entry)
    await runtime.async_refresh_doorbell()

    async def refresh_doorbell(_hass: HomeAssistant, _entry: ConfigEntry) -> None:
        await runtime.async_refresh_doorbell()

    entry.async_on_unload(entry.add_update_listener(refresh_doorbell))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    runtime = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if runtime:
        await runtime.async_unload()
    return True
