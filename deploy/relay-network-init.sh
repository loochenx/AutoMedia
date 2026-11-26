#!/bin/sh
# Initialize the relay in the official Agent's bridge namespace. Never run on the host.
set -eu
# The relay root filesystem is read-only; keep the namespace lock in tmpfs.
export XTABLES_LOCKFILE=/tmp/automedia-xtables.lock

IPTABLES=/usr/sbin/iptables-nft
SETPRIV=/usr/bin/setpriv
SELF=/usr/local/sbin/automedia-relay-init.sh
PROC_STATUS="/proc/$$/status"
CHAIN=MA_AGENT_HAIRPIN
LAN_IP=${DRIVEMBY_AGENT_LAN_IP:-192.168.0.4}
BRIDGE_IP=${DRIVEMBY_AGENT_BRIDGE_IP:-172.17.0.1}
REDIRECT_PORT=${DRIVEMBY_AGENT_HAIRPIN_REDIRECT_PORT:-0}
READ_CAP=dac_override
EXPECTED_CAPS=0000000000000002

fail() {
    printf '%s\n' "Relay network initialization failed: $1" >&2
    exit 1
}

verify_runtime() {
    # Read this shell's status, rather than a healthcheck or another container's process.
    awk -v expected="$EXPECTED_CAPS" '
        /^CapEff:|^CapPrm:|^CapBnd:/ { if ($2 != expected) exit 1; capabilities++ }
        /^CapInh:|^CapAmb:/ { if ($2 != "0000000000000000") exit 1; empty++ }
        /^NoNewPrivs:/ { if ($2 != "1") exit 1; nnp++ }
        END { if (capabilities != 3 || empty != 2 || nnp != 1) exit 1 }
    ' "$PROC_STATUS" || fail 'runtime capabilities were not reduced as required'
}

if [ "${1:-}" = __automedia_verified_relay_exec__ ]; then
    shift
    verify_runtime
    exec "$@"
fi

private_ipv4() {
    case "$1" in ''|*[!0-9.]*) return 1 ;; esac
    printf '%s\n' "$1" | awk -F. '
        NF != 4 { exit 1 }
        { for (i = 1; i <= 4; i++) {
            if ($i == "" || $i > 255 || (length($i) > 1 && substr($i, 1, 1) == "0")) exit 1
          }
          if (!($1 == 10 || ($1 == 172 && $2 >= 16 && $2 <= 31) || ($1 == 192 && $2 == 168))) exit 1
        }
    '
}

private_ipv4 "$LAN_IP" || fail 'LAN address must be a private IPv4 literal'
private_ipv4 "$BRIDGE_IP" || fail 'bridge address must be a private IPv4 literal'
[ "$LAN_IP" != "$BRIDGE_IP" ] || fail 'LAN and bridge addresses must differ'
case "$REDIRECT_PORT" in
    0) ;;
    11580)
        [ -n "${DRIVEMBY_AGENT_HAIRPIN_REDIRECT_EVIDENCE:-}" ] \
            || fail 'redirect-port adaptation requires an explicit evidence reference'
        ;;
    *) fail 'only the observed redirect port 11580 can be enabled explicitly' ;;
esac

# Compose must also enforce network_mode: bridge, no host PID namespace, and no
# privileged mode. This catches an accidental host network even before touching NAT.
addresses=$(ip -4 -o addr show) || fail 'cannot inspect namespace addresses'
if printf '%s\n' "$addresses" | awk -v lan="$LAN_IP" -v bridge="$BRIDGE_IP" '
    { split($4, address, "/"); if (address[1] == lan || address[1] == bridge) found = 1 }
    END { exit !found }
'; then
    fail 'LAN or bridge host address is local; refusing a host namespace'
fi
routes=$(ip -4 route show default) || fail 'cannot inspect namespace route'
printf '%s\n' "$routes" | awk -v bridge="$BRIDGE_IP" '
    $1 == "default" { count++; if ($2 != "via" || $3 != bridge) bad = 1 }
    END { if (count != 1 || bad) exit 1 }
' || fail 'namespace is not using the expected Docker bridge gateway'

[ -x "$IPTABLES" ] || fail 'fixed nftables frontend is unavailable'
[ -x "$SETPRIV" ] || fail 'util-linux setpriv is unavailable'
if ! "$IPTABLES" -w 5 -t nat -S "$CHAIN" >/dev/null 2>&1; then
    "$IPTABLES" -w 5 -t nat -N "$CHAIN" || fail 'cannot create private NAT chain'
fi
# Only this application's chain is rebuilt. No global chain, table, route or
# sysctl is flushed or changed. Existing packets are unaffected by a restart.
"$IPTABLES" -w 5 -t nat -F "$CHAIN" || fail 'cannot reset private NAT chain'
"$IPTABLES" -w 5 -t nat -A "$CHAIN" -p tcp -d "$LAN_IP/32" --dport 8097 \
    -j DNAT --to-destination "$BRIDGE_IP:8097" || fail 'cannot install Agent return path'
if [ "$REDIRECT_PORT" = 11580 ]; then
    "$IPTABLES" -w 5 -t nat -A "$CHAIN" -p tcp -d "$LAN_IP/32" --dport 11580 \
        -j DNAT --to-destination "$BRIDGE_IP:11580" || fail 'cannot install observed redirect return path'
fi
if ! "$IPTABLES" -w 5 -t nat -C OUTPUT -j "$CHAIN" >/dev/null 2>&1; then
    "$IPTABLES" -w 5 -t nat -A OUTPUT -j "$CHAIN" || fail 'cannot attach private NAT chain'
fi

# Retain the existing NAS media ACL access; /media remains read-only. The
# official Agent has no network capabilities. NET_ADMIN and SETPCAP never
# reach the relay server, including after exec of a child process.
exec "$SETPRIV" --bounding-set="-all,+$READ_CAP" --inh-caps=-all --ambient-caps=-all \
    --no-new-privs -- "$SELF" __automedia_verified_relay_exec__ "$@"
