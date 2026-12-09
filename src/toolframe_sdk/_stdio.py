"""Connect the worker's inherited binary pipes to its RPC peer."""

import asyncio
import os
import sys

from .contracts import MAX_FRAME_BYTES


class _PipeReader:
    def __init__(self, stream):
        self.stream = stream

    async def readline(self):
        return await asyncio.to_thread(self.stream.readline, MAX_FRAME_BYTES + 1)


class _PipeWriter:
    def __init__(self, stream):
        self.stream = stream
        self.pending = b""

    def write(self, data):
        # RpcPeer serializes each write/drain pair.
        self.pending = data

    async def drain(self):
        data, self.pending = self.pending, b""
        await asyncio.to_thread(self._write, data)

    def _write(self, data):
        self.stream.write(data)
        self.stream.flush()

    def close(self):
        self.stream.close()

    async def wait_closed(self):
        pass


async def open_protocol_streams():
    # Reserve a copy for RPC before redirecting accidental plugin stdout to stderr.
    output_fd = os.dup(sys.stdout.fileno())
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(output_fd, os.O_BINARY)
        # The child ends of subprocess.PIPE are synchronous Windows handles.
        # A Proactor cannot attach these inherited handles to its completion port.
        output = os.fdopen(output_fd, "wb")
        return _PipeReader(sys.stdin.buffer), _PipeWriter(output)

    loop = asyncio.get_running_loop()
    output = os.fdopen(output_fd, "wb", buffering=0)
    try:
        reader = asyncio.StreamReader(limit=MAX_FRAME_BYTES)
        await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
        )
        transport, protocol = await loop.connect_write_pipe(
            lambda: asyncio.streams.FlowControlMixin(loop=loop), output
        )
    except BaseException:
        output.close()
        raise
    return reader, asyncio.StreamWriter(transport, protocol, None, loop)
