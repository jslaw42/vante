"""A throwaway HTTP CONNECT proxy for the egress leak test in .github/workflows/images.yml.

    connect_proxy.py <port>

Stdlib only, so it runs on the adapters' shared Python base. It accepts `CONNECT host:port`,
connects, answers 200 and relays both ways, and prints each target it connected to, so the
job's log shows the traffic went through it. Anything else gets 405. Test use only: it has
no authentication and no limits.
"""

import asyncio
import sys

_CHUNK = 2**16


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.transport.abort()


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        method, target, _ = head.split(b"\r\n", 1)[0].decode("ascii").split(" ", 2)
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError(method)
        upstream_reader, upstream_writer = await asyncio.open_connection(
            host.strip("[]"), int(port)
        )
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
        writer.close()
        return
    print(f"CONNECT {target}", flush=True)
    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    try:
        await asyncio.gather(_pump(reader, upstream_writer), _pump(upstream_reader, writer))
    finally:
        writer.close()
        upstream_writer.close()


async def _serve(port: int) -> None:
    server = await asyncio.start_server(_handle, port=port)
    print(f"listening on {port}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(_serve(int(sys.argv[1])))
