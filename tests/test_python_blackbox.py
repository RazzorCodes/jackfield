"""Three independent Python processes using the real Jackrabbit mesh over TCP."""
import base64
import json
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

FIXTURE = Path(__file__).with_name("python_mesh_peer.py")


class Peer:
    def __init__(self, tmp_path, node, state, listen="127.0.0.1:0", peers=None):
        self.node = node
        self.log = open(tmp_path / (node + ".log"), "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(FIXTURE), node, str(state), listen, json.dumps(peers or {})],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True, bufsize=1,
        )
        try:
            self.address = self.read()["address"]
        except BaseException:
            self.stop(crash=True)
            raise

    def read(self):
        if not select.select([self.proc.stdout], [], [], 12)[0]:
            raise AssertionError(f"{self.node}: no response, status={self.proc.poll()}")
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(f"{self.node}: process exited {self.proc.poll()}")
        result = json.loads(line)
        assert "error" not in result, f"{self.node}: {result}"
        return result

    def command(self, op, **kwargs):
        self.proc.stdin.write(json.dumps({"op": op, **kwargs}) + "\n")
        self.proc.stdin.flush()
        return self.read()["ok"]

    def stop(self, crash=False):
        if self.proc.poll() is None:
            if crash:
                self.proc.kill()
            else:
                try:
                    self.command("quit")
                except (AssertionError, BrokenPipeError):
                    self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.log.close()


def wait_for(predicate, description):
    end = time.monotonic() + 12
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(.05)
    pytest.fail(f"timed out: {description}")


def delivered(peer, message_id):
    events = peer.command("events")
    return next((e for e in events if e["kind"] == "delivery" and e["id"] == message_id), None)


def test_three_processes_crash_rejoin_and_continue(tmp_path):
    processes = []
    try:
        a = Peer(tmp_path, "a", tmp_path / "state-a")
        processes.append(a)
        b = Peer(tmp_path, "b", tmp_path / "state-b", peers={"a": a.address})
        processes.append(b)
        c = Peer(tmp_path, "c", tmp_path / "state-c", peers={"a": a.address, "b": b.address})
        processes.append(c)
        wait_for(lambda: set(a.command("peers")) == {"b", "c"} and
                 set(b.command("peers")) == {"a", "c"} and
                 set(c.command("peers")) == {"a", "b"}, "three peers enroll")
        p = a.command("send", payload=base64.b64encode(b"fanout").decode())
        assert p["outcomes"] == {"b": "admitted", "c": "admitted"}
        for peer in (b, c):
            e = wait_for(lambda: delivered(peer, p["id"]), f"{peer.node} receives fanout")
            assert base64.b64decode(e["payload"]) == b"fanout"
        b.stop(crash=True)
        wait_for(lambda: "b" not in a.command("peers"), "a detects b disconnect")
        p = a.command("send", peer="c", payload=base64.b64encode(b"healthy").decode())
        assert p["outcomes"] == {"c": "admitted"}
        assert base64.b64decode(wait_for(lambda: delivered(c, p["id"]), "c remains healthy")["payload"]) == b"healthy"
        p = a.command("send", peer="b", payload=base64.b64encode(b"offline").decode())
        assert p["outcomes"] == {"b": "offline"}
        b2 = Peer(tmp_path, "b", tmp_path / "state-b", listen=b.address, peers={"a": a.address, "c": c.address})
        processes.append(b2)
        wait_for(lambda: "b" in a.command("peers") and "a" in b2.command("peers"), "b re-enrolls")
        p = b2.command("send", peer="a", payload=base64.b64encode(b"rejoined").decode())
        assert p["outcomes"] == {"a": "admitted"}
        e = wait_for(lambda: delivered(a, p["id"]), "a receives rejoined sender")
        assert e["incarnation"] == 2 and base64.b64decode(e["payload"]) == b"rejoined"
    finally:
        for peer in reversed(processes):
            if not peer.log.closed:
                peer.stop()
