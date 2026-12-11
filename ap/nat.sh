#!/bin/sh
# Usage: nat.sh [up|down]   (must run as root; default: up)
#
# https://superuser.com/questions/616642/how-to-use-nat-iptables-rules-for-hostapd
#
# Idempotent: `up` only adds a rule that is not already present, and `down`
# removes exactly the rules `up` added, so the unit can be restarted freely.

set -eu

. "$(dirname "$(readlink -f "$0")")/ap.env"

action=${1:-up}

# rule <table> <chain> <spec...>: apply the action for one rule.
rule() {
    table=$1 chain=$2
    shift 2
    case $action in
        up)   iptables -t "$table" -C "$chain" "$@" 2>/dev/null ||
                  iptables -t "$table" -A "$chain" "$@" ;;
        down) iptables -t "$table" -C "$chain" "$@" 2>/dev/null &&
                  iptables -t "$table" -D "$chain" "$@" || true ;;
        *)    echo "usage: $0 [up|down]" >&2; exit 2 ;;
    esac
}

[ "$action" = up ] && sysctl -qw net.ipv4.ip_forward=1

rule nat    POSTROUTING -o "$NIC" -j MASQUERADE
rule filter FORWARD -i "$NIC" -o "$WNIC" -m state --state RELATED,ESTABLISHED -j ACCEPT
rule filter FORWARD -i "$WNIC" -o "$NIC" -j ACCEPT
