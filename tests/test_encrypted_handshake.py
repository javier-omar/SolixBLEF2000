"""Tests for the encrypted handshake used by newer Anker firmware."""

import asyncio
import time
from unittest import mock

import pytest
from bleak import BleakError
from cryptography.hazmat.primitives.asymmetric.ec import (
    SECP256R1,
    generate_private_key,
)

from SolixBLE import C300, C1000, F2000, PrimeCharger160w
from SolixBLE import device as device_module
from SolixBLE import encrypted_handshake as handshake
from tests.const import MOCK_BLE_DEVICE

STATUS = bytes.fromhex("a10131") + b"".join(
    bytes([key]) + b"\x03\x02" + bytes([key, 0]) for key in range(0xA2, 0xE0)
)


class NewFirmware:
    """Simulates a device which only accepts the encrypted handshake."""

    def __init__(self, approved: bool = True, press: bool = True, refuse_all=False):
        self.approved = approved
        self.press = press
        self.refuse_all = refuse_all
        self.received: list[str] = []
        self.commands: list[tuple[str, bytes]] = []
        self.clients: list = []
        self.write_error = False

    async def establish(self, *args, disconnected_callback, **kwargs):
        client = mock.AsyncMock()
        client.is_connected = True
        self.secret = None

        async def start_notify(char, callback):
            self.notify = callback

        async def disconnect():
            client.is_connected = False

        async def write(char, data, response=False):
            if not client.is_connected:
                raise BleakError("Service Discovery has not been performed yet")
            await self.on_write(client, disconnected_callback, bytes(data))

        client.start_notify.side_effect = start_notify
        client.disconnect.side_effect = disconnect
        client.write_gatt_char.side_effect = write
        self.clients.append(client)
        return client

    def reply(self, cmd: str, plain: bytes, pattern="030001", head=b"", raw=False):
        body = plain if raw else handshake.encrypt(self.secret, plain)
        packet = C300(MOCK_BLE_DEVICE)._build_packet(
            bytes.fromhex(pattern), bytes.fromhex(cmd), head + body
        )
        # Like bleak each notification is processed in a new task
        asyncio.create_task(self.notify(17, bytearray(packet)))

    async def on_write(self, client, disconnected_callback, data: bytes):
        pattern, cmd, body = data[4:7].hex(), data[7:9].hex(), data[9:-1]
        self.received.append(cmd)
        if self.refuse_all or not int(cmd[0], 16) & 4:
            client.is_connected = False
            disconnected_callback(client)
            if self.write_error:
                raise BleakError("Unlikely Error")
            return

        plain = handshake.decrypt(self.secret, body)
        if pattern == "03000f":
            self.commands.append((cmd, plain))
            if cmd == "4040":
                sealed = handshake.encrypt(self.secret, b"\x00" + STATUS)
                self.reply("c840", sealed[:200], "03010f", b"\x12", raw=True)
                self.reply("c840", sealed[200:], "03010f", b"\x22", raw=True)
            return

        match cmd:
            case "4001":
                self.reply("4801", bytes.fromhex("00a10101"))
            case "4003":
                self.reply("4803", bytes.fromhex("00a10102a202fd00a30144a50102"))
            case "4029":
                self.reply("4829", bytes.fromhex("00a10103"))
            case "4005":
                assert plain[6:] == bytes.fromhex("a30120a402fd00a50144a60102")
                self.reply("4805", b"\x00")
            case "4021":
                key = generate_private_key(SECP256R1())
                self.reply(
                    "4821",
                    b"\x00" + handshake.parameter("a1", handshake.public_bytes(key)),
                )
                self.secret = handshake.agree_secret(key, plain[2:])
            case "4022":
                self.reply("4822", b"\x00")
            case "4027":
                assert plain[8:] == handshake.CLIENT_TOKEN
                if self.approved:
                    return self.reply("4827", b"\x00")
                self.reply("4827", bytes.fromhex("09a1021e00"))
                if self.press:
                    self.approved = True
                    asyncio.get_running_loop().call_later(
                        0.05, self.reply, "4827", b"\x00", "030101"
                    )


@pytest.fixture(autouse=True)
def forget_devices():
    """Do not let tests affect each other."""
    device_module._ENCRYPTED_ADDRESSES.clear()
    yield
    device_module._ENCRYPTED_ADDRESSES.clear()


@pytest.fixture
def firmware():
    """Patch connections to go to the simulated device."""
    simulated = NewFirmware()
    with mock.patch(
        "SolixBLE.device.establish_connection", side_effect=simulated.establish
    ):
        yield simulated


@pytest.mark.parametrize("write_error", [False, True])
@pytest.mark.parametrize("model", [F2000, C1000])
@pytest.mark.asyncio
async def test_falls_back_and_reads_status(firmware, fast_sleep, model, write_error):
    """A refused device should be retried, and then be fully usable."""
    firmware.write_error = write_error
    device = model(MOCK_BLE_DEVICE)
    assert await device.connect()
    assert firmware.received == [
        "0001", "4001", "4003", "4029", "4005", "4021", "4022", "4027", "4040",
    ]  # fmt: skip

    # Both halves of this arrive together
    status = await device.get_status_update()
    assert status["df"] == bytes.fromhex("02df00")
    assert device.available

    cmd, plain = firmware.commands[0]
    assert cmd == "4040"
    assert plain.startswith(bytes.fromhex("a10121fe0503"))
    assert abs(int.from_bytes(plain[-4:], "little") - time.time()) < 5
    await device.disconnect()


@pytest.mark.parametrize("model", [F2000, C1000])
@pytest.mark.asyncio
async def test_available_after_long_disconnect(firmware, fast_sleep, model):
    """An idle device sends nothing itself so must be asked after reconnecting."""
    device = model(MOCK_BLE_DEVICE)
    assert await device.connect()
    assert device.available

    # What happens when the device has been gone for longer than the limit
    firmware.clients[-1].is_connected = False
    device._reset_session(reset_data=True)
    assert not device.available
    updates = mock.Mock()
    device.add_callback(updates)

    assert await device.connect()
    assert device.available
    updates.assert_called()
    await device.disconnect()


@pytest.mark.asyncio
async def test_button_window_longer_than_negotiation_timeout(firmware):
    """The time the device allows for approval should be respected."""
    firmware.approved = firmware.press = False
    device = F2000(MOCK_BLE_DEVICE)
    device_module._ENCRYPTED_ADDRESSES.add(device.address)
    with mock.patch("SolixBLE.device.NEGOTIATION_TIMEOUT", 1.5):
        task = asyncio.create_task(device.connect())
        await asyncio.sleep(2.5)
        assert not task.done()
        firmware.reply("4827", b"\x00", "030101")
        assert await task
    await device.disconnect()


@pytest.mark.asyncio
async def test_remembers_handshake(firmware, fast_sleep):
    """Later connections, even by a new instance, should not be refused first."""
    first = F2000(MOCK_BLE_DEVICE)
    assert await first.connect()
    await first.disconnect()
    firmware.received.clear()
    second = F2000(MOCK_BLE_DEVICE)
    assert await second.connect()
    assert firmware.received[0] == "4001"
    await second.disconnect()


@pytest.mark.asyncio
async def test_button_approval(firmware, caplog):
    """The handshake should wait for the button without being restarted."""
    firmware.approved = False
    device = F2000(MOCK_BLE_DEVICE)
    assert await device.connect()
    assert "press its Bluetooth button within 30 seconds" in caplog.text
    assert firmware.received.count("4001") == 1
    await device.disconnect()


@pytest.mark.asyncio
async def test_button_not_pressed(firmware, fast_sleep, fast_timeouts):
    """A connection which is not approved should fail and be released."""
    firmware.approved = firmware.press = False
    device = F2000(MOCK_BLE_DEVICE)
    assert not await device.connect()
    assert not device.negotiated
    assert not firmware.clients[-1].is_connected


@pytest.mark.asyncio
async def test_gives_up_when_both_refused(firmware, fast_sleep):
    """Each handshake should be tried once and nothing remembered."""
    firmware.refuse_all = True
    device = F2000(MOCK_BLE_DEVICE)
    assert not await device.connect()
    assert firmware.received == ["0001", "4001"]
    assert not device_module._ENCRYPTED_ADDRESSES


@pytest.mark.asyncio
async def test_old_firmware_after_dropped_link(firmware, fast_sleep):
    """A device ignoring the encrypted handshake should not be waited on for long."""
    normal = firmware.on_write

    async def on_write(client, disconnected_callback, data):
        if data[7:9].hex() == "4001":
            firmware.received.append("4001")
        else:
            await normal(client, disconnected_callback, data)

    firmware.on_write = on_write
    assert not await C1000(MOCK_BLE_DEVICE).connect()
    assert firmware.received == ["0001", "4001"]
    assert not device_module._ENCRYPTED_ADDRESSES


@pytest.mark.asyncio
async def test_prime_does_not_fall_back(firmware, fast_sleep):
    """Prime devices have their own handshake which must not be replaced."""
    firmware.refuse_all = True
    assert not await PrimeCharger160w(MOCK_BLE_DEVICE).connect()
    assert len(firmware.clients) == 1


@pytest.mark.asyncio
async def test_pushed_telemetry(firmware, fast_sleep):
    """Telemetry should be read when split, not split, and ignored if corrupt."""
    device = F2000(MOCK_BLE_DEVICE)
    assert await device.connect()
    sealed = handshake.encrypt(firmware.secret, b"\x00" + STATUS)

    device._data = None
    firmware.reply("4402", b"\x00" + bytes(16), "03010f", raw=True)
    await asyncio.sleep(1)
    assert device._data is None

    firmware.reply("4402", sealed, "03010f", raw=True)
    await asyncio.sleep(1)
    assert device._data["a2"] == bytes.fromhex("02a200")

    device._data = None
    firmware.reply("c402", sealed[:200], "03010f", b"\x12", raw=True)
    firmware.reply("c402", sealed[200:], "03010f", b"\x22", raw=True)
    await asyncio.sleep(1)
    assert device._data["a2"] == bytes.fromhex("02a200")
    await device.disconnect()


@pytest.mark.parametrize(
    "cmd,plain,expected",
    [
        ("4001", "a1046e322d6b", "ff09200003000140010a8251e0cb51b937d236f517b96aab1aeb63ac495021c0"),
        ("4003", "a1046e322d6ba30120a40200f0", "ff09270003000140030a8251e0cb518ab3de100ac9bb3d74c04a9525fdfa55e3724e59219cce68"),
        ("4029", "a1046e322d6b", "ff09200003000140290a8251e0cb51b937d236f517b96aab1aeb63ac495021e8"),
        ("4005", "a1046e322d6ba30120a402fd00a50144a60102", "ff092d0003000140050a8251e0cb518ab3de100a344bca6791257881fa6e736be0cfc1ca8f043a38f8d52d225e"),
    ],
)  # fmt: skip
@pytest.mark.asyncio
async def test_matches_messages_accepted_by_f2000(cmd, plain, expected):
    """Messages should be identical to those a real F2000 accepted."""
    device = F2000(MOCK_BLE_DEVICE)
    device._client = mock.AsyncMock()
    await device._send_handshake(cmd, bytes.fromhex(plain))
    assert device._client.write_gatt_char.call_args.args[1].hex() == expected


@pytest.mark.parametrize(
    "offset,zone,expected",
    [
        (-14400, "AST", "a30440380000a50441535434"),
        (19800, "IST", "a304a8b2ffffa508" + b"IST-5:30".hex()),
        (0, "UTC", "a30400000000a504" + b"UTC0".hex()),
        (10800, "+03", "a304d0d5ffffa505" + b"LOC-3".hex()),
    ],
)
def test_timezone(offset, zone, expected):
    """The first case is what a real F2000 accepted."""
    local = mock.Mock(tm_gmtoff=offset, tm_zone=zone)
    with mock.patch.object(handshake.time, "localtime", return_value=local):
        assert handshake.timezone_parameters().hex() == expected
