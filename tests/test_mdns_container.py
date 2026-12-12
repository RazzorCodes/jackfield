"""Opt-in mDNS bridge integration: five real Python peers, no static addresses.

JACKFIELD_MDNS_TEST=1 JACKFIELD_MDNS_IMAGE=jackfield-mdns-test:local \
    pytest -v -s tests/test_mdns_container.py
"""
import base64
import json
import os
import time
import uuid

import pytest

from mdns.containers import Peer, docker

pytestmark = pytest.mark.skipif(os.environ.get("JACKFIELD_MDNS_TEST") != "1",
                                reason="opt-in Docker/Avahi mDNS integration")
IMAGE = os.environ.get("JACKFIELD_MDNS_IMAGE", "jackfield-mdns-test:local")


def wait_for(predicate, description, timeout=80):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.25)
    pytest.fail(f"timed out waiting for {description}")


def test_mdns_discovery_and_address_change(tmp_path):
    result = docker("image", "inspect", IMAGE, check=False)
    if result.returncode:
        pytest.fail(f"image {IMAGE!r} is not available; build tests/mdns/Dockerfile first")
    network = "jf-mdns-" + uuid.uuid4().hex[:12]
    peers = []
    holder = network + "-address-holder"
    docker("network", "create", "--label", f"io.jackfield.mdns={network}", network)
    try:
        for i in range(5):
            peers.append(Peer(tmp_path, network, f"node-{i}", IMAGE))
        ids = {p.node for p in peers}

        def all_discovered():
            ready = True
            for peer in peers:
                peer.events()
                expected = ids - {peer.node}
                ready &= expected <= set(peer.discovered) and expected <= set(peer.command("peers"))
            return ready

        wait_for(all_discovered, "all mDNS discoveries and enrollments")
        first = peers[0]
        publication = first.command("send", payload=base64.b64encode(b"before").decode())
        assert publication["outcomes"] == {peer.node: "admitted" for peer in peers[1:]}
        for peer in peers[1:]:
            found = []
            def receives():
                found.extend(peer.events())
                return any(e["kind"] == "delivery" and e["id"] == publication["id"] for e in found)
            wait_for(receives, f"{peer.node} receives fanout")
            assert not any(e.get("reply_error") for e in found)
        replies = {}
        def all_replies():
            for event in first.events():
                if event["kind"] == "reply" and event["id"] == publication["id"]:
                    assert event["matched"]
                    assert base64.b64decode(event["payload"]) == publication["id"].encode()
                    assert event["peer"] not in replies
                    replies[event["peer"]] = True
            return set(replies) == ids - {first.node}
        wait_for(all_replies, "application replies from all peers")

        old_ip = first.ip()
        first.stop(crash=True)
        # Occupy the vacated address with an unrelated container. It is not a
        # mesh peer; the restarted node must then advertise a different address.
        docker("run", "--rm", "-d", "--name", holder, "--network", network,
               "--label", f"io.jackfield.mdns={network}", IMAGE, "python", "-c", "import time; time.sleep(300)")
        holder_ip = json.loads(docker("inspect", "--format", "{{json .NetworkSettings.Networks}}", holder).stdout)[network]["IPAddress"]
        assert holder_ip == old_ip, f"failed to occupy old address {old_ip}: got {holder_ip}"
        restarted = Peer(tmp_path, network, "node-0", IMAGE)
        peers[0] = restarted
        new_ip = restarted.ip()
        assert new_ip != old_ip
        for peer in peers[1:]:
            peer.discovered.pop("node-0", None)

        def address_changed():
            restarted.events()
            ready = ids - {restarted.node} <= set(restarted.command("peers"))
            for peer in peers[1:]:
                peer.events()
                ready &= new_ip in peer.discovered.get("node-0", "")
                ready &= new_ip in peer.command("peers").get("node-0", "")
            return ready
        wait_for(address_changed, f"discovery and reconnection on new IP {new_ip}", timeout=120)
        p = restarted.command("send", payload=base64.b64encode(b"after").decode())
        assert p["outcomes"] == {peer.node: "admitted" for peer in peers[1:]}
        for peer in peers[1:]:
            found = []
            def receives():
                found.extend(peer.events())
                return any(e["kind"] == "delivery" and e["id"] == p["id"] and
                           e["incarnation"] == 2 for e in found)
            wait_for(receives, f"{peer.node} receives rejoined message")
            assert not any(e.get("reply_error") for e in found)
        replies = set()
        def rejoined_replies():
            for event in restarted.events():
                if event["kind"] == "reply" and event["id"] == p["id"]:
                    assert event["matched"]
                    assert base64.b64decode(event["payload"]) == p["id"].encode()
                    replies.add(event["peer"])
            return replies == ids - {restarted.node}
        wait_for(rejoined_replies, "application replies after address change")
    finally:
        errors = []
        for peer in reversed(peers):
            if not peer.log.closed:
                try:
                    peer.stop()
                except Exception as exc:
                    errors.append(f"{peer.node}: {exc}")
        docker("rm", "-f", holder, check=False)
        result = docker("network", "rm", network, check=False)
        if result.returncode:
            errors.append(f"network {network}: {result.stderr}")
        if errors:
            raise RuntimeError("cleanup failed: " + "; ".join(errors))
