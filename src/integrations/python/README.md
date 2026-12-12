# Jackfield for Python

`jackfield` exposes the Jackrabbit peer mesh. Each `Mesh` runs its own listener, connections, and optional Avahi discovery in the background. It uses plaintext TCP and peer IDs are routing identities, **not authentication**. Use only on trusted networks.

```python
import time
from jackfield import Mesh

with Mesh("sensor-a", "/var/lib/myapp/sensor-a", topics=["reading"]) as a:
    # Static peers are optional. For Avahi, instead set
    # listen="0.0.0.0:7000", discovery_service="_myapp._tcp",
    # discovery_interface="eth0"; D-Bus, avahi-daemon and avahi-browse are required.
    with Mesh("sensor-b", "/var/lib/myapp/sensor-b", topics=["reading"],
              static_peers={"sensor-a": a.address}) as b:
        deadline = time.monotonic() + 10
        while "sensor-b" not in a.peers():
            if time.monotonic() >= deadline:
                raise TimeoutError("peer did not enroll")
            time.sleep(0.05)
        publication = a.publish("reading", "version-1", b"temperature=21")
        assert publication.outcome("sensor-b") == "admitted"
        # admitted means transport queue admission, not application processing.
        deadline = time.monotonic() + 10
        while True:
            deliveries = [e for e in b.drain_events() if e.kind == "delivery"]
            if deliveries:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("delivery did not arrive")
            time.sleep(0.05)
        event = deliveries[0]
        print(event.peer_id, event.message.id, event.message.payload)
        event.respond(b"processed")  # optional application reply, at most once
```

## Contract

- `Mesh(node_id, state_dir, listen="127.0.0.1:0", topics=None, *, static_peers=None, discovery_service=None, discovery_interface=None, known_ids=None, event_capacity=256, enrollment_kind="jackfield.enroll")` starts immediately. `state_dir` is an exclusive durable clock directory for the stable ID; reuse it across restarts. A static peer is `{id: "host:port"}`. Bind a non-loopback address for LAN discovery; specify the same service type and enrollment kind on all participants.
- `peers()` snapshots currently enrolled peer IDs and endpoint URLs; `known_peers()` also includes known/discovered but not necessarily online IDs. `address` is the bound socket address, including the actual port if 0 was requested.
- `publish(kind, etag, payload, *, peer_id=None, labels=None)` makes **one** nonblocking offer. Without `peer_id`, it targets current enrolled peers subscribed to the kind. With it, it targets that exact peer regardless of subscriptions. It returns a `Publication` with immutable `id` and `recipients`. There is no automatic retry or replay.
- `publication.outcome(peer_id, timeout_secs=5)` returns `admitted`, `rejected`, `offline`, `full`, or `unknown`; `None` means the local wait timed out. Unknown can already have been delivered. An admitted message has entered the remote transport inbox, not necessarily the application. A peer absent from the recipient snapshot raises `ValueError`.
- `drain_events(limit=None)` returns events in arrival order. Kinds include `registered`, `disconnected`, `enrollment_failed`, `discovered`, `withdrawn`, `discovery_unavailable`, `known_peer_not_found`, `listener_error`, `delivery` and `reply`. Fields not applicable to an event are `None`. A delivery's `message` has `id`, `kind`, `etag`, `labels`, `(incarnation, unix_micros)` timestamp and `payload` bytes. `event.respond(bytes)` queues one optional reply; a failed send consumes the responder. A reply event provides `peer_id`, `message_id` and `payload`. `publication.append_reply(event)` correlates a reply once per original recipient; `replies` and `missing_replies` report application replies, independently of outcomes.
- Events are held in a bounded queue of `event_capacity` (1–4096, default 256). Poll promptly and check the cumulative `dropped_events`; queue overflow can discard deliveries **after** transport admission and is not silently retried. Unconsumed delivery events are not acknowledged at application level. Payloads are limited to 128 KiB.
- `close()` is idempotent and stops the mesh; use a context manager or call it explicitly. Blocking outcome and close operations release the GIL. Do not rely on object destruction for timely shutdown. The `Mesh` does not implement the optional Jackrabbit work-stream service.

## Migration from the legacy Python binding

Version 0.3 replaces `MessageBus`, `Message`, `Dim`, `ProducerDim`, `LabelDim` and `SizeDim` from the old affinity-routing binding. These APIs are not equivalent to fanout and have not been silently emulated. Construct a `Mesh`, advertise message kinds via `topics`, and handle `delivery` events instead. The separate legacy Rust components remain available to Rust callers.

Development: `make test-py`. To build a wheel without publishing: `cd src/integrations/python && maturin build --release --out ../../../target/wheels`.
