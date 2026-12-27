"""Standalone player and queue controls using current server snapshots."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import ucapi
from music_assistant_client.exceptions import InvalidState, NotConnected, TransportError
from ucapi import EntityTypes, button, number, select, switch
from ucapi_framework import ButtonEntity, NumberEntity, SelectEntity, SwitchEntity, create_entity_id

from const import DeviceConfig
from device import Device

_LOG = logging.getLogger(__name__)
Reader = Callable[[], Any]
Writer = Callable[[Any], Awaitable[None]]


def named_choices(items: list[tuple[str, Any]]) -> dict[str, Any]:
    """Keep duplicate display names distinct while commands retain stable IDs."""
    counts = Counter(name for name, _ in items)
    result = {}
    for name, value in items:
        label = name if counts[name] == 1 else f"{name} [{value}]"
        while label in result:
            label = f"{label} [{value}]"
        result[label] = value
    return result


class PlayerControl:
    """Shared availability and command errors; no lifecycle or optimistic state."""

    def init_control(self, device: Device, player_id: str) -> None:
        self._device = device
        self._player_id = player_id

    def available(self) -> bool:
        player = self._device.get_player(self._player_id)
        return self._device.is_connected and player is not None and player.available and player.enabled

    async def execute(self, operation: Callable[[], Awaitable[None]]) -> ucapi.StatusCodes:
        if not self.available():
            return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        try:
            await operation()
        except (ConnectionError, NotConnected, TransportError):
            return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        except (ValueError, TypeError):
            return ucapi.StatusCodes.BAD_REQUEST
        except InvalidState:
            return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        except Exception:  # pylint: disable=broad-except
            _LOG.exception("[%s] Player control failed", self._player_id)
            return ucapi.StatusCodes.SERVER_ERROR
        return ucapi.StatusCodes.OK


class PlayerSwitch(PlayerControl, SwitchEntity):
    """A writable boolean setting; None means it is currently unavailable."""

    def __init__(self, cfg: DeviceConfig, dev: Device, player, key: str, label: str, read: Reader, write: Writer):
        self.init_control(dev, player.player_id)
        self._read, self._write = read, write
        super().__init__(
            create_entity_id(EntityTypes.SWITCH, cfg.identifier, f"{player.player_id}_{key}"),
            f"{player.name} – {label}",
            features=[switch.Features.ON_OFF, switch.Features.TOGGLE],
            attributes={switch.Attributes.STATE: switch.States.UNKNOWN},
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(dev)

    async def sync_state(self) -> None:
        value = self._read() if self.available() else None
        state = (
            switch.States.UNAVAILABLE
            if not isinstance(value, bool)
            else (switch.States.ON if value else switch.States.OFF)
        )
        self.update({switch.Attributes.STATE: state})

    async def handle_command(self, _entity, cmd_id: str, params=None, _context=None):
        if cmd_id not in (switch.Commands.ON, switch.Commands.OFF, switch.Commands.TOGGLE):
            return ucapi.StatusCodes.NOT_IMPLEMENTED

        async def send():
            current = self._read()
            if not isinstance(current, bool):
                raise ConnectionError("Setting unavailable")
            value = not current if cmd_id == switch.Commands.TOGGLE else cmd_id == switch.Commands.ON
            await self._write(value)

        return await self.execute(send)


class PlayerSelect(PlayerControl, SelectEntity):
    """A stateful or action select whose choices are resolved at command time."""

    def __init__(
        self,
        cfg: DeviceConfig,
        dev: Device,
        player,
        key: str,
        label: str,
        choices: Callable[[], dict[str, Any]],
        read: Reader,
        write: Writer,
    ):
        self.init_control(dev, player.player_id)
        self._choices, self._read, self._write = choices, read, write
        super().__init__(
            create_entity_id(EntityTypes.SELECT, cfg.identifier, f"{player.player_id}_{key}"),
            f"{player.name} – {label}",
            attributes={
                select.Attributes.STATE: select.States.UNKNOWN,
                select.Attributes.OPTIONS: [],
                select.Attributes.CURRENT_OPTION: "",
            },
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(dev)

    async def sync_state(self) -> None:
        choices = self._choices() if self.available() else {}
        value = self._read() if choices else None
        current = next((label for label, key in choices.items() if key == value), "")
        self.update(
            {
                select.Attributes.STATE: select.States.ON if choices else select.States.UNAVAILABLE,
                select.Attributes.OPTIONS: list(choices),
                select.Attributes.CURRENT_OPTION: current,
            }
        )

    async def handle_command(self, _entity, cmd_id: str, params=None, _context=None):
        if cmd_id not in tuple(select.Commands):
            return ucapi.StatusCodes.NOT_IMPLEMENTED

        async def send():
            choices = self._choices()
            if not choices:
                raise ConnectionError("Setting unavailable")
            labels = list(choices)
            if cmd_id == select.Commands.SELECT_OPTION:
                label = (params or {}).get("option")
            else:
                current = self._read()
                index = next((i for i, key in enumerate(choices.values()) if key == current), -1)
                if cmd_id == select.Commands.SELECT_FIRST:
                    label = labels[0]
                elif cmd_id == select.Commands.SELECT_LAST:
                    label = labels[-1]
                elif cmd_id == select.Commands.SELECT_NEXT:
                    label = labels[(index + 1) % len(labels)]
                else:
                    label = labels[(index - 1 if index >= 0 else -1) % len(labels)]
            if not isinstance(label, str) or label not in choices:
                raise ValueError("Unknown selection")
            await self._write(choices[label])

        return await self.execute(send)


class PlayerButton(PlayerControl, ButtonEntity):
    """A single queue action, with live availability rather than optimistic state."""

    def __init__(self, cfg, dev, player, key, label, enabled: Reader, action: Callable[[], Awaitable[None]]):
        self.init_control(dev, player.player_id)
        self._enabled, self._action = enabled, action
        super().__init__(
            create_entity_id(EntityTypes.BUTTON, cfg.identifier, f"{player.player_id}_{key}"),
            f"{player.name} – {label}",
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(dev)

    async def sync_state(self) -> None:
        enabled = self.available() and self._enabled()
        self.update({button.Attributes.STATE: button.States.AVAILABLE if enabled else button.States.UNAVAILABLE})

    async def handle_command(self, _entity, cmd_id: str, params=None, _context=None):
        if cmd_id != button.Commands.PUSH:
            return ucapi.StatusCodes.NOT_IMPLEMENTED
        if not self._enabled():
            return ucapi.StatusCodes.SERVICE_UNAVAILABLE
        return await self.execute(self._action)


class PlayerOptionNumber(PlayerControl, NumberEntity):
    """Numeric hardware option with server-supplied bounds and exact step checks."""

    def __init__(self, cfg, dev, player, option):
        self.init_control(dev, player.player_id)
        self._key = option.key
        self._type = option.type
        self._integer = option.type == "integer"
        step = option.step or (1 if self._integer else 0.1)
        super().__init__(
            create_entity_id(
                EntityTypes.NUMBER, cfg.identifier, f"{player.player_id}_option_{quote(option.key, safe='')}"
            ),
            f"{player.name} – {option.name}",
            features=[number.Features.VALUE],
            attributes={number.Attributes.STATE: number.States.UNKNOWN, number.Attributes.VALUE: None},
            options={
                number.Options.MIN: option.min_value,
                number.Options.MAX: option.max_value,
                number.Options.STEP: step,
            },
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(dev)

    def option(self):
        option = self._device.get_player_option(self._player_id, self._key)
        return option if option is not None and not option.read_only and option.type == self._type else None

    async def sync_state(self) -> None:
        option = self.option() if self.available() else None
        self.update(
            {
                number.Attributes.STATE: number.States.ON if option else number.States.UNAVAILABLE,
                number.Attributes.VALUE: option.value if option else None,
            }
        )

    async def handle_command(self, _entity, cmd_id: str, params=None, _context=None):
        if cmd_id not in tuple(number.Commands):
            return ucapi.StatusCodes.NOT_IMPLEMENTED

        async def send():
            option = self.option()
            if option is None:
                raise ConnectionError("Option unavailable")
            if (params or {}).get("duration") is not None:
                raise ValueError("Transitions are unsupported")
            step = option.step or (1 if self._integer else 0.1)
            if cmd_id == number.Commands.SET_VALUE:
                value = (params or {}).get("value")
            else:
                increment = (params or {}).get("step", step)
                if (
                    isinstance(increment, bool)
                    or not isinstance(increment, (float, int))
                    or not math.isfinite(increment)
                    or increment <= 0
                ):
                    raise ValueError("Invalid step")
                value = option.value + (increment if cmd_id == number.Commands.INCREMENT else -increment)
                if option.min_value is not None:
                    value = max(option.min_value, value)
                if option.max_value is not None:
                    value = min(option.max_value, value)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("Invalid value")
            if (
                option.min_value is not None
                and value < option.min_value
                or option.max_value is not None
                and value > option.max_value
            ):
                raise ValueError("Value outside bounds")
            if self._integer and value != int(value):
                raise ValueError("Expected an integer")
            offset = (value - (option.min_value or 0)) / step
            if not math.isclose(offset, round(offset), rel_tol=0, abs_tol=1e-7):
                raise ValueError("Value does not match step")
            await self._device.set_player_option(self._player_id, self._key, int(value) if self._integer else value)

        return await self.execute(send)


def create_option_controls(cfg: DeviceConfig, dev: Device, player) -> list:
    """Expose advertised writable booleans, choices, and numbers, including tone controls."""
    entities = []
    for option in getattr(player, "options", ()):
        if option.read_only:
            continue
        key = option.key
        suffix = f"option_{quote(key, safe='')}"

        def current(key=key, kind=option.type):
            value = dev.get_player_option(player.player_id, key)
            return value if value is not None and not value.read_only and value.type == kind else None

        async def write(value, key=key):
            await dev.set_player_option(player.player_id, key, value)

        if option.type == "boolean":
            entities.append(
                PlayerSwitch(
                    cfg,
                    dev,
                    player,
                    suffix,
                    option.name,
                    lambda current=current: current().value if current() else None,
                    write,
                )
            )
        elif option.type == "string" and option.options:

            def choices(current=current):
                item = current()
                return named_choices([(entry.name, entry.key) for entry in item.options or ()]) if item else {}

            entities.append(
                PlayerSelect(
                    cfg,
                    dev,
                    player,
                    suffix,
                    option.name,
                    choices,
                    lambda current=current: current().value if current() else None,
                    write,
                )
            )
        elif option.type in ("integer", "float") and not option.options:
            entities.append(PlayerOptionNumber(cfg, dev, player, option))
    return entities


def create_player_controls(cfg: DeviceConfig, dev: Device, player) -> list:
    """Create useful standalone actions and selectors for each discovered player."""
    player_id = player.player_id

    def queue():
        item = dev.get_queue(player_id)
        return item if item is not None and item.available else None

    def flag(key):
        item = queue()
        if item is None or not item.available:
            return None
        if key == "crossfade_enabled" and not getattr(item, "crossfade_available", True):
            return None
        if key == "shuffle_enabled" and getattr(item, "smart_shuffle_active", False):
            return None
        if key in ("crossfade_enabled", "autoplay_enabled"):
            client = dev.client
            info = client.server_info if client else None
            if (
                client is None
                or info is None
                or info.schema_version < 101
                or not callable(getattr(client.player_queues, key.removesuffix("_enabled"), None))
            ):
                return None
        return getattr(item, key, None)

    entities = [
        PlayerSwitch(
            cfg,
            dev,
            player,
            "shuffle",
            "Shuffle",
            lambda: flag("shuffle_enabled"),
            lambda enabled: dev.set_shuffle(player_id, enabled),
        ),
        PlayerSelect(
            cfg,
            dev,
            player,
            "repeat",
            "Repeat",
            lambda: {"Off": "OFF", "One": "ONE", "All": "ALL"} if queue() and queue().available else {},
            lambda: dev.get_repeat_mode(player_id).value,
            lambda mode: dev.set_repeat(player_id, mode),
        ),
        PlayerButton(
            cfg,
            dev,
            player,
            "clear_queue",
            "Clear queue",
            lambda: bool(queue() and queue().items),
            lambda: dev.clear_queue(player_id),
        ),
        PlayerButton(
            cfg,
            dev,
            player,
            "resume",
            "Resume queue",
            lambda: bool(queue() and queue().items),
            lambda: dev.resume_queue(player_id),
        ),
        PlayerButton(
            cfg,
            dev,
            player,
            "favorite",
            "Favorite current track",
            lambda: bool(queue() and queue().current_item),
            lambda: dev.add_to_favorites(player_id),
        ),
    ]
    client = dev.client
    info = client.server_info if client else None
    if client is not None and info is not None and info.schema_version >= 101:
        for key in ("crossfade", "autoplay"):
            if callable(getattr(client.player_queues, key, None)):
                entities.append(
                    PlayerSwitch(
                        cfg,
                        dev,
                        player,
                        key,
                        key.capitalize(),
                        lambda key=key: flag(f"{key}_enabled"),
                        lambda enabled, key=key: dev.set_queue_option(player_id, key, enabled),
                    )
                )
    if dev.get_sound_mode_list(player_id):

        def sound_modes():
            item = dev.get_player(player_id)
            return (
                named_choices([(mode.name, mode.id) for mode in item.sound_mode_list if not mode.passive])
                if item
                else {}
            )

        def sound_mode():
            item = dev.get_player(player_id)
            return item.active_sound_mode if item else None

        entities.append(
            PlayerSelect(
                cfg,
                dev,
                player,
                "sound_mode",
                "Sound mode",
                sound_modes,
                sound_mode,
                lambda mode: dev.select_sound_mode(player_id, mode),
            )
        )

    def destinations(grouping=False):
        if not grouping and (queue() is None or not queue().items):
            return {}
        choices = named_choices([(p.name, p.player_id) for p in dev.get_target_players(player_id, grouping=grouping)])
        return {"Choose destination…": None, **choices} if choices else {}

    async def transfer(target):
        if target is not None:
            await dev.transfer_queue(player_id, target)

    entities.append(
        PlayerSelect(cfg, dev, player, "transfer_queue", "Transfer queue to", destinations, lambda: None, transfer)
    )
    if getattr(player, "can_group_with", ()) or player.synced_to or player.active_group:

        def groups():
            choices = destinations(grouping=True)
            choices.pop("Choose destination…", None)
            item = dev.get_player(player_id)
            parent_id = (item.synced_to or item.active_group) if item else None
            parent = dev.get_player(parent_id) if parent_id else None
            if parent is not None and player_id in getattr(parent, "static_group_members", ()):
                return {}
            return {"Not grouped": "", **choices}

        def group():
            item = dev.get_player(player_id)
            return (item.synced_to or item.active_group or "") if item else ""

        entities.append(
            PlayerSelect(
                cfg, dev, player, "group", "Join group", groups, group, lambda target: dev.join_group(player_id, target)
            )
        )
    entities.extend(create_option_controls(cfg, dev, player))
    return entities
