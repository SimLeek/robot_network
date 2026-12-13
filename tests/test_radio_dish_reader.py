"""
tests/test_radio_dish_reader.py

receive_objs_encrypted against a real local RADIO -> DISH pair over UDP: objects still arrive (one part
and many parts), and the event loop stays idle while nothing is sent. Awaiting recv on a DISH socket
through pyzmq's asyncio wrapper spun the loop ~58,000 times a second with nothing to receive (the
socket's descriptor always reads as ready), taking a core and the GIL from the brain's video thread.
"""

import asyncio
import os
import threading
import time
import unittest

import zmq
import zmq.asyncio

from robonet.buffers.buffer_handling import pack_obj, unpack_obj
from robonet.buffers.buffer_objects import WhoAreYou
from robonet.receive_callbacks import receive_objs_encrypted
from robonet.util import SecureRadioEngine

PORT = 47911


class TestDishReader(unittest.TestCase):

    def _run(self, send, seconds):
        """Runs the receive coroutine on a DISH socket for `seconds` while `send(radio, engine)` runs on a
        thread; returns (objects received, event loop iterations)."""
        psk = os.urandom(32)
        got = []
        actx = zmq.asyncio.Context()
        dish = actx.socket(zmq.DISH)
        dish.setsockopt(zmq.LINGER, 0)
        dish.bind(f'udp://127.0.0.1:{PORT}')
        dish.join('direct')
        sctx = zmq.Context()
        radio = sctx.socket(zmq.RADIO)
        radio.setsockopt(zmq.LINGER, 0)
        radio.connect(f'udp://127.0.0.1:{PORT}')
        engine = SecureRadioEngine(psk)
        recv = receive_objs_encrypted(psk=psk, obj_handlers={'WhoAreYou': lambda topic, o: got.append(o)},
                                      unpack_obj_func=unpack_obj)
        ticks = [0]

        async def main():
            loop = asyncio.get_running_loop()
            orig = loop._run_once

            def counted():
                ticks[0] += 1
                orig()
            loop._run_once = counted
            task = asyncio.create_task(recv(dish))
            await asyncio.sleep(0.2)  # reader thread up
            th = threading.Thread(target=send, args=(radio, engine))
            th.start()
            await asyncio.sleep(seconds)
            th.join()
            task.cancel()
            await asyncio.sleep(0.15)  # reader thread notices the stop (100 ms recv timeout)

        try:
            asyncio.run(main())
        finally:
            radio.close()
            dish.close()
            sctx.term()
            actx.term()
        return got, ticks[0]

    def test_objects_arrive_single_and_multi_part(self):
        small = WhoAreYou(hostname='bee', endpoint_type='desktop')

        def send(radio, engine):
            data = pack_obj(small)
            for uid in range(5):
                engine.send_burst(threading.Lock(), radio, uid, [data])
                time.sleep(0.02)
            parts = [data[i:i + 3] for i in range(0, len(data), 3)]  # many parts, reassembled
            engine.send_burst(threading.Lock(), radio, 9, parts)
        got, _ = self._run(send, 0.6)
        self.assertEqual(len(got), 6)  # 5 one-part + 1 many-part
        self.assertTrue(all(type(o) is WhoAreYou for o in got))

    def test_event_loop_idle_without_traffic(self):
        got, ticks = self._run(lambda radio, engine: None, 1.0)
        self.assertEqual(got, [])
        # cleanup_loop wakes 10x/s; the old asyncio recv on DISH spun tens of thousands of times a second
        self.assertLess(ticks, 200, f'{ticks} event loop iterations in ~1.35 s with nothing received')


if __name__ == '__main__':
    unittest.main()
