"""Jackrabbit Python bindings: real local meshes, no Avahi required."""
import gc
import time

import pytest
import jackfield


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    pytest.fail("timed out waiting for mesh condition")


def event(mesh, kind, timeout=10):
    seen = []
    def find():
        seen.extend(mesh.drain_events())
        return next((entry for entry in seen if entry.kind == kind), None)
    return wait_for(find, timeout)


@pytest.fixture
def pair(tmp_path):
    a = jackfield.Mesh("a", str(tmp_path / "a"), topics=["ping", "pong"])
    b = jackfield.Mesh("b", str(tmp_path / "b"), topics=["ping"], static_peers={"a": a.address})
    try:
        wait_for(lambda: "b" in a.peers() and "a" in b.peers())
        yield a, b
    finally:
        b.close()
        a.close()


def test_fanout_delivery_and_application_reply(pair):
    a, b = pair
    publication = a.publish("ping", "v1", b"hello", labels={"application": "demo"})
    assert publication.recipients == ["b"]
    assert publication.outcome("b") == "admitted"  # not application completion
    delivery = event(b, "delivery")
    assert delivery.peer_id == "a"
    message = delivery.message
    assert message.id == publication.id
    assert message.kind == "ping"
    assert message.etag == "v1"
    assert message.payload == b"hello"
    assert message.labels == {"application": "demo"}
    assert message.timestamp[0] == 1
    delivery.respond(b"processed")
    with pytest.raises(RuntimeError, match="responder"):
        delivery.respond(b"twice")
    reply = event(a, "reply")
    assert reply.peer_id == "b" and reply.message_id == publication.id
    assert reply.payload == b"processed"
    assert publication.append_reply(reply)
    assert not publication.append_reply(reply)
    assert publication.replies == {"b": b"processed"}
    assert publication.missing_replies == []
    assert a.dropped_events == b.dropped_events == 0


def test_addressed_bypasses_subscription_and_missing_peer_is_offline(pair):
    a, b = pair
    assert a.publish("unsubscribed", "v", b"x").recipients == []
    direct = a.publish("unsubscribed", "v", b"x", peer_id="b")
    assert direct.recipients == ["b"]
    assert direct.outcome("b") == "admitted"
    assert event(b, "delivery").message.labels["peer_id"] == "b"
    offline = a.publish("ping", "v", b"x", peer_id="missing")
    assert offline.outcome("missing") == "offline"
    with pytest.raises(ValueError, match="not a recipient"):
        offline.outcome("someone-else")


def test_input_validation_and_close(tmp_path):
    with pytest.raises(ValueError):
        jackfield.Mesh("", str(tmp_path / "x"))
    with pytest.raises(ValueError):
        jackfield.Mesh("a", str(tmp_path / "x"), event_capacity=0)
    with pytest.raises(ValueError):
        jackfield.Mesh("a", str(tmp_path / "x"), discovery_interface="lo")
    with pytest.raises(ValueError):
        jackfield.Mesh("a", str(tmp_path / "x"), known_ids=["a"])
    with pytest.raises(ValueError):
        jackfield.Mesh("a", str(tmp_path / "x"), static_peers={"b": "http://host:1234"})
    with jackfield.Mesh("a", str(tmp_path / "a")) as mesh:
        assert not mesh.closed
        with pytest.raises(ValueError):
            mesh.publish("", "v", b"")
        with pytest.raises(ValueError):
            mesh.publish("ping", "v", b"x" * (128 * 1024 + 1))
        with pytest.raises(ValueError):
            mesh.publish("ping", "v", b"", peer_id="a", labels={"peer_id": "b"})
    assert mesh.closed
    mesh.close()
    with pytest.raises(RuntimeError, match="closed"):
        mesh.publish("ping", "v", b"")
    with pytest.raises(RuntimeError, match="closed"):
        with mesh:
            pass


def test_clock_lock_released_and_incarnation_advances(tmp_path):
    state = str(tmp_path / "state")
    a = jackfield.Mesh("a", state, topics=["ping"])
    with pytest.raises(RuntimeError):
        jackfield.Mesh("a", state, topics=["ping"])
    b = jackfield.Mesh("b", str(tmp_path / "b"), topics=["ping"], static_peers={"a": a.address})
    try:
        wait_for(lambda: "b" in a.peers())
        a.publish("ping", "v", b"first")
        assert event(b, "delivery").message.timestamp[0] == 1
        a.close()
        a = jackfield.Mesh("a", state, topics=["ping"], static_peers={"b": b.address})
        wait_for(lambda: "b" in a.peers())
        a.publish("ping", "v", b"second")
        assert event(b, "delivery").message.timestamp[0] == 2
    finally:
        a.close()
        b.close()


def test_event_overflow_is_visible(tmp_path):
    a = jackfield.Mesh("a", str(tmp_path / "a"), topics=["ping"], event_capacity=1)
    b = jackfield.Mesh("b", str(tmp_path / "b"), topics=["ping"], static_peers={"a": a.address})
    try:
        wait_for(lambda: "a" in b.peers() and "b" in a.peers())
        # Leave the registration event in a's bounded queue.
        p = b.publish("ping", "v", b"test")
        assert p.outcome("a") == "admitted"
        wait_for(lambda: a.dropped_events > 0)
        assert len(a.drain_events()) == 1
    finally:
        a.close()
        b.close()


def test_drop_stops_mesh_and_releases_clock(tmp_path):
    state = str(tmp_path / "state")
    mesh = jackfield.Mesh("a", state)
    del mesh
    gc.collect()
    reopened = jackfield.Mesh("a", state)
    reopened.close()
