from __future__ import annotations

import typing
if typing.TYPE_CHECKING:
    from robonet.endpoint.hardware_system import RobotHardware
    from robonet.endpoint.radio_system import RobotRadio

import asyncio
from robonet import liveness
from robonet.logging_setup import setup_logging
log = setup_logging()
import robonet.endpoint.settings as settings_


settings = settings_.get()


class RobotNode:
    def __init__(self, radio: 'RobotRadio', hardware: 'RobotHardware'):
        self.radio = radio
        self.hardware = hardware
        self.loop = None

    def update_server_ip(self, ip):
        self.hardware.update_server_ip(ip)

    def start(self):
        self.hardware.start()

    def stop(self):
        self.hardware.stop()
        self.hardware.halt()

    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.radio.setup(self)
        self.hardware.setup(self)
        liveness.start('endpoint')
        try:
            await asyncio.gather(
                *self.radio.async_loops(),
                *self.hardware.async_loops(),
            )
        finally:
            self.radio.stop()
            self.hardware.stop()
            self.hardware.halt()
