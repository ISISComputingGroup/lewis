import asyncio
import threading
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock

from lewis.adapters.udp import UDPAdapter, UDPInterface
from lewis.adapters.utils import Cmd, Var


class Device:
    value = 5

    def echo(self, x):
        return x.decode()

    def silent(self):
        return None


class Interface(UDPInterface):
    commands = [  # noqa: RUF012
        Cmd("echo", r"^E (\w+)$"),
        Cmd("silent", r"^S$"),
        Var("value", read_pattern=r"^V\?$", write_pattern=r"^V (\d+)$", argument_mappings=(int,)),
    ]

    def handle_error(self, request, error):
        return f"ERR {error}"


def _make_adapter() -> tuple[UDPAdapter, MagicMock, Device]:
    device = Device()
    interface = Interface()
    interface.device = device
    adapter = UDPAdapter({"bind_address": "127.0.0.1", "port": 0})
    adapter.interface = interface
    adapter.device_lock = threading.Lock()
    transport = MagicMock()
    adapter._transport = transport
    return adapter, transport, device


class TestUDPInterface(TestCase):
    def test_adapter_and_protocol(self):
        assert Interface().adapter == UDPAdapter
        assert Interface().protocol == "udp"

    def test_binding_device_binds_commands(self):
        interface = Interface()
        interface.device = Device()
        assert len(interface.bound_commands) == 4


class TestUDPAdapterDatagramReceived(TestCase):
    def test_cmd_reply_is_sent_to_sender(self):
        adapter, transport, _ = _make_adapter()
        adapter.datagram_received(b"E hello", ("1.2.3.4", 5))
        transport.sendto.assert_called_once_with(b"hello", ("1.2.3.4", 5))

    def test_var_read_and_write(self):
        adapter, transport, device = _make_adapter()
        adapter.datagram_received(b"V 42", ("h", 1))
        assert device.value == 42
        adapter.datagram_received(b"V?", ("h", 1))
        transport.sendto.assert_called_with(b"42", ("h", 1))

    def test_none_reply_sends_nothing(self):
        adapter, transport, _ = _make_adapter()
        adapter.datagram_received(b"S", ("h", 1))
        transport.sendto.assert_not_called()

    def test_unmatched_request_calls_handle_error(self):
        adapter, transport, _ = _make_adapter()
        adapter.datagram_received(b"nope", ("h", 1))
        transport.sendto.assert_called_once_with(b"ERR No command matched.", ("h", 1))


class TestUDPAdapterServer(IsolatedAsyncioTestCase):
    async def test_round_trip_over_socket(self):
        adapter, _, _ = _make_adapter()
        adapter._transport = None

        await adapter.start_server()
        assert adapter.is_running
        try:
            assert adapter._transport is not None
            port = adapter._transport.get_extra_info("sockname")[1]
            loop = asyncio.get_running_loop()
            received = loop.create_future()

            class Client(asyncio.DatagramProtocol):
                def datagram_received(self, data, addr):
                    received.set_result(data)

            client, _ = await loop.create_datagram_endpoint(Client, remote_addr=("127.0.0.1", port))
            try:
                client.sendto(b"E hi")
                assert await asyncio.wait_for(received, 5) == b"hi"
            finally:
                client.close()
        finally:
            await adapter.stop_server()

        assert not adapter.is_running
