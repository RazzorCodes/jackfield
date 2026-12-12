"""Container lifecycle and JSON RPC for the opt-in Jackrabbit mDNS tests."""
import json
import os
import select
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).with_name("peer.py")


def docker(*args, timeout=30, check=True):
    return subprocess.run(["docker", *args], check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


class Peer:
    def __init__(self, root, network, node, image, script=SCRIPT):
        self.node = node
        self.network = network
        self.image = image
        self.name = f"{network}-{node}"
        state = root / node
        state.mkdir(exist_ok=True)
        self.log = open(root / f"{node}-{time.time_ns()}.log", "w")
        self.proc = subprocess.Popen([
            "docker", "run", "--rm", "-i", "--pull=never", "--name", self.name,
            "--label", f"io.jackfield.mdns={network}", "--hostname", node,
            "--network", network, "--security-opt", "label=disable",
            "-e", f"HOST_UID={os.getuid()}", "-e", f"HOST_GID={os.getgid()}",
            "-e", f"NODE_ID={node}", "--mount", f"type=bind,src={state},dst=/state",
            "--mount", f"type=bind,src={Path(script).resolve()},dst=/peer.py,readonly",
            image, "python", "-u", "/peer.py"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=self.log, text=True, bufsize=1)
        self.discovered = {}
        try:
            if not self.read(30).get("ready"):
                raise RuntimeError(f"{node}: agent did not become ready")
        except BaseException:
            self.stop(crash=True)
            raise

    def read(self, timeout=30):
        if not select.select([self.proc.stdout], [], [], timeout)[0]:
            raise RuntimeError(f"{self.node} agent timed out, status={self.proc.poll()}, log={self.log.name}")
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(f"{self.node} exited, status={self.proc.poll()}, log={self.log.name}")
        data = json.loads(line)
        if "error" in data:
            raise RuntimeError(f"{self.node}: {data}")
        return data

    def command(self, op, **kw):
        self.proc.stdin.write(json.dumps({"op": op, **kw}) + "\n")
        self.proc.stdin.flush()
        return self.read()["ok"]

    def events(self):
        result = self.command("events")
        if result["dropped"]:
            raise RuntimeError(f"{self.node} dropped events: {result['dropped']}")
        for event in result["events"]:
            if event["kind"] == "discovered":
                self.discovered[event["peer"]] = event["url"]
            elif event["kind"] in ("discovery_unavailable", "listener_error"):
                raise RuntimeError(f"{self.node}: {event}")
        return result["events"]

    def inspect(self):
        result = docker("inspect", self.name)
        return json.loads(result.stdout)[0]

    def ip(self):
        return self.inspect()["NetworkSettings"]["Networks"][self.network]["IPAddress"]

    def stop(self, crash=False):
        error = None
        try:
            if self.proc.poll() is None:
                if crash:
                    result = docker("kill", self.name, check=False)
                    if result.returncode:
                        error = f"{self.node} kill failed: {result.stderr}"
                else:
                    try:
                        self.command("quit")
                    except (RuntimeError, BrokenPipeError) as exc:
                        error = f"{self.node} graceful stop failed: {exc}"
                        docker("kill", self.name, check=False)
                try:
                    self.proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    docker("kill", self.name, check=False)
                    self.proc.wait(timeout=10)
                    error = f"{self.node} stop timed out"
                if not crash and self.proc.returncode != 0 and error is None:
                    error = f"{self.node} exited {self.proc.returncode}"
            deadline = time.monotonic() + 10
            while docker("inspect", self.name, check=False).returncode == 0:
                if time.monotonic() >= deadline:
                    error = error or f"{self.node} container was not removed"
                    break
                time.sleep(.1)
        finally:
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.log.close()
        if error:
            raise RuntimeError(error)
