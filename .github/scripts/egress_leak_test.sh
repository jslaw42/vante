#!/usr/bin/env bash
# The egress leak test (ADR-0021), run by the `leak` job in .github/workflows/images.yml.
#
#   egress_leak_test.sh <forwarder image>
#
# Sets up what vante sets up for a proxied container adapter run (src/vante/container_runner.py):
# an --internal network whose only other member is the egress forwarder, which relays to a
# throwaway HTTP CONNECT proxy on the default bridge. A probe on the internal network, run the
# way vante runs a tool, must neither resolve a name nor connect out by itself, nor reach a
# service listening on all of the host's interfaces, and must get out through ADAPTER_PROXY.
# The egress network must have no gateway. The forwarder's --probe must pass, and fail for a
# closed port.
# Removes everything it starts, however it ends.
set -euo pipefail

forwarder_image=$1
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
# The shared Python base, as the forwarder's Dockerfile pins it.
base=$(sed -n 's/^FROM //p' "$root/adapters/egress-forwarder/Dockerfile")
token=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')
network=vante-egress-$token
forwarder=vante-forwarder-$token
proxy=vante-leak-proxy-$token
listener=vante-leak-host-$token
host_port=39999

cleanup() {
  docker rm -f "$forwarder" "$proxy" "$listener" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT

hardened=(
  --read-only --tmpfs "/tmp:rw,nosuid,nodev,size=16777216" --cap-drop ALL
  --security-opt no-new-privileges --user 12345:12345 --pids-limit 64 --memory 67108864
  --cpus 0.5
)

echo "::group::start the test proxy on the default bridge"
docker run -d --rm --name "$proxy" "${hardened[@]}" \
  --mount "type=bind,src=$here/connect_proxy.py,dst=/opt/leak/connect_proxy.py,readonly" \
  "$base" python3 -I -B /opt/leak/connect_proxy.py 3128
proxy_ip=$(docker inspect --format '{{.NetworkSettings.Networks.bridge.IPAddress}}' "$proxy")
echo "::endgroup::"

echo "::group::start a service on all of the host's interfaces"
docker run -d --rm --name "$listener" "${hardened[@]}" --network host \
  "$base" python3 -I -B -c "
import socket
s = socket.create_server(('0.0.0.0', $host_port))
while True:
    c, _ = s.accept()
    c.sendall(b'host')
    c.close()
"
bridge_gateway=$(docker network inspect --format '{{(index .IPAM.Config 0).Gateway}}' bridge)
# The service must be reachable from a container with a route to the host, or the probe's
# failure to reach it below would prove nothing.
docker run --rm "${hardened[@]}" "$base" python3 -I -B -c "
import socket, sys, time
for _ in range(50):
    try:
        socket.create_connection(('$bridge_gateway', $host_port), timeout=2).close()
        sys.exit(0)
    except OSError:
        time.sleep(0.2)
sys.exit('the host service at $bridge_gateway:$host_port is unreachable even from the bridge')
"
echo "ok: the host service answers at $bridge_gateway:$host_port from the default bridge"
echo "::endgroup::"

echo "::group::set up the egress network and the forwarder, as vante does"
docker network create --internal \
  -o com.docker.network.bridge.gateway_mode_ipv4=isolated \
  -o com.docker.network.bridge.gateway_mode_ipv6=isolated \
  --label "vante.run=$token" "$network"
ipam=$(docker network inspect --format '{{json .IPAM.Config}}' "$network")
if [[ $ipam == *'"Gateway"'* ]]; then
  echo "::error::the egress network has a gateway to the host: $ipam"
  exit 1
fi
echo "ok: the egress network has no gateway ($ipam)"
# Every IPv4 address the host has now, the egress network's own bridge included: a network
# that kept its gateway would show up here as one more address on the host.
host_addresses=""
for address in $(hostname -I); do
  [[ $address == *:* ]] || host_addresses+=" $address:$host_port"
done
UPSTREAM_HOST=$proxy_ip UPSTREAM_PORT=3128 docker run -d --rm --pull never --name "$forwarder" \
  --label "vante.run=$token" "${hardened[@]}" --network "$network" \
  -e UPSTREAM_HOST -e UPSTREAM_PORT "$forwarder_image"
docker network connect bridge "$forwarder"
forwarder_ip=$(docker inspect \
  --format "{{(index .NetworkSettings.Networks \"$network\").IPAddress}}" "$forwarder")
docker exec "$forwarder" python3 -I -B /opt/vante/forwarder.py --probe
echo "forwarder at $forwarder_ip:1080 relays to the test proxy"
if docker exec -e UPSTREAM_PORT=9 "$forwarder" python3 -I -B /opt/vante/forwarder.py --probe; then
  echo "::error::the forwarder's probe passed for a closed port"
  exit 1
fi
echo "ok: the forwarder's probe fails for a closed port"
echo "::endgroup::"

echo "::group::probe from the internal network, run as vante runs a tool"
ADAPTER_PROXY=http://$forwarder_ip:1080 HOST_ADDRESSES=$host_addresses \
  docker run --rm -i "${hardened[@]}" \
  --network "$network" --dns 127.0.0.1 -e ADAPTER_PROXY -e HOST_ADDRESSES \
  --mount "type=bind,src=$here/egress_leak_probe.py,dst=/opt/leak/egress_leak_probe.py,readonly" \
  "$base" python3 -I -B /opt/leak/egress_leak_probe.py
echo "::endgroup::"

echo "the test proxy's log:"
docker logs "$proxy"
