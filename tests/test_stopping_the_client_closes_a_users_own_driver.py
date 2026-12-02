"""Stopping orca-client closes a user's own driver and its simulator, so their package never has to."""

import asyncio
import importlib
import sys
import json
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
import websockets
from websockets.asyncio.server import ServerConnection

from cheshire_drivers.device_setup import DeviceSetup
from cheshire_drivers.gateway_protocol import AssignedDevice, DeviceAssignment, MessageEnvelope
from orca_client.config.models import ClientConfig, PlatformConfig
from orca_client.session import ClientSession

_STOP_LIMIT_SECONDS = 5.0

_USER_PACKAGE = '''
from cheshire_drivers.interfaces import BaseDriver

CALLS: list[str] = []


class _Heater(BaseDriver):
    label = ""

    @property
    def is_initialized(self) -> bool:
        return True

    async def initialize(self) -> None:
        return None

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def disconnect(self) -> None:
        CALLS.append(f"{self.label} disconnect")

    async def _shutdown(self) -> None:
        CALLS.append(f"{self.label} _shutdown")


class HeaterDriver(_Heater):
    label = "real"

    def __init__(self, host: str) -> None:
        self.host = host


class SimHeaterDriver(_Heater):
    label = "sim"

    def __init__(self, name: str) -> None:
        self.name = name


class FailsToCloseDriver(HeaterDriver):
    label = "failing"

    async def _shutdown(self) -> None:
        CALLS.append("failing _shutdown")
        raise OSError("the port is already gone")
'''

_ENTRY_POINTS = """
[cheshire_drivers.custom_drivers]
closing_heater = closing_devices:HeaterDriver
closing_heater_sim = closing_devices:SimHeaterDriver
failing_heater = closing_devices:FailsToCloseDriver
"""


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The calls the user's drivers received. The package is installed the way pip installs one."""
    (tmp_path / "closing_devices.py").write_text(_USER_PACKAGE)
    dist_info = tmp_path / "closing_devices-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: closing-devices\nVersion: 1.0\n")
    (dist_info / "entry_points.txt").write_text(_ENTRY_POINTS)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "closing_devices", raising=False)
    recorded: list[str] = importlib.import_module("closing_devices").CALLS
    return recorded


def _heater(name: str, driver: str) -> AssignedDevice:
    setup = DeviceSetup.model_validate({
        "client": "lab_pc",
        "real": {"type": "custom", "driver": driver, "connection": {"type": "tcp", "host": "10.0.0.7"}},
        "sim": {"driver": "closing_heater_sim"},
    })
    return AssignedDevice(kind="heater", name=name, setup=setup)


async def _run_then_stop(devices: list[AssignedDevice], wait_until: Callable[..., Awaitable[None]]) -> None:
    """Run a client against a server that assigns the devices, stop it once they are built, and wait for it to exit."""
    built: list[str] = []

    async def assign_the_devices(connection: ServerConnection) -> None:
        await connection.recv()
        assignment = DeviceAssignment(assignment_id="a1", devices=devices)
        await connection.send(MessageEnvelope.wrap_assignment(assignment).model_dump_json())
        async for frame in connection:
            if json.loads(frame)["type"] == "assignment_result":
                built.append("built")

    async with websockets.serve(assign_the_devices, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        platform = PlatformConfig(url=f"ws://127.0.0.1:{port}/ws/devices", api_key="k", heartbeat_interval=10.0)
        session = ClientSession(ClientConfig(client_id="lab_pc", site="s", lab="l", platform=platform))
        running = asyncio.create_task(session.run())
        await wait_until(lambda: bool(built))

        async def stop_and_exit() -> None:
            await session.stop()
            await running

        # A non-cancelling wait, and stop() is inside the deadline: a stop that never makes
        # run() exit must fail here, not pass because the deadline's own cancellation unwound it.
        stopping = asyncio.create_task(stop_and_exit())
        done, _ = await asyncio.wait({stopping}, timeout=_STOP_LIMIT_SECONDS)
        if stopping not in done:
            stopping.cancel()
            running.cancel()
            await asyncio.gather(stopping, running, return_exceptions=True)
            raise AssertionError(f"stopping the client did not shut its drivers down within {_STOP_LIMIT_SECONDS:g}s")
        await stopping


async def test_stopping_the_client_disconnects_and_shuts_down_a_users_driver_and_its_simulator(
    calls: list[str], wait_until: Callable[..., Awaitable[None]],
) -> None:
    await _run_then_stop([_heater("heater_1", "closing_heater")], wait_until)

    assert calls == ["real disconnect", "real _shutdown", "sim disconnect", "sim _shutdown"]


async def test_a_users_driver_that_fails_to_shut_down_does_not_keep_the_next_one_open(
    calls: list[str], wait_until: Callable[..., Awaitable[None]],
) -> None:
    await _run_then_stop([_heater("heater_1", "failing_heater"), _heater("heater_2", "closing_heater")], wait_until)

    assert "failing _shutdown" in calls
    assert calls.count("real _shutdown") == 1
    assert calls.count("sim _shutdown") == 2
