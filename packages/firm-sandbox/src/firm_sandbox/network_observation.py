"""Bounded destination metadata; never inspect or retain application payloads.

With egress closed, the blocked bytes here are frames that tried to go around the proxy.
"""

import ipaddress
import struct
import threading
import time

from .egress_proxy import FairTable
from .packet_policy import ipv4

# The table gives rows up in the reverse of this order: frames the filter allowed are
# kept longest, then refused unicast, then refused broadcast and multicast chatter.
ALLOWED, BLOCKED, CHATTER = 0, 1, 2


class Traffic:
    """Outbound destinations within ``capacity`` rows.

    Frames carry no role, so rows are shared by tier and then max-min fairly by
    destination address: one address scanned across every port keeps only its share once
    others need room, and no refused frame displaces a destination the filter allowed.
    """

    def __init__(self, *, capacity=256, gateway="192.168.5.2"):
        self.capacity = capacity
        self.gateway = ipaddress.IPv4Address(gateway).packed
        self.broadcasts = {b"\xff" * 4, self.gateway[:3] + b"\xff"}
        self.destinations = FairTable(capacity)
        self.allowed_bytes = self.blocked_bytes = self.overflow_bytes = 0
        # Transport loss is distinct from policy refusals. Count frames rather
        # than bytes: recvmsg does not report the original size of a truncated one.
        self.dropped_frames = {
            direction: {reason: 0 for reason in ("would_block", "enobufs", "truncated")}
            for direction in ("outbound", "inbound")
        }
        self.started = time.time()
        self.lock = threading.Lock()

    def _tier(self, destination: bytes, allowed: bool) -> int:
        if allowed:
            return ALLOWED
        if destination in self.broadcasts or ipaddress.IPv4Address(destination).is_multicast:
            return CHATTER
        return BLOCKED

    def observe(self, frame, allowed):
        packet = ipv4(frame)
        if packet is None:
            return
        _, destination, protocol, payload = packet
        source_port, port = struct.unpack("!HH", payload[:4])
        if allowed and protocol == 6 and destination == self.gateway and source_port == 22:
            return  # The runtime's management SSH channel is not egress.
        key = (str(ipaddress.IPv4Address(destination)), port, "tcp" if protocol == 6 else "udp")
        now = time.time()
        with self.lock:
            if allowed:
                self.allowed_bytes += len(frame)
            else:
                self.blocked_bytes += len(frame)
            record = self.destinations.get(key)
            if record is None:
                tier = self._tier(destination, allowed)
                record = {
                    "address": key[0],
                    "port": port,
                    "protocol": key[2],
                    "first_seen": now,
                    "last_seen": now,
                    "allowed_bytes": 0,
                    "blocked_bytes": 0,
                }
                added, displaced = self.destinations.add(key, record, (tier, destination), tier)
                if displaced is not None:
                    self.overflow_bytes += displaced["allowed_bytes"] + displaced["blocked_bytes"]
                if not added:
                    self.overflow_bytes += len(frame)
                    return
            elif allowed and not record["allowed_bytes"]:
                # First allowed frame to a refused destination: it now ranks as allowed.
                self.destinations.move(key, (ALLOWED, destination), ALLOWED)
            else:
                self.destinations.touch(key)
            record["last_seen"] = now
            record["allowed_bytes" if allowed else "blocked_bytes"] += len(frame)

    def drop(self, direction, reason):
        with self.lock:
            self.dropped_frames[direction][reason] += 1

    def snapshot(self):
        with self.lock:
            return {
                "observed_at": time.time(),
                "since": self.started,
                "allowed_bytes": self.allowed_bytes,
                "blocked_bytes": self.blocked_bytes,
                # Bytes of destinations refused a row or given one up: counted, not shown.
                "overflow_bytes": self.overflow_bytes,
                "dropped_frames": {
                    direction: dict(counts) for direction, counts in self.dropped_frames.items()
                },
                "units": "outbound Ethernet bytes including headers and retransmissions",
                "destinations": [dict(item) for item in self.destinations.values()],
            }
