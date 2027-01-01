#!/usr/bin/env bash
# The ports in /etc/sovereign/direct-ports.conf answer only to the proxy and the home servers, so that nobody
# walks around the sign-in in front of a program. People use the names.
#
#   sovereign-direct-ports.sh start | stop      all ports of the file
#   sovereign-direct-ports.sh add PORT docker|host | del PORT
#
# The file:   allow ADDRESS        who may still come in directly, one per line
#             PORT docker|host     docker = published by a container, host = a program of the machine itself
# IPv6 is closed for these ports. Devices that arrive through a machine named in "allow" are let in as that machine.
set -Eeuo pipefail

conf="${DIRECT_PORTS_CONF:-/etc/sovereign/direct-ports.conf}"
card="${DIRECT_PORTS_CARD:-eth0}"
tag=sovereign-direct-ports

lines() { sed -e 's/#.*//' -e 's/[[:space:]]*$//' "$conf" | grep -v '^$' || true; }

valid_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && ((10#$1 >= 1 && 10#$1 <= 65535)) || { echo "Not a port: $1" >&2; exit 2; }; }

del() {
  valid_port "$1"
  local tables chain number
  for tables in iptables ip6tables; do
    for chain in DOCKER-USER INPUT; do
      while number="$("$tables" -w -n -L "$chain" --line-numbers 2>/dev/null | awk -v t="$tag:$1" '{for (i = 1; i <= NF; i++) if ($i == t) {print $1; exit}}')" \
        && [[ -n "$number" ]]; do
        "$tables" -w -D "$chain" "$number"
      done
    done
  done
}

add() {
  valid_port "$1"
  local chain match address
  case "$2" in
    docker) chain=DOCKER-USER; match=(-i "$card" -p tcp -m conntrack --ctdir ORIGINAL --ctorigdstport "$1") ;;
    host) chain=INPUT; match=(-i "$card" -p tcp --dport "$1") ;;
    *) echo "Port $1: docker or host, not $2" >&2; exit 2 ;;
  esac
  local allowed=()
  mapfile -t allowed < <(lines | awk '$1 == "allow" {print $2}')
  [[ ${#allowed[@]} -gt 0 ]] || { echo "No allow line in $conf: the proxy itself would be shut out." >&2; exit 2; }
  del "$1"
  iptables -w -I "$chain" 1 "${match[@]}" -m comment --comment "$tag:$1" -j DROP
  for address in "${allowed[@]}"; do
    iptables -w -I "$chain" 1 -s "$address" "${match[@]}" -m comment --comment "$tag:$1" -j RETURN
  done
  if ip6tables -w -n -L "$chain" >/dev/null 2>&1; then
    ip6tables -w -I "$chain" 1 "${match[@]}" -m comment --comment "$tag:$1" -j DROP
  fi
}

[[ -r "$conf" ]] || { echo "Missing $conf" >&2; exit 1; }
case "${1:-}" in
  start) while read -r port kind _; do add "$port" "$kind"; done < <(lines | awk '$1 != "allow"') ;;
  stop) while read -r port _; do del "$port"; done < <(lines | awk '$1 != "allow"') ;;
  add) add "${2:?port}" "${3:?docker or host}" ;;
  del) del "${2:?port}" ;;
  *) echo "Usage: $0 start | stop | add PORT docker|host | del PORT" >&2; exit 2 ;;
esac
