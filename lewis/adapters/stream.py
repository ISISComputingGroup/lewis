# *********************************************************************
# lewis - a library for creating hardware device simulators
# Copyright (C) 2016-2021 European Spallation Source ERIC
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
# *********************************************************************

import asyncio
import inspect

from scanf import scanf_compile

from lewis.adapters.utils import bind_commands, regex
from lewis.core.adapters import Adapter
from lewis.core.devices import InterfaceBase
from lewis.core.logging import has_log
from lewis.core.utils import format_doc_text


@has_log
class StreamHandler:
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target, stream_server
    ) -> None:
        self._in_terminator = target.in_terminator.encode()
        self._readtimeout = target.readtimeout
        self._readtimer = 0
        self._target = target
        self._buffer = []

        self._stream_server = stream_server
        self._target.handler = self
        self._reader = reader
        self._writer = writer
        self._pending_read: asyncio.Task | None = None
        self._closing = False

        self._set_logging_context(target)

    async def process(self, msec) -> None:
        # Start a read operation if none is in flight
        if self._pending_read is None:
            self._pending_read = asyncio.ensure_future(self._reader.read(4096))

        # Process data if the read completed since the last tick
        if self._pending_read.done():
            try:
                chunk = self._pending_read.result()
            except Exception as e:  # ruff: ignore[BLE001]
                self._pending_read = None
                self.log.error("Error reading from client: %s", e)
                await self.handle_close()
                return
            self._pending_read = None

            if not chunk:  # EOF - client disconnected
                await self.handle_close()
                return

            self.collect_incoming_data(chunk)

            if self._in_terminator:
                while not self._closing and b"".join(self._buffer).find(self._in_terminator) != -1:
                    await self.found_terminator()

        # Timeout processing
        if not self._buffer:
            return

        if self._readtimer >= self._readtimeout and self._readtimeout != 0:
            if not self._in_terminator:
                # If no terminator is set, this timeout is the terminator
                await self.found_terminator()
            else:
                self._readtimer = 0
                request = self._get_request()
                with self._stream_server.device_lock:
                    error = RuntimeError("ReadTimeout while waiting for command terminator.")
                    reply = self._handle_error(request, error)
                await self._send_reply(reply)

        if self._buffer:
            self._readtimer += msec

    def collect_incoming_data(self, data) -> None:
        self._buffer.append(data)
        self._readtimer = 0

    def _get_request(self) -> bytes:
        data = b"".join(self._buffer)
        if self._in_terminator:
            term_pos = data.find(self._in_terminator)
            if term_pos != -1:
                request = data[:term_pos]
                remainder = data[term_pos + len(self._in_terminator) :]
                self._buffer = [remainder] if remainder else []
            else:
                request = data
                self._buffer = []
        else:
            request = data
            self._buffer = []
        self.log.debug("Got request %s", request)
        return request

    async def _push(self, reply) -> None:
        if self._closing:
            return
        try:
            if isinstance(reply, str):
                reply = reply.encode()
            out_terminator = (
                self._target.out_terminator.encode()
                if isinstance(self._target.out_terminator, str)
                else self._target.out_terminator
            )
            self._writer.write(reply + out_terminator)
            await self._writer.drain()
        except TypeError as e:
            self.log.error(f"Problem creating reply, type error {e}!")
        except OSError as e:
            self.log.error("Connection error while sending reply: %s", e)
            await self.handle_close()

    async def _send_reply(self, reply) -> None:
        if reply is not None:
            self.log.debug("Sending reply %s", reply)
            await self._push(reply)

    def _handle_error(self, request, error):
        self.log.debug("Error while processing request", exc_info=error)
        return self._target.handle_error(request, error)

    async def found_terminator(self) -> None:
        self._readtimer = 0

        request = self._get_request()

        with self._stream_server.device_lock:
            try:
                cmd = next(
                    (cmd for cmd in self._target.bound_commands if cmd.can_process(request)),
                    None,
                )

                if cmd is None:
                    raise RuntimeError("None of the device's commands matched.")

                self.log.info(
                    "Processing request %s using command %s",
                    request,
                    cmd.matcher.pattern,
                )

                reply = cmd.process_request(request)
            except Exception as error:  # ruff: ignore[BLE001]
                reply = self._handle_error(request, error)

        await self._send_reply(reply)

    def unsolicited_reply(self, reply) -> None:
        if self._closing:
            return
        self.log.debug("Sending unsolicited reply %s", reply)
        if self._stream_server._loop is None:
            raise RuntimeError("Cannot send unsolicited reply: server not started.")
        asyncio.run_coroutine_threadsafe(self._push(reply), self._stream_server._loop).result(
            timeout=5.0
        )

    async def handle_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._target.handler is self:
            del self._target.handler
        if self._pending_read is not None and not self._pending_read.done():
            self._pending_read.cancel()
            try:
                await self._pending_read
            except asyncio.CancelledError:
                pass  # Suppress RuntimeWarning for not awaiting a cancelled task
        self._pending_read = None
        sock = self._writer.get_extra_info("socket")
        if sock is not None:
            try:
                self.log.info("Closing connection to client %s:%s", *sock.getpeername())
            except OSError:
                self.log.info("Closing connection to client (peer address unavailable)")
        if not self._writer.is_closing():
            self._writer.close()
        try:
            await self._writer.wait_closed()
        except OSError:
            self.log.debug("Connection reset by peer while waiting for close")
        self._stream_server.remove_handler(self)


@has_log
class StreamServer:
    def __init__(self, host, port, target, device_lock) -> None:
        self.host = host
        self.port = port
        self.target = target
        self.device_lock = device_lock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server = None
        self._accepted_connections: list[StreamHandler] = []

        self._set_logging_context(target)

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(
            self._handle_accept,
            host=self.host,
            port=self.port,
            backlog=5,
            reuse_address=True,
            start_serving=True,
        )
        self.log.info("Listening on %s:%s", self.host, self.port)

    def _handle_accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                self.log.info("Client connected from %s:%s", *sock.getpeername())
            except OSError:
                self.log.info("Client connected (peer address unavailable)")
        handler = StreamHandler(reader, writer, self.target, self)
        self._accepted_connections.append(handler)

    def remove_handler(self, handler) -> None:
        try:
            self._accepted_connections.remove(handler)
        except ValueError:
            pass  # Removed from another path

    async def close(self) -> None:
        if self._server is not None:
            self.log.info("Shutting down server, closing all remaining client connections.")
            self._server.close()

            # Close all open sockets and clear the connection list.
            for handler in list(self._accepted_connections):
                await handler.handle_close()

            self._accepted_connections = []
            await self._server.wait_closed()
            self._loop = None

    async def process(self, msec) -> None:
        for handler in list(self._accepted_connections):
            await handler.process(msec)


class scanf(regex):
    """
    Interprets the specified pattern as a scanf format. Internally, the scanf_ package is used
    to transform the format into a regular expression. Please consult the documentation of scanf_
    for valid pattern specifications.

    By default, the resulting regular expression matches exactly. Consider this example:

    .. sourcecode:: Python

        exact = scanf("T=%f")
        not_exact = scanf("T=%f", exact_match=False)

    The first pattern only matches the string ``T=4.0``, whereas the second would also match
    ``T=4.0garbage``. Please note that the specifiers like ``%f`` are automatically turned into
    groups in the generated regular expression.

    :param pattern: Scanf format specification.
    :param exact_match: Match only if the entire string matches.

    .. _scanf: https://github.com/joshburnett/scanf
    """

    def __init__(self, pattern, exact_match=True) -> None:
        self._scanf_pattern = pattern

        generated_regex, self._argument_mappings = scanf_compile(pattern)
        regex_pattern = generated_regex.pattern

        if exact_match:
            regex_pattern = f"^{regex_pattern}$"

        super().__init__(regex_pattern)

    @property
    def pattern(self):
        return self._scanf_pattern

    @property
    def argument_mappings(self):
        return self._argument_mappings


class StreamAdapter(Adapter):
    """
    The StreamAdapter is the bridge between the Device Interface and the TCP Stream networking
    backend implementation.

    Available adapter options are:

     - bind_address: IP of network adapter to bind on (defaults to 0.0.0.0, or all adapters)
     - port: Port to listen on (defaults to 9999)
     - telnet_mode: When True, overrides in- and out-terminator for CRNL (defaults to False)

    :param options: Dictionary with options.
    """

    default_options = {"telnet_mode": False, "bind_address": "0.0.0.0", "port": 9999}  # ruff: ignore[RUF012]

    def __init__(self, options=None) -> None:
        super().__init__(options)
        self._server = None

    @property
    def documentation(self):
        commands = [
            "{}:\n{}".format(
                cmd.matcher.pattern,
                format_doc_text(cmd.doc or inspect.getdoc(cmd.func) or ""),
            )
            for cmd in sorted(self.interface.bound_commands, key=lambda x: x.matcher.pattern)
        ]

        options = format_doc_text(
            f"Listening on: {self._options.bind_address}\nPort: {self._options.port}\nRequest terminator: {self.interface.in_terminator!r}\nReply terminator: {self.interface.out_terminator!r}"
        )

        return "\n\n".join(
            [
                inspect.getdoc(self.interface) or "",
                "Parameters\n==========",
                options,
                "Commands\n========",
            ]
            + commands
        )

    async def start_server(self) -> None:
        """
        Starts the TCP stream server, binding to the configured host and port.
        Host and port are configured via the command line arguments.

        .. note:: The server does not process requests unless
                  :meth:`handle` is called in regular intervals.

        """
        if self._server is None:
            if self._options.telnet_mode:
                self.interface.in_terminator = "\r\n"
                self.interface.out_terminator = "\r\n"

            self._server = StreamServer(
                self._options.bind_address,
                self._options.port,
                self.interface,
                self.device_lock,
            )

            await self._server.start()

    async def stop_server(self) -> None:
        if self._server is not None:
            await self._server.close()
            self._server = None

    @property
    def is_running(self):
        return self._server is not None

    async def handle(self, cycle_delay=0.1) -> None:
        """
        Spend approximately ``cycle_delay`` seconds to process requests to the server.

        :param cycle_delay: S
        """
        await self._server.process(int(cycle_delay * 1000))
        await asyncio.sleep(cycle_delay)


class StreamInterface(InterfaceBase):
    r"""
    This class is used to provide a TCP-stream based interface to a device.

    Many hardware devices use a protocol that is based on exchanging text with a client via
    a TCP stream. Sometimes RS232-based devices are also exposed this way via an adapter-box.
    This adapter makes it easy to mimic such a protocol.

    This class has the following attributes which may be overridden by subclasses:

     - protocol: What this interface is called for purposes of the -p commandline option.
       Defaults to "stream".
     - in_terminator, out_terminator: These define how lines are terminated when transferred
       to and from the device respectively. They are stripped/added automatically.
       Inverse of protocol file InTerminator and OutTerminator. The default is ``\\r``.
     - readtimeout: How many msec to wait for additional data between packets, once transmission
       of an incoming command has begun. Inverse of ReadTimeout in protocol files.
       Defaults to 100 (ms). Set to 0 to disable timeout completely.
     - commands: A list of :class:`~lewis.adapters.utils.CommandBase`-objects that define mappings between protocol
       and device/interface methods/attributes.

    By default, commands are expressed as regular expressions, a simple example may look like this:

    .. sourcecode:: Python

        class SimpleDeviceStreamInterface(StreamInterface):
            commands = [
                Cmd('set_speed', r'^S=([0-9]+)$', argument_mappings=[int]),
                Cmd('get_speed', r'^S\?$')
                Var('speed', read_pattern=r'^V\?$', write_pattern=r'^V=([0-9]+)$')
            ]

            def set_speed(self, new_speed):
                self.device.speed = new_speed

            def get_speed(self):
                return self.device.speed

    The interface has two commands, ``S?`` to return the speed and ``S=10`` to set the speed
    to an integer value. It also exposes the same speed attribute as a variable, using auto-
    generated ``V?`` and ``V=10`` commands.

    As in the :class:`lewis.adapters.epics.EpicsInterface`, it does not matter whether the
    wrapped method is a part of the device or of the interface, this is handled automatically when
    a new device is assigned to the ``device``-property.

    In addition, the :meth:`handle_error`-method can be overridden. It is called when an exception
    is raised while handling commands.
    """

    protocol = "stream"

    in_terminator = "\r"
    out_terminator = "\r"

    readtimeout = 100

    commands = None

    def __init__(self) -> None:
        super().__init__()
        self.bound_commands = None

    @property
    def adapter(self):
        return StreamAdapter

    def _bind_device(self) -> None:
        """
        This method implements ``_bind_device`` from :class:`~lewis.core.devices.InterfaceBase`.
        It binds Cmd and Var definitions to implementations in Interface and Device.
        """
        self.bound_commands = bind_commands(self.commands, self, self.device)

    def handle_error(self, request, error) -> None:
        """
        Override this method to handle exceptions that are raised during command processing.
        The default implementation does nothing, so that any errors are silently ignored.

        :param request: The request that resulted in the error.
        :param error: The exception that was raised.
        """
