#!/bin/sh
# netagent: adds cross-zone delay and counts bytes for one cluster member.
#   netagent run              set up delay + counters, then stay running
#   netagent delay            set up (or redo) the delay
#   netagent counters         print counters: dir peer class packets bytes
#   netagent counters-reset   set all counters back to zero
# The member's container borrows this container's network:
#   https://docs.docker.com/reference/compose-file/services/#network_mode

# Stop on any error or unset variable.
#   https://pubs.opengroup.org/onlinepubs/9699919799/utilities/V3_chap02.html
set -eu

# ---- settings ---------------------------------------------------------------

TOPOLOGY=/topology.txt   # one member per line: name ip region zone kind
DEVICE=eth0              # the container's network card

ME=${MEMBER_NAME:?MEMBER_NAME must be set}
ZONE_DELAY=${ZONE_DELAY:-500us}       # one way, so a round trip adds ~1 ms
REGION_DELAY=${REGION_DELAY:-30ms}    # one way, so a round trip adds ~60 ms

# CockroachDB ports: SQL = apps, RPC = node to node.
#   https://www.cockroachlabs.com/docs/stable/cockroach-start
SQL_PORT=26257
RPC_PORT=26357

# ---- reading the topology ---------------------------------------------------

# Columns 3 and 4 of my own line.
#   https://pubs.opengroup.org/onlinepubs/9699919799/utilities/awk.html
MY_REGION=$(awk -v me="$ME" '$1 == me { print $3 }' "$TOPOLOGY")
MY_ZONE=$(awk -v me="$ME" '$1 == me { print $4 }' "$TOPOLOGY")

# Every line except comments and my own.
other_members() {
    grep -v '^#' "$TOPOLOGY" | grep -v "^$ME "
}

# ---- 1. delay -----------------------------------------------------------------
#   https://man7.org/linux/man-pages/man8/tc.8.html
#   https://man7.org/linux/man-pages/man8/tc-prio.8.html
#   https://man7.org/linux/man-pages/man8/tc-netem.8.html
#   https://man7.org/linux/man-pages/man8/tc-u32.8.html

setup_delay() {
    if [ "${DISABLE_DELAY:-0}" = "1" ]; then
        echo "netagent: simulated delay disabled; traffic counters remain enabled" >&2
        return
    fi
    # Remove old lanes if there are any.
    tc qdisc del dev "$DEVICE" root 2>/dev/null || true

    # 3 lanes; the priomap (16 zeros) puts every packet in lane 1:1 by default.
    tc qdisc add dev "$DEVICE" root handle 1: prio bands 3 \
        priomap 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0

    # Lane 1:2 = other zone, lane 1:3 = other region.
    tc qdisc add dev "$DEVICE" parent 1:2 handle 20: netem delay "$ZONE_DELAY"
    tc qdisc add dev "$DEVICE" parent 1:3 handle 30: netem delay "$REGION_DELAY"

    other_members | while read -r name ip region zone kind; do
        if [ "$region" != "$MY_REGION" ]; then
            lane=1:3
        elif [ "$zone" != "$MY_ZONE" ]; then
            lane=1:2
        else
            continue    # same zone: no delay
        fi
        # Packets to this IP go into this lane.
        tc filter add dev "$DEVICE" parent 1: protocol ip prio 1 \
            u32 match ip dst "$ip/32" flowid "$lane"
    done
}

# ---- 2. counting --------------------------------------------------------------
#   https://man7.org/linux/man-pages/man8/iptables.8.html
#   https://man7.org/linux/man-pages/man8/iptables-extensions.8.html
#   https://wiki.archlinux.org/title/Iptables

# Make an empty chain $1 and send every packet in built-in chain $2 through it first.
make_empty_chain() {
    chain=$1
    builtin=$2
    iptables -N "$chain" 2>/dev/null || iptables -F "$chain"        # create, or empty if it exists
    if ! iptables -C "$builtin" -j "$chain" 2>/dev/null; then       # not hooked in yet?
        iptables -I "$builtin" 1 -j "$chain"                        # hook it in at the top
    fi
}

# 3 counting rules for one member. RETURN = count it, then carry on (never blocks).
# First matching rule wins, so each packet is counted once.
add_counting_rules() {
    chain=$1
    name=$2
    which_ip=$3     # -d (destination) for XZ_OUT, -s (source) for XZ_IN
    ip=$4
    # multiport --ports matches the port on either end (requests and replies).
    iptables -A "$chain" "$which_ip" "$ip" -p tcp -m multiport --ports "$SQL_PORT" \
        -m comment --comment "$name sql" -j RETURN
    iptables -A "$chain" "$which_ip" "$ip" -p tcp -m multiport --ports "$RPC_PORT" \
        -m comment --comment "$name rpc" -j RETURN
    iptables -A "$chain" "$which_ip" "$ip" \
        -m comment --comment "$name other" -j RETURN
}

# Rebuilding is also how we reset: new rules start at zero
# (iptables -Z can't zero rules with comments on this iptables version).
setup_counters() {
    make_empty_chain XZ_OUT OUTPUT    # packets this member sends
    make_empty_chain XZ_IN INPUT      # packets this member receives
    other_members | while read -r name ip region zone kind; do
        add_counting_rules XZ_OUT "$name" -d "$ip"
        add_counting_rules XZ_IN  "$name" -s "$ip"
    done
}

# -v counts, -x exact numbers, -n plain IPs. A rule line looks like
# "120 45000 RETURN ... /* roach5 rpc */": $1 packets, $2 bytes, label at the end.
print_chain() {
    dir=$1
    chain=$2
    iptables -L "$chain" -v -x -n | awk -v dir="$dir" '$(NF-3) == "/*" { print dir, $(NF-2), $(NF-1), $1, $2 }'
}

print_counters() {
    print_chain out XZ_OUT
    print_chain in  XZ_IN
}

# ---- commands -----------------------------------------------------------------

command=${1:-run}

case "$command" in
    run)
        setup_delay
        setup_counters
        echo "netagent: $ME ready (zone delay $ZONE_DELAY, region delay $REGION_DELAY)"
        exec sleep infinity    # stay running; the member uses this network
        ;;
    delay)
        setup_delay
        ;;
    counters)
        print_counters
        ;;
    counters-reset)
        setup_counters
        ;;
    *)
        echo "usage: netagent run|delay|counters|counters-reset" >&2
        exit 2
        ;;
esac
