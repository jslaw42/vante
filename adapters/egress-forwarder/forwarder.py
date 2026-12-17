"""The egress forwarder: relays a proxied run's TCP connections to its proxy (ADR-0021).

vante starts it for each proxied container adapter run. It listens on port 1080 of the run's
`--internal` network, where it is the only thing the tool's container can reach, and relays
each connection's bytes, unchanged and both ways, to the proxy at `UPSTREAM_HOST` and
`UPSTREAM_PORT` over its second leg, on a bridge. It never looks inside the traffic, so it
works for every proxy protocol, and the proxy's address reaches it only through its
environment, never argv.

With `--probe` it checks that the relay is listening and that the proxy accepts a TCP
connection. vante runs that with `docker exec` before the tool starts, and refuses the run if
it fails. Errors name the reason, never the proxy's address.

Stdlib only, one thread: the container's pids limit stays small however many connections the
tool opens.
"""

import asyncio
import os
import socket
import sys
import time
from collections.abc import Mapping, Sequence

PORT = 1080
CONNECT_TIMEOUT = 10.0
LISTEN_WAIT = 5.0
_CHUNK = 2**16

type Address = tuple[str, int]


def upstream(env: Mapping[str, str]) -> Address:
    """The proxy's host and port from `env`; exits when they are missing or invalid."""
    host, port = env.get("UPSTREAM_HOST", ""), env.get("UPSTREAM_PORT", "")
    if not host or not port.isdigit() or not 0 < int(port) < 2**16:
        raise SystemExit("UPSTREAM_HOST and UPSTREAM_PORT must name the proxy")
    return host, int(port)


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy one direction until EOF, then half-close; a broken side ends both directions."""
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        writer.transport.abort()


async def _relay(
    address: Address, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
) -> None:
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            proxy_reader, proxy_writer = await asyncio.open_connection(*address)
    except (OSError, TimeoutError):
        client_writer.transport.abort()
        return
    try:
        await asyncio.gather(_pump(client_reader, proxy_writer), _pump(proxy_reader, client_writer))
    finally:
        client_writer.close()
        proxy_writer.close()


async def serve(address: Address) -> None:
    """Relay every connection to port `PORT` to `address`, until killed."""

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _relay(address, reader, writer)

    server = await asyncio.start_server(relay, port=PORT)
    async with server:
        await server.serve_forever()


def probe(address: Address) -> int:
    """0 when the relay listens and the proxy accepts a connection; else a reason on stderr."""
    deadline = time.monotonic() + LISTEN_WAIT
    while True:
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=1).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                print("the forwarder isn't listening", file=sys.stderr)
                return 2
            time.sleep(0.1)
    try:
        socket.create_connection(address, timeout=CONNECT_TIMEOUT).close()
    except OSError as error:
        print(f"upstream unreachable: {error.strerror or error}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    address = upstream(env)
    if list(argv) == ["--probe"]:
        return probe(address)
    if argv:
        raise SystemExit("usage: forwarder.py [--probe]")
    asyncio.run(serve(address))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
