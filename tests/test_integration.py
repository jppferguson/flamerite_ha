"""End-to-end tests against a simulated ARCTECH fireplace."""

from unittest.mock import AsyncMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakError
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.flamerite.const import DOMAIN
from custom_components.flamerite.flamerite_bt.const import DeviceAttribute

ADDRESS = "00:11:22:33:44:55"
BLUETOOTH = "homeassistant.components.bluetooth"
CONNECT = "custom_components.flamerite.flamerite_bt.device.establish_connection"

OFF = 0x0A
ON_NO_HEAT = 0x0B
ON_LOW_HEAT = 0x0C
ON_HIGH_HEAT = 0x0D


class FakeFireplace:
    """A Bluetooth client that answers like an ARCTECH FOTH fireplace."""

    attributes = {
        DeviceAttribute.MANUFACTURER.value: b"ARCTECH\x00",
        DeviceAttribute.MODEL_NUMBER.value: b"FOTH\x00",
        DeviceAttribute.SERIAL_NUMBER.value: b"SERIAL1\x00",
        DeviceAttribute.FW_REVISION.value: b"V1.3.01\x00",
        DeviceAttribute.HW_REVISION.value: b"B100201\x00",
    }

    def __init__(self) -> None:
        self.mode = OFF
        self.commands: list[str] = []
        self.disconnect = AsyncMock()

    async def read_gatt_char(self, uuid: str) -> bytes:
        return self.attributes[uuid]

    async def start_notify(self, uuid: str, callback) -> None:
        self.notify = callback

    async def write_gatt_char(self, uuid: str, command, response) -> None:
        command = bytes(command).hex()
        if command == "a1010a":
            state = [self.mode, 0, 4, 5, 5, 0, 0]
            self.notify(None, bytearray([0x20, len(state), *state]))
            return

        self.commands.append(command)
        if command == "a101ff":
            self.mode = ON_NO_HEAT
        elif command == "a10100":
            self.mode = OFF
        elif command == "a10101":
            self.mode = ON_LOW_HEAT
        elif command == "a10102":
            self.mode = ON_NO_HEAT
        elif command == "a10103":
            self.mode = (
                ON_LOW_HEAT if self.mode == ON_HIGH_HEAT else ON_HIGH_HEAT
            )


def discovered_fireplace(name="Flamerite ", service_uuids=()):
    """Build the discovery record Home Assistant holds for a fireplace."""
    device = BLEDevice(ADDRESS, name, {})
    return BluetoothServiceInfoBleak(
        name=name,
        address=ADDRESS,
        rssi=-63,
        manufacturer_data={},
        service_data={},
        service_uuids=list(service_uuids),
        source="local",
        device=device,
        advertisement=AdvertisementData(
            local_name=name,
            manufacturer_data={},
            service_data={},
            service_uuids=list(service_uuids),
            tx_power=None,
            rssi=-63,
            platform_data=(),
        ),
        connectable=True,
        time=0,
        tx_power=None,
    )


@pytest.fixture(autouse=True)
def home_assistant_environment(hass, enable_custom_integrations):
    """Load this integration with the Bluetooth stack stubbed out."""
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})
    with patch(f"{BLUETOOTH}.async_request_active_scan", new=AsyncMock()):
        yield


@pytest.fixture
def fireplace():
    """A fireplace in range that accepts connections."""
    client = FakeFireplace()
    discovery = discovered_fireplace()
    with (
        patch(
            f"{BLUETOOTH}.async_discovered_service_info",
            return_value=[discovery],
        ),
        patch(
            f"{BLUETOOTH}.async_ble_device_from_address",
            return_value=discovery.device,
        ),
        patch(CONNECT, new=AsyncMock(return_value=client)),
    ):
        yield client


@pytest.fixture
async def configured(hass, fireplace):
    """A fireplace that is set up in Home Assistant."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ADDRESS: ADDRESS})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    yield fireplace
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def entity_id(hass, domain):
    """Return the only entity of a domain."""
    (found,) = hass.states.async_entity_ids(domain)
    return found


async def test_fireplace_without_service_uuids_can_be_added(hass, fireplace):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "select_device"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ADDRESS: ADDRESS}
    )
    await hass.async_block_till_done()
    if result["type"] is not FlowResultType.CREATE_ENTRY:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"]
        )
        await hass.async_block_till_done()

    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.data == {CONF_ADDRESS: ADDRESS}
    assert entry.state is ConfigEntryState.LOADED
    await hass.config_entries.async_unload(entry.entry_id)


async def test_other_bluetooth_devices_are_not_offered(hass):
    with patch(
        f"{BLUETOOTH}.async_discovered_service_info",
        return_value=[discovered_fireplace(name="TY")],
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_power_uses_explicit_arctech_commands(hass, configured):
    target = {"entity_id": entity_id(hass, "switch")}
    assert hass.states.get(target["entity_id"]).state == "off"

    await hass.services.async_call("switch", "turn_on", target, blocking=True)
    assert configured.commands == ["a101ff"]

    await hass.services.async_call("switch", "turn_off", target, blocking=True)
    assert configured.commands == ["a101ff", "a10100"]


async def test_heat_turns_on_and_off(hass, configured):
    target = {"entity_id": entity_id(hass, "climate")}

    await hass.services.async_call(
        "climate", "set_hvac_mode", {**target, "hvac_mode": "heat"}, True
    )
    assert configured.mode == ON_LOW_HEAT

    await hass.services.async_call(
        "climate", "set_hvac_mode", {**target, "hvac_mode": "off"}, True
    )
    assert configured.commands[-1] == "a10102"
    assert configured.mode == ON_NO_HEAT


async def test_recovers_after_the_connection_drops(hass, configured):
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    coordinator = entry.runtime_data
    switch = entity_id(hass, "switch")

    coordinator.device.disconnected_callback(configured)
    with patch(CONNECT, new=AsyncMock(side_effect=BleakError("no route"))):
        await coordinator.async_refresh()
    assert hass.states.get(switch).state == "unavailable"

    configured.mode = ON_NO_HEAT
    await coordinator.async_refresh()
    assert hass.states.get(switch).state == "on"
