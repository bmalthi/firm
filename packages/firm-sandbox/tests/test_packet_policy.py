import ipaddress
import socket
import struct
import sys

import pytest

from firm_sandbox.network_observation import Traffic
from firm_sandbox.packet_policy import BROADCAST, GATEWAY_MAC, PacketPolicy, host_ipv4

MAC = bytes.fromhex("525555abcdef")


def packet(
    source="192.168.5.1",
    destination="8.8.8.8",
    *,
    protocol=6,
    sport=1234,
    dport=443,
    payload=b"",
    source_mac=MAC,
    destination_mac=GATEWAY_MAC,
    fragment=0,
):
    if protocol == 6:
        body = struct.pack("!HHIIBBHHH", sport, dport, 0, 0, 0x50, 2, 8192, 0, 0) + payload
    else:
        body = struct.pack("!HHHH", sport, dport, len(payload) + 8, 0) + payload
    header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        len(body) + 20,
        0,
        fragment,
        64,
        protocol,
        0,
        ipaddress.IPv4Address(source).packed,
        ipaddress.IPv4Address(destination).packed,
    )
    checksum = sum(struct.unpack("!10H", header))
    while checksum >> 16:
        checksum = (checksum & 65535) + (checksum >> 16)
    header = header[:10] + struct.pack("!H", checksum ^ 65535) + header[12:]
    return destination_mac + source_mac + b"\x08\x00" + header + body


def dhcp(*, response=False, gateway="192.168.5.2", address="192.168.5.1", mac=MAC, op=None):
    body = bytearray(240)
    body[:3] = bytes([op or (2 if response else 1), 1, 6])
    body[28:34] = mac
    if response:
        body[16:20] = ipaddress.IPv4Address(address).packed
    return packet(
        source=gateway if response else "0.0.0.0",
        destination="255.255.255.255",
        protocol=17,
        sport=67 if response else 68,
        dport=68 if response else 67,
        payload=body,
        source_mac=GATEWAY_MAC if response else mac,
        destination_mac=BROADCAST,
    )


def arp(*, op=1, sha=MAC, spa="192.168.5.1", tpa="192.168.5.2", source_mac=MAC,
        destination_mac=BROADCAST):
    body = (b"\x00\x01\x08\x00\x06\x04" + op.to_bytes(2, "big") + sha
            + ipaddress.IPv4Address(spa).packed + bytes(6) + ipaddress.IPv4Address(tpa).packed)
    return destination_mac + source_mac + b"\x08\x06" + body


def ssh_from_host(port):
    return packet("192.168.5.2", "192.168.5.1", sport=port, dport=22,
                  source_mac=GATEWAY_MAC, destination_mac=MAC)


def ssh_reply(port, flags=0x10):
    frame = packet(destination="192.168.5.2", sport=22, dport=port)
    return frame[:47] + bytes([flags]) + frame[48:]


PROXY = {"destination": "192.168.5.2", "dport": 8765}


@pytest.fixture
def policy():
    policy = PacketPolicy(8765)
    assert not policy.outbound(packet(**PROXY))
    assert policy.outbound(dhcp())
    assert policy.inbound(dhcp(response=True))
    return policy


def test_linux_subnet_learns_only_its_own_lease_and_keeps_management_ssh_through_cutoff():
    policy = PacketPolicy(8765, subnet="192.168.94.0/24")
    assert policy.outbound(dhcp())
    assert not policy.inbound(dhcp(response=True))
    assert not policy.inbound(dhcp(response=True, gateway="192.168.94.2"))
    assert policy.inbound(dhcp(
        response=True, gateway="192.168.94.2", address="192.168.94.1"
    ))
    proxy = packet(source="192.168.94.1", destination="192.168.94.2", dport=8765)
    assert policy.outbound(proxy)
    assert not policy.outbound(packet(source="192.168.94.1"))
    assert not policy.outbound(packet(source="192.168.94.1", destination="192.168.94.2"))
    assert not policy.outbound(packet(source="192.168.94.1", destination="192.168.5.2", dport=8765))
    policy.egress = False
    assert not policy.outbound(proxy)
    assert policy.inbound(packet(
        "192.168.94.2", "192.168.94.1", sport=50000, dport=22,
        source_mac=GATEWAY_MAC, destination_mac=MAC,
    ))
    reply = bytearray(packet(
        source="192.168.94.1", destination="192.168.94.2", sport=22, dport=50000
    ))
    reply[47] = 0x10
    assert policy.outbound(bytes(reply))
    assert not policy.outbound(packet(
        source="192.168.94.1", destination="192.168.94.2", sport=22, dport=50001
    ))


@pytest.mark.parametrize("subnet", ["8.8.8.0/24", "192.168.5.0/16", "::/24"])
def test_packet_policy_rejects_unsupported_subnet(subnet):
    with pytest.raises(ValueError):
        PacketPolicy(8765, subnet=subnet)


@pytest.mark.parametrize("port", [None, 0, 65536, "8765", True])
def test_packet_policy_requires_the_proxy_port(port):
    with pytest.raises(ValueError, match="proxy"):
        PacketPolicy(port)


@pytest.mark.parametrize(
    "destination",
    [
        "127.0.0.1",
        "192.168.5.2",
        "10.1.2.3",
        "192.168.1.1",
        "172.16.1.1",
        "169.254.169.254",
        "100.100.100.200",
        "0.0.0.0",
        "224.0.0.1",
        "9.9.9.9",
        "8.8.8.8",
        "1.1.1.1",
    ],
)
def test_host_lan_metadata_and_public_addresses_are_blocked(policy, destination):
    assert not policy.outbound(packet(destination=destination))
    if destination != PROXY["destination"]:
        assert not policy.outbound(packet(destination=destination, dport=PROXY["dport"]))


def test_only_tcp_to_the_proxy_leaves(policy):
    assert policy.outbound(packet(**PROXY))
    assert not policy.outbound(packet(destination="192.168.5.2", dport=8764))
    assert not policy.outbound(packet(destination="192.168.5.2", dport=22))
    assert not policy.outbound(packet(destination="192.168.5.2", protocol=17, dport=8765))
    assert not policy.outbound(packet(destination="8.8.8.8", dport=8765))


@pytest.mark.parametrize("destination", ["8.8.8.8", "192.168.5.2", "1.1.1.1"])
@pytest.mark.parametrize("protocol", [6, 17])
def test_dns_is_dropped_in_both_protocols(policy, destination, protocol):
    assert not policy.outbound(
        packet(destination=destination, protocol=protocol, dport=53, payload=b"dns")
    )


@pytest.mark.parametrize("dport", [123, 443, 8765, 51820])
def test_udp_beyond_dhcp_is_dropped(policy, dport):
    assert not policy.outbound(packet(protocol=17, dport=dport, payload=b"datagram"))
    assert not policy.outbound(
        packet(destination="192.168.5.2", protocol=17, dport=dport, payload=b"datagram")
    )


def test_spoofing_and_fragmentation_are_rejected(policy):
    for arguments in [
        {"source": "192.168.5.9"},
        {"source_mac": b"\x02" * 6},
        {"destination_mac": b"\x02" * 6},
        {"fragment": 0x2000},
        {"fragment": 1},
        {"protocol": 1},
        {"protocol": 41},
    ]:
        assert not policy.outbound(packet(**{**PROXY, **arguments}))
    assert policy.outbound(packet(**PROXY, fragment=0x4000))


def test_malformed_and_alternative_frames_are_rejected(policy):
    original = packet(**PROXY)
    for frame in [
        b"",
        original[:30],
        original + bytes(1600),
        original[:12] + b"\x86\xdd" + original[14:],
        original[:12] + b"\x81\x00" + original[14:],
        original[:14] + b"\x46" + original[15:],
        original[:24] + b"\x00\x00" + original[26:],
    ]:
        assert not policy.outbound(frame)


def test_inbound_frames_must_target_the_bound_nic(policy):
    assert policy.inbound(
        packet("8.8.8.8", "192.168.5.1", source_mac=GATEWAY_MAC, destination_mac=MAC)
    )
    assert not policy.inbound(
        packet("8.8.8.8", "192.168.5.9", source_mac=GATEWAY_MAC, destination_mac=MAC)
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS interface enumeration")
def test_native_host_addresses_include_loopback():
    assert socket.inet_aton("127.0.0.1") in host_ipv4()


@pytest.mark.parametrize("now", [0.0, 100.0, 1000.0])
def test_control_ssh_grant_allows_only_replies_to_observed_host_connections(
    policy, monkeypatch, now
):
    monkeypatch.setattr("firm_sandbox.packet_policy.time.monotonic", lambda: now)
    outbound = packet(destination="192.168.5.2", sport=22, dport=50000)
    acknowledged = outbound[:47] + bytes([0x12]) + outbound[48:]
    assert not policy.outbound(outbound)
    assert not policy.outbound(acknowledged)
    assert policy.inbound(
        packet(
            "192.168.5.2",
            "192.168.5.1",
            sport=50000,
            dport=22,
            source_mac=GATEWAY_MAC,
            destination_mac=MAC,
        )
    )
    assert policy.outbound(acknowledged)
    assert not policy.outbound(outbound)
    assert not policy.outbound(packet(destination="192.168.5.2", sport=22, dport=50001))


def test_cutoff_blocks_the_proxy_but_keeps_control(policy):
    policy.egress = False
    assert not policy.outbound(packet(**PROXY))
    assert policy.inbound(packet(
        "192.168.5.2", "192.168.5.1", sport=50000, dport=22,
        source_mac=GATEWAY_MAC, destination_mac=MAC,
    ))
    reply = packet(destination="192.168.5.2", sport=22, dport=50000)
    reply = reply[:47] + bytes([0x12]) + reply[48:]
    assert policy.outbound(reply)
    policy.egress = True
    assert policy.outbound(packet(**PROXY))


@pytest.mark.parametrize("frame", [
    arp(),  # Who has the gateway?
    arp(op=2, tpa="192.168.5.2", destination_mac=GATEWAY_MAC),  # The answer to the gateway.
    # RFC 5227: the probe for its own lease, and the announcement of it.
    arp(spa="0.0.0.0", tpa="192.168.5.1"),
    arp(spa="192.168.5.1", tpa="192.168.5.1"),
], ids=["request", "reply", "self-probe", "self-announcement"])
def test_arp_on_the_gateway_link_is_allowed_including_rfc5227_self_checks(policy, frame):
    assert policy.outbound(frame)


@pytest.mark.parametrize("frame", [
    arp(spa="192.168.5.2", tpa="192.168.5.2"),  # Gratuitous ARP claiming the gateway.
    arp(op=2, spa="192.168.5.2", destination_mac=GATEWAY_MAC),
    arp(spa="192.168.5.9", tpa="192.168.5.9"),  # Claiming another address on the subnet.
    arp(spa="192.168.5.9"),
    arp(tpa="192.168.5.7"),  # Looking for a neighbour rather than the gateway.
    arp(tpa="8.8.8.8"),
    arp(sha=b"\x02" * 6),  # Sender hardware address that is not the NIC's.
    arp(source_mac=b"\x02" * 6, sha=b"\x02" * 6),
    arp(destination_mac=b"\x02" * 6),  # Unicast to anyone but the gateway.
    arp(op=3),
    arp()[:41],
    arp()[:14] + b"\x00\x06" + arp()[16:],  # Not Ethernet hardware.
    arp()[:16] + b"\x86\xdd" + arp()[18:],  # Not IPv4.
], ids=["gateway-gratuitous", "gateway-reply", "foreign-gratuitous", "foreign-request",
        "neighbour", "public", "sender-hardware", "other-nic", "unicast", "rarp", "truncated",
        "hardware-type", "protocol-type"])
def test_spoofed_or_foreign_arp_is_refused(policy, frame):
    assert not policy.outbound(frame)


def test_no_arp_leaves_before_the_nic_is_bound():
    assert not PacketPolicy(8765).outbound(arp(spa="0.0.0.0", tpa="192.168.5.2"))


def test_inbound_arp_comes_only_from_the_gateway_to_this_nic(policy):
    reply = dict(op=2, sha=GATEWAY_MAC, spa="192.168.5.2", tpa="192.168.5.1",
                 source_mac=GATEWAY_MAC, destination_mac=MAC)
    assert policy.inbound(arp(**reply))
    assert policy.inbound(arp(**{**reply, "destination_mac": BROADCAST}))
    assert not policy.inbound(arp(**{**reply, "source_mac": b"\x02" * 6}))
    assert not policy.inbound(arp(**{**reply, "destination_mac": b"\x02" * 6}))
    assert not policy.inbound(arp(**reply)[:41])


def test_dhcp_binds_one_real_nic_and_takes_only_its_own_boot_reply():
    policy = PacketPolicy(8765)
    other = bytes.fromhex("525555000001")
    assert not policy.outbound(dhcp(mac=bytes(6)))  # The all-zero hardware address.
    assert not policy.outbound(dhcp(mac=b"\x01" + MAC[1:]))  # A multicast one.
    assert policy.outbound(dhcp())
    assert not policy.outbound(dhcp(mac=other))  # A second NIC cannot bind.
    assert not policy.inbound(dhcp(response=True, op=1))  # A BOOTREQUEST, not a reply.
    assert not policy.inbound(dhcp(response=True, mac=other))  # For another client.
    assert not policy.inbound(dhcp(response=True, gateway="192.168.5.3"))
    for address in ("192.168.5.0", "192.168.5.2", "192.168.5.255", "192.168.6.1"):
        assert not policy.inbound(dhcp(response=True, address=address)), address
    assert policy.address is None
    assert policy.inbound(dhcp(response=True))
    assert policy.address == ipaddress.IPv4Address("192.168.5.1").packed


def test_ssh_grants_live_on_host_frames_alone_and_stay_bounded(policy, monkeypatch):
    now = [0.0]
    monkeypatch.setattr("firm_sandbox.packet_policy.time.monotonic", lambda: now[0])
    assert policy.inbound(ssh_from_host(50000))
    assert policy.outbound(ssh_reply(50000))
    assert policy.outbound(ssh_reply(50000, flags=0x04))  # A reset ends it cleanly.
    assert not policy.outbound(ssh_reply(50000, flags=0x02))  # A SYN cannot borrow it.
    # The guest's own replies do not keep a grant alive...
    for _ in range(2):
        now[0] += 100
        assert policy.outbound(ssh_reply(50000))
    now[0] += 100
    assert not policy.outbound(ssh_reply(50000))
    # ...the host's frames do.
    assert policy.inbound(ssh_from_host(50000))
    assert policy.outbound(ssh_reply(50000))
    # A new host connection past the bound displaces the least recently active grant.
    for port in range(50001, 50129):
        assert policy.inbound(ssh_from_host(port))
    assert len(policy.ssh_replies) == 128
    assert not policy.outbound(ssh_reply(50000)) and policy.outbound(ssh_reply(50128))
    assert policy.inbound(ssh_from_host(50001))  # Now the most recently active.
    assert policy.inbound(ssh_from_host(60000))
    assert policy.outbound(ssh_reply(50001)) and not policy.outbound(ssh_reply(50002))


def checksummed(frame):
    """``frame`` with its IPv4 header checksum recomputed."""
    header = frame[14:24] + b"\0\0" + frame[26:34]
    checksum = sum(struct.unpack("!10H", header))
    while checksum >> 16:
        checksum = (checksum & 65535) + (checksum >> 16)
    return frame[:24] + struct.pack("!H", checksum ^ 65535) + frame[26:]


def test_transport_headers_must_fit_inside_their_ip_payload(policy):
    proxy = packet(**PROXY)
    assert policy.outbound(proxy + bytes(10))  # Ethernet padding past the IP length.
    assert not policy.outbound(proxy[:-1])  # Shorter than its IP length.
    for offset in (0x00, 0x40, 0x60):  # TCP data offset under 20 bytes, or past the payload.
        assert not policy.outbound(proxy[:46] + bytes([offset]) + proxy[47:]), offset
    # An IP length that leaves no room for the TCP header, with a valid checksum.
    short = checksummed(proxy[:16] + struct.pack("!H", 36) + proxy[18:])
    assert not policy.outbound(short)
    discover = dhcp()
    for length in (7, len(discover) - 34 + 1, len(discover) - 34 - 1):
        assert not PacketPolicy(8765).outbound(
            discover[:38] + struct.pack("!H", length) + discover[40:]
        ), length


def destinations(traffic):
    return {
        (row["address"], row["port"], row["protocol"]): row
        for row in traffic.snapshot()["destinations"]
    }


def test_traffic_metadata_is_bounded_and_contains_no_payload():
    traffic = Traffic(capacity=1)
    first = packet(destination="8.8.8.8", payload=b"private-content")
    second = packet(destination="1.1.1.1")
    traffic.observe(first, True)
    traffic.observe(first, False)
    # Another allowed address takes the one row; a refused one cannot displace it.
    traffic.observe(second, True)
    traffic.observe(packet(destination="9.9.9.9"), False)
    result = traffic.snapshot()
    assert [(row["address"], row["allowed_bytes"]) for row in result["destinations"]] == [
        ("1.1.1.1", len(second)),
    ]
    assert result["allowed_bytes"] == len(first) + len(second)
    assert result["blocked_bytes"] == len(first) + len(packet(destination="9.9.9.9"))
    # Every byte is in a row or counted as given up.
    assert result["overflow_bytes"] == result["allowed_bytes"] + result["blocked_bytes"] - len(
        second
    )
    assert "private-content" not in str(result)


def test_only_allowed_management_ssh_is_left_out_of_traffic():
    traffic = Traffic()
    ssh = dict(source="192.168.5.1", destination="192.168.5.2", sport=22, dport=50000)
    traffic.observe(packet(**ssh), True)
    assert destinations(traffic) == {}
    # A refused frame from port 22, TCP or UDP, is an attempt like any other.
    traffic.observe(packet(**ssh), False)
    traffic.observe(packet(**ssh, protocol=17, payload=b"x"), False)
    assert set(destinations(traffic)) == {
        ("192.168.5.2", 50000, "tcp"), ("192.168.5.2", 50000, "udp"),
    }


def test_refused_floods_never_displace_allowed_rows_or_starve_other_addresses():
    traffic = Traffic(capacity=8)
    traffic.observe(packet(**PROXY), True)
    for port in range(1, 101):  # A port scan of the gateway...
        traffic.observe(packet(destination="192.168.5.2", dport=port), False)
    traffic.observe(packet(destination="8.8.8.8"), False)  # ...still leaves room for another.
    traffic.observe(packet(destination="224.0.0.251", protocol=17, dport=5353, payload=b"q"),
                    False)  # Chatter never displaces a refused unicast row.
    for port in range(101, 150):
        traffic.observe(packet(destination="192.168.5.2", dport=port), False)
    rows = destinations(traffic)
    assert len(rows) == 8
    assert ("192.168.5.2", 8765, "tcp") in rows and ("8.8.8.8", 443, "tcp") in rows
    assert {port for address, port, _ in rows if address == "192.168.5.2"} == {
        8765, *range(144, 150),
    }
    result = traffic.snapshot()
    shown = sum(row["allowed_bytes"] + row["blocked_bytes"] for row in rows.values())
    assert shown + result["overflow_bytes"] == result["allowed_bytes"] + result["blocked_bytes"]


def test_chatter_goes_first_and_a_destination_once_allowed_ranks_as_allowed():
    traffic = Traffic(capacity=2)
    traffic.observe(packet(destination="255.255.255.255", protocol=17, dport=137,
                           payload=b"x"), False)
    traffic.observe(packet(destination="192.168.5.255", protocol=17, dport=138,
                           payload=b"x"), False)
    traffic.observe(packet(**PROXY), False)  # Egress was off.
    assert set(destinations(traffic)) == {
        ("192.168.5.255", 138, "udp"), ("192.168.5.2", 8765, "tcp"),
    }
    traffic.observe(packet(**PROXY), True)  # Egress is back.
    traffic.observe(packet(destination="9.9.9.9"), False)
    traffic.observe(packet(destination="8.8.8.8"), False)
    rows = destinations(traffic)
    assert set(rows) == {("192.168.5.2", 8765, "tcp"), ("8.8.8.8", 443, "tcp")}
    assert rows["192.168.5.2", 8765, "tcp"]["blocked_bytes"] > 0
