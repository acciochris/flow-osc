import asyncio
import logging
import struct

from bleak import BleakScanner, BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError

from pythonosc.udp_client import SimpleUDPClient
from pythonosc.osc_message import OscMessage
from pythonosc.osc_bundle import OscBundle

logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

AUTH = bytes.fromhex("3901900ce7b35e247955a227c3af332a111780")


def ble_encode(opcode: int, data):
    # join the arguments together into bytes and add checksum at end
    buffer = b"".join(
        x.to_bytes(max(1, (x.bit_length() + 7) // 8), "big") for x in [opcode, *data]
    )
    return buffer + (sum(buffer) & 0xFF).to_bytes()


def osc_receive(client: SimpleUDPClient, timeout: float = 0, interval: float = 0):
    msgs = []
    buffer = client.receive(timeout=timeout)

    while buffer:
        if OscBundle.dgram_is_bundle(buffer):
            msgs.extend(OscBundle(buffer))
        else:
            msgs.append(OscMessage(buffer))
        buffer = client.receive(timeout=interval)

    return msgs


def osc_parse_volumes(msgs: list[OscMessage]):
    updates = []
    for msg in msgs:
        components = msg.address.split("/")
        if components[-1] != "volume":
            continue

        value = int(msg.params[0] * 0xFF)

        if components[-2] == "master":
            updates.append((0, value))
        elif components[-2].isdigit():
            updates.append((int(components[-2]), value))
    return updates


class FLOW8:
    LAYER_MAP = {
        0xF: 0,
        0xB: 1,
        0xA: 2,
        0xD: 3,
        0xC: 4,
    }
    LAYER_MAP_INV = [0xF, 0xB, 0xA, 0xD, 0xC]
    NUM_FADERS = 6

    def __init__(
        self,
        ble_client: BleakClient,
        ble_char: BleakGATTCharacteristic,
        osc_client: SimpleUDPClient,
    ) -> None:
        self.faders = [
            [0 for _ in range(FLOW8.NUM_FADERS)]
            for _ in range(len(FLOW8.LAYER_MAP_INV))
        ]
        self.master = 0
        self.current_layer = 0
        self._switching_layers = False
        self.ble_client = ble_client
        self.ble_char = ble_char
        self.osc_client = osc_client

    def ble_receive(self, _sender, buffer: bytearray):
        logger.debug("received: %s", buffer.hex(" "))
        (opcode,) = struct.unpack_from("!H", buffer)
        data = buffer[2:]

        match opcode:
            # fader position change
            case 0x0601:
                # changing faders during layer switch is unsafe
                if self._switching_layers:
                    return

                fader, layer, value = struct.unpack("!BBBx", data)
                logger.debug("fader: %x, layer: %x, value: %x", fader, layer, value)

                if 0 <= fader < FLOW8.NUM_FADERS:
                    self.faders[FLOW8.LAYER_MAP[layer]][fader] = value
                    self.osc_update_fader(fader, value)

                elif fader == layer:  # master fader
                    self.master = value
                    self.osc_update_fader(-1, value, master=True)

            # layer change
            case 0x4101:
                (layer,) = struct.unpack("!Bx", data)
                self.switch_layer(FLOW8.LAYER_MAP[layer])
                logger.debug("switched to layer %x", layer)

            case _:
                logger.warning("unknown opcode %x", opcode)

    def switch_layer(self, layer):
        if self.current_layer == layer:
            return

        # clear osc messages
        while self.osc_client.receive():
            pass

        self._switching_layers = True
        self.osc_client.send_message("/device/track/bank/select", layer + 1)

        # wait for message
        buffer = self.osc_client.receive(0.2)

        if not buffer:  # no message received
            asyncio.create_task(self._switch_layer_impl(layer))
            return

        try:
            if OscBundle.dgram_is_bundle(buffer):
                msgs = list(OscBundle(buffer))
            else:
                msgs = [OscMessage(buffer)]
        except Exception as e:
            logger.debug(str(e))
            asyncio.create_task(self._switch_layer_impl(layer))
            return

        for msg in msgs:
            logger.debug(str(msg))

        asyncio.create_task(self._switch_layer_impl(layer, msgs[1:]))

    async def _switch_layer_impl(self, layer, msgs: list[OscMessage] | None = None):
        old_layer = self.current_layer
        self.current_layer = layer

        logger.debug("here")

        if msgs is not None:
            faders = set(range(FLOW8.NUM_FADERS))
            to_be_updated = []

            # explicitly specified values from REAPER
            for msg in msgs:
                components = msg.address.split("/")
                if components[-1] != "volume" or not components[-2].isdigit():
                    continue

                fader = int(components[-2]) - 1
                faders.remove(fader)

                value = int(msg.params[0] * 0xFF)
                if self.faders[layer][fader] != value:
                    self.faders[layer][fader] = value
                    to_be_updated.append((fader, self.faders[layer][fader]))

            # remaining faders not explicitly specified
            for fader in faders:
                if self.faders[old_layer][fader] == self.faders[layer][fader]:
                    continue

                self.faders[layer][fader] = self.faders[old_layer][fader]
                to_be_updated.append((fader, self.faders[layer][fader]))

            logger.debug(str(to_be_updated))

            for fader, value in to_be_updated:
                await self.ble_update_fader(
                    layer=layer,
                    fader=fader,
                    value=value,
                )

        await self.ble_update_fader(
            layer=layer,
            fader=FLOW8.LAYER_MAP_INV[layer],
            value=self.master,
        )

        self._switching_layers = False

    async def ble_update_multiple(self, updates: list[tuple[int, int, int]]):
        for layer, fader, value in updates:
            await self.ble_update_fader(
                layer=layer,
                fader=fader,
                value=value,
            )

    async def ble_update_fader(self, layer, fader, value):
        flow8_layer = FLOW8.LAYER_MAP_INV[layer]
        await self.ble_client.write_gatt_char(
            self.ble_char,
            ble_encode(0x0601, [fader, flow8_layer, value]),
            response=True,
        )

    def osc_update_fader(self, fader, value, master: bool = False):
        if master:
            self.osc_client.send_message("/master/volume", value / 0xFF)
        else:
            self.osc_client.send_message(f"/track/{fader + 1}/volume", value / 0xFF)

        # receive the response if possible, but we don't need to do anything
        self.osc_client.receive()

    async def osc_initialize(self):
        # select the right bank, but we ignore the response cuz we don't know what state
        # reaper was in previously
        self.osc_client.send_message("/device/track/bank/select", self.current_layer + 1)
        osc_receive(self.osc_client, timeout=0.5, interval=0.1)

        # refresh control surfaces
        self.osc_client.send_message("/action", 41743)
        for fader, value in osc_parse_volumes(
            osc_receive(self.osc_client, timeout=1, interval=0.5)
        ):
            if fader == 0 and self.master != value:
                self.master = value
                await self.ble_update_fader(
                    layer=self.current_layer,
                    fader=FLOW8.LAYER_MAP_INV[self.current_layer],
                    value=value,
                )
            elif self.faders[self.current_layer][fader - 1] != value:
                self.faders[self.current_layer][fader - 1] = value
                await self.ble_update_fader(
                    layer=self.current_layer, fader=fader - 1, value=value
                )


async def main():
    logger.info("connecting to FLOW 8 LE...")
    while not (flow8_ble := await BleakScanner.find_device_by_name("FLOW 8 LE")):
        await asyncio.sleep(1)
        logger.info("device not found, retrying...")

    async with BleakClient(flow8_ble, pair=True) as client:
        logger.info("connected to FLOW 8 LE")

        char = client.services.get_characteristic(
            "0034594a-a8e7-4b1a-a6b1-cd5243059a57"
        )
        if char is None:
            raise RuntimeError("characteristic not found")

        osc_client = SimpleUDPClient("127.0.0.1", 3641, timeout=0)
        flow8 = FLOW8(client, char, osc_client=osc_client)

        await client.write_gatt_char(char, AUTH, response=True)
        logger.info("authenticated")

        await flow8.osc_initialize()

        try:
            await client.start_notify(char, flow8.ble_receive)
        except BleakError:
            pass

        logger.info("notification started")

        # initialize fader banks
        # for i in [4, 3, 2, 1, 0]:
        #     flow8.switch_layer(i)

        while True:
            await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
