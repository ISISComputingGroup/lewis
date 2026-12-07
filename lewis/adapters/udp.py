"""
UDP adapter. Each datagram is one request, matched against the interface's ``commands``
in the same way as :class:`~lewis.adapters.stream.StreamInterface`.
"""

import asyncio
from typing import cast

from lewis.adapters.utils import Cmd, Func, Var, bind_commands
from lewis.core.adapters import Adapter
from lewis.core.devices import InterfaceBase


class UDPAdapter(Adapter, asyncio.DatagramProtocol):
    """
    Available options are:

     - bind_address: IP to bind on (defaults to 0.0.0.0)
     - port: Port to listen on (defaults to 9999)
    """

    default_options = {"bind_address": "0.0.0.0", "port": 9999}  # ruff: ignore [RUF012]

    def __init__(self, options=None) -> None:
        super().__init__(options)
        self._transport: asyncio.DatagramTransport | None = None

    async def start_server(self) -> None:
        self._transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self, local_addr=(self._options.bind_address, self._options.port)
        )

    async def stop_server(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    @property
    def is_running(self) -> bool:
        return self._transport is not None

    async def handle(self, cycle_delay=0.1) -> None:
        await asyncio.sleep(cycle_delay)

    def datagram_received(self, data, addr) -> None:
        interface = cast(UDPInterface, self.interface)
        with self.device_lock:
            try:
                cmd = next(c for c in interface.bound_commands if c.can_process(data))
                reply = cmd.process_request(data)
            except StopIteration:
                reply = interface.handle_error(data, RuntimeError("No command matched."))
            except Exception as error:  # ruff: ignore [BLE001]
                reply = interface.handle_error(data, error)

        if reply is not None and self._transport is not None:
            self._transport.sendto(reply if isinstance(reply, bytes) else str(reply).encode(), addr)


class UDPInterface(InterfaceBase):
    """
    This class is used to provide a UDP based interface for a device which responds to commands.

    It does not currently handle sending unsolicited traffic - it just responds to datagrams which are received.
    Commands returning ``None`` send no reply.
    """

    protocol = "udp"
    commands: list[Cmd | Var] | None = None

    def __init__(self) -> None:
        super().__init__()
        self.bound_commands: list[Func] = []

    @property
    def adapter(self):
        return UDPAdapter

    def _bind_device(self) -> None:
        """
        This method implements ``_bind_device`` from :class:`~lewis.core.devices.InterfaceBase`.
        It binds Cmd and Var definitions to implementations in Interface and Device.
        """
        self.bound_commands = bind_commands(self.commands, self, self.device)

    def handle_error(self, request, error) -> bytes | str | None:
        """
        Override this method to handle exceptions raised during command processing. The return
        value (if not ``None``) is sent back as the reply. The default implementation does nothing.
        """
        return None
