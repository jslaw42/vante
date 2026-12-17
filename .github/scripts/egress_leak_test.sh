#!/usr/bin/env bash
# The egress leak test (ADR-0021), run by the `leak` job in .github/workflows/images.yml.
#
#   egress_leak_test.sh <forwarder image>
#
# Sets up what vante sets up for a proxied container adapter run (src/vante/container_runner.py):
# an --internal network whose only other member is the egress forwarder, which relays to a
# throwaway HTTP CONNECT proxy on the default bridge. A probe on the internal network, run the
# way vante runs a tool, must neither resolve a name nor connect out by itself, and must get
# out through ADAPTER_PROXY. The forwarder's --probe must pass, and fail for a closed port.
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

cleanup() {
  docker rm -f "$forwarder" "$proxy" >/dev/null 2>&1 || true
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

echo "::group::set up the egress network and the forwarder, as vante does"
docker network create --internal --label "vante.run=$token" "$network"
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
ADAPTER_PROXY=http://$forwarder_ip:1080 docker run --rm -i "${hardened[@]}" \
  --network "$network" --dns 127.0.0.1 -e ADAPTER_PROXY \
  --mount "type=bind,src=$here/egress_leak_probe.py,dst=/opt/leak/egress_leak_probe.py,readonly" \
  "$base" python3 -I -B /opt/leak/egress_leak_probe.py
echo "::endgroup::"

echo "the test proxy's log:"
docker logs "$proxy"
