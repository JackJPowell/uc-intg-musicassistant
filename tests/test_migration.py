"""Sensor migration through the installed framework's upgrade and setup hooks."""

from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from ucapi import RequestUserInput, SetupComplete, UserDataResponse
from ucapi_framework.migration import MigrationLookupError
from ucapi_framework.setup import SetupSteps

from const import DRIVER_ID, DeviceConfig
from sensor import ActivePlayersSensor
from setup import MusicAssistantSetupFlow


def make_flow(configs):
    config = Mock()
    config.all.side_effect = lambda: iter(configs)
    return MusicAssistantSetupFlow(config, driver=Mock(driver_id=DRIVER_ID))


@pytest.mark.parametrize(
    ("previous", "required"),
    [
        ("1.0.0", True),
        ("v1.0.0", True),
        ("1.0.0+build.4", True),
        ("0.3.4", True),
        ("1.0.9", True),
        ("1.1.0", False),
        ("1.1.0-rc.1", False),
        ("1.10.0", False),
        ("2.0.0", False),
        ("", False),
        ("unknown", False),
        ("1.0", False),
    ],
)
def test_migration_version_boundary(previous, required):
    async def run():
        assert await make_flow([]).is_migration_required(previous) is required

    asyncio.run(run())


def test_mapping_covers_each_server_and_matches_the_actual_sensor_id():
    async def run():
        configs = [
            DeviceConfig("server_one", "First", "http://first:8095"),
            DeviceConfig("server_two", "Second", "http://second:8095"),
        ]
        flow = make_flow(configs)
        result = await flow.get_migration_data("1.0.0", "1.1.0")
        assert result["previous_driver_id"] == result["new_driver_id"] == DRIVER_ID
        assert result["entity_mappings"] == [
            {
                "previous_entity_id": "sensor.server_one_active_players",
                "new_entity_id": "sensor.server_one.active_players",
            },
            {
                "previous_entity_id": "sensor.server_two_active_players",
                "new_entity_id": "sensor.server_two.active_players",
            },
        ]
        for config, mapping in zip(configs, result["entity_mappings"]):
            assert mapping["new_entity_id"] == ActivePlayersSensor(config, Mock()).id
        # No player discovery, credentials, or network access is required.
        flow.driver.connect.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("previous", "current"),
    [
        ("1.1.0", "1.1.0"),
        ("1.1.0", "1.2.0"),
        ("1.0.0", "1.0.9"),
        ("unknown", "1.1.0"),
        ("1.0.0", "unknown"),
    ],
)
def test_unrelated_upgrades_and_downgrades_have_no_mappings(previous, current):
    async def run():
        flow = make_flow([DeviceConfig("server", "MA", "http://ma:8095")])
        assert (await flow.get_migration_data(previous, current))["entity_mappings"] == []

    asyncio.run(run())


def test_no_saved_servers_produces_empty_mapping():
    async def run():
        assert (await make_flow([]).get_migration_data("1.0.0", "1.1.0"))["entity_mappings"] == []

    asyncio.run(run())


def test_framework_auto_enables_migration_and_routes_version_check():
    async def run():
        flow = make_flow([DeviceConfig("server", "MA", "http://ma:8095")])
        assert flow.show_migration_in_ui
        menu = await flow._build_configuration_mode_screen()
        action = next(setting for setting in menu.settings if setting["id"] == "action")
        assert "migrate" in {item["id"] for item in action["field"]["dropdown"]["items"]}
        flow._setup_step = SetupSteps.MIGRATION_CHECK
        form = await flow._handle_user_data_response(UserDataResponse({"previous_version": "1.0.0"}))
        assert isinstance(form, RequestUserInput)
        assert flow._setup_step == SetupSteps.MIGRATION

    asyncio.run(run())


@pytest.mark.parametrize("missing_target", [False, True])
def test_framework_executes_mapping_only_after_target_validation(missing_target):
    async def run():
        flow = make_flow([DeviceConfig("server", "MA", "http://ma:8095")])
        flow._setup_step = SetupSteps.MIGRATION
        expected = await flow.get_migration_data("1.0.0", "1.1.0")
        with (
            patch(
                "ucapi_framework.setup.prepare_migration",
                new_callable=AsyncMock,
                return_value=(expected, ["sensor.server.active_players"] if missing_target else []),
            ) as validate,
            patch(
                "ucapi_framework.setup.migrate_entities_on_remote", new_callable=AsyncMock, return_value=True
            ) as migrate,
        ):
            result = await flow._handle_user_data_response(
                UserDataResponse(
                    {
                        "previous_version": "1.0.0",
                        "current_version": "1.1.0",
                        "remote_url": "http://remote",
                        "api_key": "test-api-key",
                    }
                )
            )
        validate.assert_awaited_once_with("http://remote", expected, None, "test-api-key")
        if missing_target:
            assert isinstance(result, RequestUserInput)
            migrate.assert_not_awaited()
        else:
            assert isinstance(result, SetupComplete)
            migrate.assert_awaited_once_with(
                remote_url="http://remote", migration_data=expected, pin=None, api_key="test-api-key"
            )

    asyncio.run(run())


@pytest.mark.parametrize("source", ["configured", "inactive_activity", "unused"])
@pytest.mark.parametrize("missing_target", [False, True])
def test_remote_preflight_filters_saved_server_candidates(source, missing_target):
    """Use real framework preflight with simulated Remote HTTP responses."""

    async def run():
        flow = make_flow(
            [
                DeviceConfig("server", "MA", "http://ma:8095"),
                DeviceConfig("unused", "Unused", "http://unused:8095"),
            ]
        )
        flow._setup_step = SetupSteps.MIGRATION
        candidates = await flow.get_migration_data("1.0.0", "1.1.0")
        mapping = candidates["entity_mappings"][0]
        old_id = f"{DRIVER_ID}.main.{mapping['previous_entity_id']}"
        new_id = f"{DRIVER_ID}.main.{mapping['new_entity_id']}"
        entities = [] if missing_target else [{"entity_id": new_id}]
        if source == "configured":
            entities.append({"entity_id": old_id})
        activity = {
            "entity_id": "activity.music",
            "state": "OFF",
            "options": {"button_mapping": [{"button": "HOME", "short_press": {"entity_id": old_id}}]},
        }
        responses = {
            "http://remote/api/entities?page=1&limit=100": entities,
            "http://remote/api/activities?page=1&limit=100": (
                [{"entity_id": "activity.music", "state": "OFF"}] if source == "inactive_activity" else []
            ),
            "http://remote/api/activities/activity.music": activity,
        }

        def get(url, **kwargs):
            response = Mock(status=200, headers={})
            response.json = AsyncMock(return_value=responses[url])
            return Mock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=False))

        session = Mock(get=Mock(side_effect=get))
        context = Mock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=False))
        with (
            patch("ucapi_framework.migration.aiohttp.ClientSession", return_value=context),
            patch(
                "ucapi_framework.setup.migrate_entities_on_remote", new_callable=AsyncMock, return_value=True
            ) as migrate,
        ):
            result = await flow._handle_user_data_response(
                UserDataResponse(
                    {
                        "previous_version": "1.0.0",
                        "current_version": "1.1.0",
                        "remote_url": "http://remote",
                        "api_key": "test-api-key",
                        "automated": "true",
                    }
                )
            )
        relevant = source != "unused"
        filtered = {**candidates, "entity_mappings": [mapping] if relevant else []}
        if missing_target and relevant:
            migrate.assert_not_awaited()
            error = next(setting for setting in result.settings if setting["id"] == "error")
            message = error["field"]["label"]["value"]["en"]
            assert old_id in message and new_id in message
        else:
            migrate.assert_awaited_once_with(
                remote_url="http://remote", migration_data=filtered, pin=None, api_key="test-api-key"
            )
            data = next(setting for setting in result.settings if setting["id"] == "migration_data")
            assert json.loads(data["field"]["textarea"]["value"]) == filtered
        # The activity lookup must leave the source reference untouched during preflight.
        assert activity["options"]["button_mapping"][0]["short_press"]["entity_id"] == old_id

    asyncio.run(run())


def test_remote_lookup_failure_stops_writes_and_can_be_retried():
    async def run():
        flow = make_flow([DeviceConfig("server", "MA", "http://ma:8095")])
        flow._setup_step = SetupSteps.MIGRATION
        expected = await flow.get_migration_data("1.0.0", "1.1.0")
        values = {
            "previous_version": "1.0.0",
            "current_version": "1.1.0",
            "remote_url": "http://remote",
            "api_key": "test-api-key",
        }
        with (
            patch("ucapi_framework.setup.prepare_migration", new_callable=AsyncMock) as prepare,
            patch(
                "ucapi_framework.setup.migrate_entities_on_remote", new_callable=AsyncMock, return_value=True
            ) as migrate,
        ):
            prepare.side_effect = [MigrationLookupError("Remote lookup failed; retry migration"), (expected, [])]
            result = await flow._handle_user_data_response(UserDataResponse(values))
            assert isinstance(result, RequestUserInput)
            assert flow._setup_step == SetupSteps.MIGRATION
            migrate.assert_not_awaited()
            retry_values = {
                setting["id"]: setting["field"]["text"]["value"]
                for setting in result.settings
                if "text" in setting["field"]
            }
            assert all(retry_values[key] == value for key, value in values.items())
            assert isinstance(await flow._handle_user_data_response(UserDataResponse(retry_values)), SetupComplete)
            migrate.assert_awaited_once()

    asyncio.run(run())


def test_release_metadata_agrees_with_migration_driver_id_and_version():
    root = Path(__file__).resolve().parents[1]
    driver = json.loads((root / "driver.json").read_text())
    project = tomllib.loads((root / "pyproject.toml").read_text())
    lock = tomllib.loads((root / "uv.lock").read_text())
    locked_project = next(package for package in lock["package"] if package["name"] == project["project"]["name"])
    assert driver["driver_id"] == DRIVER_ID
    assert driver["version"] == project["project"]["version"] == locked_project["version"] == "1.1.0"
