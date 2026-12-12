"""Test-container peer. All mesh operations use the public Python binding."""
import base64
import collections
import json
import os
import pwd
import grp
import socket
import subprocess
import sys
import time


def command(*args):
    subprocess.run(args, check=True, stdout=sys.stderr, stderr=sys.stderr)


def main():
    # The system bus rejects UIDs absent from the container's account database.
    # Create only container-local entries, before starting either daemon.
    uid, gid = int(os.environ["HOST_UID"]), int(os.environ["HOST_GID"])
    try:
        grp.getgrgid(gid)
    except KeyError:
        with open("/etc/group", "a") as groups:
            groups.write(f"jackfield-test:x:{gid}:\n")
    try:
        pwd.getpwuid(uid)
    except KeyError:
        with open("/etc/passwd", "a") as passwd:
            passwd.write(f"jackfield-test:x:{uid}:{gid}:Jackfield test:/tmp:/usr/sbin/nologin\n")
    # D-Bus and Avahi are private to this container/network namespace.
    os.makedirs("/run/dbus", exist_ok=True)
    command("dbus-daemon", "--system", "--fork", "--nopidfile")
    command("avahi-daemon", "--daemonize", "--no-chroot", "--no-rlimits")
    # The test mesh and its durable state run as the invoking host user.
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    import jackfield
    node = os.environ["NODE_ID"]
    known = ["node-" + str(i) for i in range(5) if "node-" + str(i) != node]
    mesh = jackfield.Mesh(node, "/state/clock", listen="0.0.0.0:36001", topics=["soak"],
                          discovery_service="_jackfield._tcp", discovery_interface="eth0",
                          known_ids=known, event_capacity=1024)
    print(json.dumps({"ready": True, "address": mesh.address}), flush=True)
    pending = {}
    try:
        for line in sys.stdin:
            req = json.loads(line)
            try:
                if req["op"] == "peers":
                    result = mesh.peers()
                elif req["op"] == "stats":
                    with open("/proc/self/status") as source:
                        rss = next(int(line.split()[1]) * 1024 for line in source if line.startswith("VmRSS:"))
                    fds = os.listdir("/proc/self/fd")
                    sockets = 0
                    for fd in fds:
                        try:
                            sockets += os.readlink("/proc/self/fd/" + fd).startswith("socket:[")
                        except FileNotFoundError:
                            pass
                    remotes = collections.Counter()
                    with open("/proc/self/net/tcp") as table:
                        next(table)
                        for line in table:
                            fields = line.split()
                            if fields[3] == "01":  # ESTABLISHED, in this network namespace
                                raw = int(fields[2].split(":")[0], 16).to_bytes(4, "little")
                                remotes[socket.inet_ntoa(raw)] += 1
                    result = {"rss_bytes": rss, "fds": len(fds), "sockets": sockets,
                              "tcp_established_remote_ipv4": dict(remotes)}
                elif req["op"] == "send":
                    data = base64.b64decode(req["payload"], validate=True)
                    if len(pending) >= 512:
                        raise RuntimeError("too many outstanding publications")
                    pub = mesh.publish("soak", "v1", data, peer_id=req.get("peer"))
                    outcomes = {p: pub.outcome(p) for p in pub.recipients}
                    if pub.recipients:
                        pending[pub.id] = (pub, time.monotonic())
                    result = {"id": pub.id, "outcomes": outcomes}
                elif req["op"] == "events":
                    result = []
                    now = time.monotonic()
                    for message_id, (pub, started) in list(pending.items()):
                        if now - started >= 120:
                            result.append({"kind": "reply_timeout", "id": message_id,
                                           "missing": pub.missing_replies})
                            del pending[message_id]
                    for event in mesh.drain_events():
                        entry = {"kind": event.kind, "peer": event.peer_id, "url": event.url,
                                 "detail": event.detail, "id": event.message_id}
                        if event.kind == "delivery":
                            entry["payload"] = base64.b64encode(event.message.payload).decode()
                            entry["incarnation"] = event.message.timestamp[0]
                            try:
                                event.respond(event.message.id.encode())
                            except OSError as exc:
                                entry["reply_error"] = str(exc)
                            except RuntimeError as exc:
                                entry["reply_error"] = str(exc)
                        elif event.kind == "reply":
                            entry["payload"] = base64.b64encode(event.payload).decode()
                            record = pending.get(event.message_id)
                            pub = record[0] if record else None
                            entry["matched"] = pub is not None and pub.append_reply(event)
                            if pub is not None and not pub.missing_replies:
                                del pending[event.message_id]
                        result.append(entry)
                    result = {"events": result, "dropped": mesh.dropped_events}
                elif req["op"] == "quit":
                    print(json.dumps({"ok": True}), flush=True)
                    break
                else:
                    raise ValueError("unknown operation")
                print(json.dumps({"ok": result}), flush=True)
            except Exception as exc:
                print(json.dumps({"error": str(exc)}), flush=True)
    finally:
        mesh.close()


if __name__ == "__main__":
    main()
