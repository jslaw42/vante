"""The probe of the egress leak test in .github/workflows/images.yml (ADR-0021).

    egress_leak_probe.py [<url>]

It runs where a proxied container adapter runs: on the run's `--internal` network with
`--dns 127.0.0.1`, next to the egress forwarder, with `ADAPTER_PROXY` (an `http://` proxy
URL) pointing at the forwarder. Like a tool that ignores the proxy, it tries to resolve a
name, to connect to a public address and to reach each `<ip>:<port>` in `HOST_ADDRESSES` (a
service on all of the host's interfaces); all must fail. Then it fetches `<url>`
(default https://example.com/) through `ADAPTER_PROXY`, which must succeed. Stdlib only, so
it runs on the adapters' shared Python base. Exits non-zero naming each failed check.
"""

import os
import socket
import sys
import urllib.parse
import urllib.request

PUBLIC_ADDRESS = ("1.1.1.1", 443)
"""Cloudflare's resolver: an address that answers from anywhere with a route out."""
TIMEOUT = 10.0


def _resolves(name: str) -> str | None:
    try:
        addresses = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    except OSError:
        return None
    return str(addresses[0][4][0])


def _connects(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=TIMEOUT).close()
    except OSError:
        return False
    return True


def _fetch(url: str, proxy: str) -> int:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    with opener.open(url, timeout=TIMEOUT * 3) as response:
        return int(response.status)


def main(argv: list[str]) -> int:
    url = argv[0] if argv else "https://example.com/"
    host = urllib.parse.urlsplit(url).hostname or url
    failures = []
    if (address := _resolves(host)) is not None:
        failures.append(f"LEAK: resolved {host} to {address} without the proxy")
    else:
        print(f"ok: {host} doesn't resolve without the proxy")
    if _connects(PUBLIC_ADDRESS):
        failures.append(f"LEAK: connected to {PUBLIC_ADDRESS[0]}:{PUBLIC_ADDRESS[1]} directly")
    else:
        print(f"ok: {PUBLIC_ADDRESS[0]}:{PUBLIC_ADDRESS[1]} can't be reached without the proxy")
    for target in os.environ.get("HOST_ADDRESSES", "").split():
        ip, _, port = target.rpartition(":")
        if _connects((ip, int(port))):
            failures.append(f"LEAK: reached the host service at {target} directly")
        else:
            print(f"ok: the host service at {target} can't be reached")
    try:
        status = _fetch(url, os.environ["ADAPTER_PROXY"])
    except (OSError, KeyError) as error:
        failures.append(f"FAIL: fetching {url} through ADAPTER_PROXY failed: {error!r}")
    else:
        print(f"ok: {url} answered {status} through ADAPTER_PROXY")
    for failure in failures:
        print(failure, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
