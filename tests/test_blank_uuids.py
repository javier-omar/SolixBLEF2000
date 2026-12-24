"""Tests for devices which report blank (all-zero) characteristic UUIDs."""

from types import SimpleNamespace
from unittest import mock

import pytest
from bleak.exc import BleakCharacteristicNotFoundError

from SolixBLE import F2000
from SolixBLE.const import UUID_ZERO
from tests.const import MOCK_BLE_DEVICE, NEGOTIATION_RESPONSES_SOLIX
from tests.helpers import MockDevice

COMMAND = SimpleNamespace(
    uuid=UUID_ZERO, handle=15, properties=["write-without-response", "write"]
)
TELEMETRY = SimpleNamespace(uuid=UUID_ZERO, handle=17, properties=["read", "notify"])


def use_services(mock_bluetooth: MockDevice, characteristics: list) -> None:
    """Make new clients expose only a blank service with these characteristics."""
    create = mock_bluetooth._establish.side_effect

    def create_blank(*args, **kwargs):
        client = create(*args, **kwargs)
        client.services = [
            SimpleNamespace(uuid=UUID_ZERO, characteristics=characteristics)
        ]

        async def start_notify(char, callback):
            if isinstance(char, str):
                raise BleakCharacteristicNotFoundError(char)
            await mock_bluetooth.start_notify(char, callback)

        client.start_notify.side_effect = start_notify
        return client

    mock_bluetooth._establish.side_effect = create_blank


@pytest.mark.asyncio
async def test_connects_with_blank_uuids(fast_sleep):
    """Negotiation should use the characteristics matched by their properties."""
    async with MockDevice() as mock_bluetooth:
        use_services(mock_bluetooth, [COMMAND, TELEMETRY])
        for expected, responses in NEGOTIATION_RESPONSES_SOLIX.items():
            mock_bluetooth.expect_ordered(
                bytes.fromhex(expected) if expected is not None else None,
                [bytes.fromhex(response) for response in responses],
            )

        device = F2000(MOCK_BLE_DEVICE)
        assert await device.connect()
        assert device.negotiated

        client = mock_bluetooth._current_mock_bleak_client
        assert client.start_notify.call_args.args[0] is TELEMETRY
        assert client.write_gatt_char.call_args_list
        for call in client.write_gatt_char.call_args_list:
            assert call.args[0] is COMMAND
        await device.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "characteristics", [[], [TELEMETRY], [COMMAND, TELEMETRY, TELEMETRY]]
)
async def test_unusable_table_releases_connection(characteristics):
    """If it is not certain which is which, drop the link rather than guess."""
    async with MockDevice() as mock_bluetooth:
        use_services(mock_bluetooth, characteristics)
        device = F2000(MOCK_BLE_DEVICE)
        with mock.patch("SolixBLE.device.clear_cache") as clear_cache:
            assert not await device.connect()

        client = mock_bluetooth._current_mock_bleak_client
        client.disconnect.assert_called_once()
        client.write_gatt_char.assert_not_called()
        clear_cache.assert_called_once()
        assert not device.connected
