#!/bin/sh
# This is a fresh per-instance network namespace, never the host namespace.
set -eu
for tool in iptables ip6tables; do
    "$tool" -w -P OUTPUT DROP
    "$tool" -w -P INPUT DROP
    "$tool" -w -P FORWARD DROP
    "$tool" -w -F OUTPUT
    "$tool" -w -F INPUT
    "$tool" -w -F FORWARD
    # Only the trusted broker UID can initiate off-namespace traffic.
    "$tool" -w -A OUTPUT -m owner --uid-owner 1001 -j ACCEPT
    # Docker's embedded resolver forwards accepted DNS queries as UID 0 inside
    # this namespace. The agent cannot become UID 0 or reach 127.0.0.11 itself.
    "$tool" -w -A OUTPUT -m owner --uid-owner 0 -p udp --dport 53 -j ACCEPT
    "$tool" -w -A OUTPUT -m owner --uid-owner 0 -p tcp --dport 53 -j ACCEPT
    # Never allow OUTPUT by conntrack alone: an agent could reuse a closed DNS
    # socket's source port and inherit a trusted resolver's ESTABLISHED tuple.
    "$tool" -w -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
done
# Do NOT allow all of 127/8: Docker's 127.0.0.11 DNS forwards outside the box.
iptables -w -A OUTPUT -o lo -d 127.0.0.1/32 -j ACCEPT
iptables -w -A INPUT -i lo -s 127.0.0.1/32 -j ACCEPT
ip6tables -w -A OUTPUT -o lo -d ::1/128 -j ACCEPT
ip6tables -w -A INPUT -i lo -s ::1/128 -j ACCEPT
# Drop root AND every capability after installing the immutable initial firewall.
exec setpriv --reuid=1001 --regid=1001 --clear-groups \
    --inh-caps=-all --ambient-caps=-all --bounding-set=-all --no-new-privs \
    python -m arbiteros_kernel.runtime.broker
