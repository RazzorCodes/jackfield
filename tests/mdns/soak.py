#!/usr/bin/env python3
"""Opt-in five-container Jackrabbit mDNS soak, using the Python mesh binding."""
import argparse
import base64
import collections
import hashlib
import json
import os
import random
import shutil
import signal
import sys
import time
import uuid
from pathlib import Path

from containers import Peer, SCRIPT, docker

ROOT = Path(__file__).resolve().parents[2]
IDS = tuple(f"node-{i}" for i in range(5))
BUCKETS_MS = (1, 5, 20, 100, 500, 1000, 5000, 30000, 60000)


class Reporter:
    def __init__(self, path, seed, budget):
        self.path, self.seed, self.budget = path, seed, budget
        self.started = time.monotonic()
        self.output = (path / "events.jsonl").open("a", buffering=1)
        self.counts = collections.Counter()
        self.latency = collections.Counter()
        self.highwater = {}
        self.failures = []
        self.uncertain = []

    def event(self, kind, **fields):
        item = {"event": kind, "elapsed_s": round(time.monotonic() - self.started, 3), **fields}
        self.output.write(json.dumps(item, sort_keys=True) + "\n")
        if kind in {"start", "mesh_ready", "outage_begin", "outage_end", "cycle_complete", "failure", "uncertain", "finished"}:
            print(json.dumps(item, sort_keys=True), flush=True)

    def failure(self, operation, detail):
        item = {"operation": operation, "detail": str(detail)}
        self.counts["failure"] += 1
        if len(self.failures) < 1000:
            self.failures.append(item)
        self.event("failure", **item)

    def unknown(self, operation, detail):
        item = {"operation": operation, "detail": str(detail)}
        self.counts["uncertain"] += 1
        if len(self.uncertain) < 1000:
            self.uncertain.append(item)
        self.event("uncertain", **item)

    def observe(self, elapsed):
        ms = elapsed * 1000
        self.latency[str(next((b for b in BUCKETS_MS if ms <= b), ">60000"))] += 1

    def report(self, final=False, interrupted=False):
        result = {"seed": self.seed, "elapsed_s": round(time.monotonic() - self.started, 3),
                  "final": final, "interrupted": interrupted, "counts": dict(self.counts),
                  "application_reply_latency_ms_upper_bound": dict(self.latency),
                  "resource_highwater": self.highwater, "failures": self.failures,
                  "uncertain": self.uncertain}
        tmp = self.path / "report.json.tmp"
        tmp.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.path / "report.json")


def tree_size(root):
    size = 0
    for directory, _, files in os.walk(root):
        for name in files:
            try:
                size += (Path(directory) / name).stat().st_size
            except FileNotFoundError:
                pass
    return size


class Soak:
    def __init__(self, args, reporter, image, script, network):
        self.args, self.r, self.image, self.script, self.network = args, reporter, image, script, network
        self.rng = random.Random(args.seed)
        self.nodes = {}
        self.offline = {}
        self.rejoining = {}
        self.epoch = 0
        self.pending = {}
        self.recent = {}
        self.sequence = collections.Counter()
        self.started_outages = collections.Counter()
        self.completed_outages = collections.Counter()
        self.offline_progress = {}
        self.seen_discovery = {node: set() for node in IDS}
        self.stop = False

    def start(self, node):
        self.nodes[node] = Peer(self.args.artifacts, self.network, node, self.image, self.script)
        self.seen_discovery[node].clear()
        self.epoch += 1

    def events(self):
        for node, peer in list(self.nodes.items()):
            for event in peer.events():
                kind = event["kind"]
                self.r.counts["event." + kind] += 1
                if kind in ("registered", "disconnected", "withdrawn", "discovered", "enrollment_failed"):
                    self.r.event("lifecycle", node=node, peer_event=event)
                if kind in ("registered", "disconnected", "withdrawn"):
                    self.epoch += 1
                if kind == "discovered":
                    self.seen_discovery[node].add(event["peer"])
                if kind == "reply_timeout":
                    self.r.event("peer_reply_timeout", node=node, peer_event=event)
                    continue
                if kind == "delivery":
                    record = self.pending.get(event["id"]) or self.recent.get(event["id"])
                    if record is None:
                        self.r.unknown("late_or_unknown_delivery", f"node={node}, id={event['id']}")
                        continue
                    payload = base64.b64decode(event["payload"], validate=True)
                    if (event["peer"] != record["sender"] or node not in record["outcomes"]
                            or record["outcomes"][node] in ("offline", "full", "rejected")
                            or hashlib.sha256(payload).hexdigest() != record["sha256"]):
                        raise RuntimeError(f"bad delivery {event['id']} at {node}: {event}")
                    if node in record["delivered"]:
                        raise RuntimeError(f"duplicate delivery {event['id']} at {node}")
                    record["delivered"].add(node)
                    self.r.counts["delivery.valid"] += 1
                    if event.get("reply_error"):
                        self.r.event("reply_enqueue_failed", node=node, message_id=event["id"], error=event["reply_error"])
                elif kind == "reply":
                    record = self.pending.get(event["id"]) or self.recent.get(event["id"])
                    if record is None:
                        self.r.unknown("late_or_unknown_reply", f"node={node}, id={event['id']}")
                        continue
                    if (node != record["sender"] or event["peer"] not in record["outcomes"]
                            or not event["matched"] or base64.b64decode(event["payload"], validate=True) != event["id"].encode()):
                        raise RuntimeError(f"bad reply {event['id']} at {node}: {event}")
                    if event["peer"] in record["replies"]:
                        raise RuntimeError(f"duplicate reply {event['id']} from {event['peer']}")
                    record["replies"].add(event["peer"])
                    if node in self.nodes and event["peer"] in self.nodes:
                        for offline in self.offline:
                            self.offline_progress[offline] += 1
                    self.r.counts["reply.valid"] += 1
                    self.r.observe(time.monotonic() - record["started"])

    def send(self, node):
        self.sequence[node] += 1
        payload = json.dumps({"sender": node, "sequence": self.sequence[node], "seed": self.args.seed},
                             sort_keys=True, separators=(",", ":")).encode()
        peer = self.nodes[node]
        live = peer.command("peers")
        # Alternate exact addressing with type fanout. Addressed offers are not retried.
        target = self.rng.choice(list(IDS)) if self.sequence[node] % 2 == 0 else None
        if target == node:
            target = IDS[(IDS.index(node) + 1) % len(IDS)]
        started = time.monotonic()
        result = peer.command("send", peer=target, payload=base64.b64encode(payload).decode())
        outcomes = result["outcomes"]
        if target is not None and set(outcomes) != {target}:
            raise RuntimeError(f"addressed recipient mismatch from {node}: {result}")
        if result["id"] in self.pending or result["id"] in self.recent:
            raise RuntimeError(f"duplicate message ID {result['id']}")
        if len(self.pending) + len(self.recent) >= 4096:
            raise RuntimeError("bounded publication ledger is full")
        record = {"sender": node, "sha256": hashlib.sha256(payload).hexdigest(), "outcomes": outcomes,
                  "started": started, "epoch": self.epoch, "live": set(live),
                  "replies": set(), "delivered": set()}
        self.pending[result["id"]] = record
        self.r.counts["publish.addressed" if target else "publish.fanout"] += 1
        for outcome in outcomes.values():
            self.r.counts["outcome." + str(outcome)] += 1
        self.r.event("publish", node=node, message_id=result["id"], outcomes=outcomes)

    def settle(self, force=False):
        now = time.monotonic()
        for message_id, record in list(self.recent.items()):
            if now - record["started"] >= 120:
                del self.recent[message_id]
        for message_id, record in list(self.pending.items()):
            expected = {p for p, outcome in record["outcomes"].items() if outcome in ("admitted", "unknown", None)}
            missing = expected - record["replies"]
            if not force and missing and now - record["started"] < 60:
                continue
            for peer in missing:
                detail = f"message={message_id}, sender={record['sender']}, peer={peer}, outcome={record['outcomes'][peer]}"
                # Only a continuously stable mesh can turn a missing application
                # reply for an admitted delivery into a definite test failure.
                if (record["outcomes"][peer] == "admitted" and record["epoch"] == self.epoch
                        and peer in record["live"] and not force):
                    self.r.failure("missing_reply", detail)
                else:
                    self.r.unknown("unresolved_delivery", detail)
            del self.pending[message_id]
            self.recent[message_id] = record

    def sample(self):
        addresses, samples = {}, {}
        for node, peer in self.nodes.items():
            info = peer.inspect()
            if not info["State"]["Running"] or not info["State"]["Pid"]:
                raise RuntimeError(f"{node} exited unexpectedly")
            addresses[node] = info["NetworkSettings"]["Networks"][self.network]["IPAddress"]
            stats = peer.command("stats")
            samples[node] = stats
            high = self.r.highwater.setdefault(node, {"rss_bytes": 0, "fds": 0, "sockets": 0})
            for key in high:
                high[key] = max(high[key], stats[key])
        pairs = {}
        online = sorted(addresses)
        for i, node in enumerate(online):
            for other in online[i + 1:]:
                pairs[f"{node}--{other}"] = {
                    "from_first": samples[node]["tcp_established_remote_ipv4"].get(addresses[other], 0),
                    "from_second": samples[other]["tcp_established_remote_ipv4"].get(addresses[node], 0),
                }
        size = tree_size(self.args.artifacts)
        free = shutil.disk_usage(self.args.artifacts).free
        self.r.event("resources", logical_bytes=size, free_bytes=free, online=list(self.nodes),
                     highwater=self.r.highwater, pair_established_tcp=pairs)
        if size > self.args.disk_budget or free < 1024**3:
            raise RuntimeError(f"disk budget/floor exceeded: size={size}, free={free}")
        self.r.report()

    def wait_mesh(self, timeout_s):
        end = time.monotonic() + timeout_s
        while time.monotonic() < end and not self.stop:
            self.events()
            if all((set(IDS) - {node}) <= self.seen_discovery[node] and
                   (set(IDS) - {node}) <= set(peer.command("peers")) for node, peer in self.nodes.items()):
                return
            time.sleep(.2)
        raise RuntimeError("timed out waiting for all discovery and enrollment events")

    def check_rejoins(self):
        if not self.rejoining:
            return
        views = {node: set(peer.command("peers")) for node, peer in self.nodes.items()}
        for node, deadline in list(self.rejoining.items()):
            others = set(self.nodes) - {node}
            ready = others <= views[node] and others <= self.seen_discovery[node]
            ready &= all(node in views[other] and node in self.seen_discovery[other] for other in others)
            if ready:
                del self.rejoining[node]
                self.completed_outages[node] += 1
                self.r.counts["outage.completed"] += 1
                self.r.event("outage_end", node=node, peers=sorted(others))
            elif time.monotonic() >= deadline:
                raise RuntimeError(f"{node} failed to rediscover and re-enroll within 90 seconds")

    def run(self):
        for node in IDS:
            self.start(node)
        self.wait_mesh(120)
        self.r.event("mesh_ready", nodes=list(self.nodes))
        start = time.monotonic()
        deadline = start + self.args.duration
        next_cycle = start + self.args.cycle
        next_send = {node: start + self.rng.uniform(.1, 1) for node in IDS}
        next_outage = {node: start + (5 + i * 12 if self.args.short else self.rng.uniform(300, 2700))
                       for i, node in enumerate(IDS)}
        next_sample = start
        while time.monotonic() < deadline and not self.stop and not self.r.failures:
            now = time.monotonic()
            self.events()
            self.settle()
            self.check_rejoins()
            for node, until in list(self.offline.items()):
                if now >= until:
                    if self.offline_progress.pop(node, 0) == 0:
                        self.r.failure("healthy_progress", f"no healthy-pair reply during {node}'s outage")
                    else:
                        self.r.counts["outage.healthy_progress"] += 1
                    self.start(node)
                    del self.offline[node]
                    self.rejoining[node] = time.monotonic() + 90
                    self.r.counts["outage.restarted"] += 1
                    self.r.event("outage_restart", node=node)
                    # Short mode covers each node once before the deadline;
                    # normal mode continues with independently jittered churn.
                    next_outage[node] = deadline if self.args.short else now + self.rng.uniform(2700, 4500)
                    next_send[node] = now + 1
            for node in IDS:
                now = time.monotonic()
                if node in self.nodes and now >= next_outage[node] and len(self.offline) + len(self.rejoining) < 2:
                    down = self.rng.uniform(2, 5) if self.args.short else self.rng.uniform(60, 300)
                    if now + down + 30 >= deadline:
                        next_outage[node] = deadline
                        continue
                    self.r.event("outage_begin", node=node, planned_seconds=round(down, 3))
                    peer = self.nodes.pop(node)
                    self.epoch += 1
                    peer.stop(crash=True)
                    self.offline[node] = time.monotonic() + down
                    self.offline_progress[node] = 0
                    self.started_outages[node] += 1
                    self.r.counts["outage.started"] += 1
                if node in self.nodes and now >= next_send[node]:
                    self.send(node)
                    next_send[node] = time.monotonic() + self.args.interval
            now = time.monotonic()
            if now >= next_sample:
                self.sample()
                next_sample = now + (5 if self.args.short else 30)
            if now >= next_cycle:
                self.r.event("cycle_complete", cycle=int((next_cycle - start) // self.args.cycle))
                self.r.report()
                next_cycle += self.args.cycle
            time.sleep(.1)
        if not self.stop and not self.r.failures and next_cycle <= deadline:
            self.r.event("cycle_complete", cycle=int(self.args.duration // self.args.cycle))
        if self.stop:
            self.settle(force=True)
            return
        # Return any intentionally offline peer, then allow outstanding replies to settle.
        for node in list(self.offline):
            if self.offline_progress.pop(node, 0) == 0:
                self.r.failure("healthy_progress", f"no healthy-pair reply during {node}'s outage")
            else:
                self.r.counts["outage.healthy_progress"] += 1
            self.start(node)
            del self.offline[node]
            self.rejoining[node] = time.monotonic() + 90
            self.r.counts["outage.restarted"] += 1
        end = time.monotonic() + 95
        while (self.pending or self.rejoining) and time.monotonic() < end and not self.stop:
            self.events()
            self.check_rejoins()
            self.settle()
            time.sleep(.2)
        if self.rejoining and not self.stop:
            raise RuntimeError(f"unrecovered nodes at shutdown: {sorted(self.rejoining)}")
        self.settle(force=True)
        if self.args.short and not self.stop:
            for node in IDS:
                if not self.completed_outages[node]:
                    self.r.failure("outage_coverage", f"{node} did not restart")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--short", action="store_true", help="90 seconds with accelerated outages")
    parser.add_argument("--seed", type=int, default=73031)
    parser.add_argument("--image", default="jackfield-mdns-test:local")
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--duration", type=float)
    parser.add_argument("--cycle", type=float)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--disk-budget", type=int, default=2 * 1024**3)
    args = parser.parse_args()
    args.duration = args.duration if args.duration is not None else (90 if args.short else 21600)
    args.cycle = args.cycle if args.cycle is not None else (15 if args.short else 3600)
    if not all(x > 0 for x in (args.duration, args.cycle, args.interval, args.disk_budget)):
        parser.error("duration, cycle, interval and disk budget must be positive")
    if args.artifacts is None:
        args.artifacts = ROOT / ".docs" / "mdns-soak" / f"{time.strftime('%Y%m%d-%H%M%S')}-{args.seed}"
    args.artifacts = args.artifacts.resolve()
    result = docker("image", "inspect", "--format", "{{.Id}}", args.image, check=False)
    if result.returncode:
        parser.error(f"image {args.image!r} is unavailable locally")
    image = result.stdout.strip()
    args.artifacts.mkdir(parents=True, exist_ok=False)
    if shutil.disk_usage(args.artifacts).free < 1024**3:
        parser.error("at least 1 GiB free disk space is required")
    script = args.artifacts / "peer.py"
    shutil.copy2(SCRIPT, script)
    shutil.copy2(Path(__file__), args.artifacts / "controller.py")
    shutil.copy2(Path(__file__).with_name("containers.py"), args.artifacts / "containers.py")
    reporter = Reporter(args.artifacts, args.seed, args.disk_budget)
    network = "jf-mdns-soak-" + uuid.uuid4().hex[:12]
    soak = Soak(args, reporter, image, script, network)
    interrupted = False
    def stop(signum, _frame):
        nonlocal interrupted
        interrupted = True
        soak.stop = True
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    network_created = False
    try:
        docker("network", "create", "--label", f"io.jackfield.mdns={network}", network)
        network_created = True
        reporter.event("start", network=network, image=image, artifacts=str(args.artifacts),
                       duration=args.duration, cycle=args.cycle, seed=args.seed, short=args.short)
        soak.run()
    except Exception as exc:
        reporter.failure("harness", exc)
        soak.settle(force=True)
    finally:
        for node, peer in list(soak.nodes.items()):
            try:
                peer.stop()
            except Exception as exc:
                reporter.failure("cleanup", f"{node}: {exc}")
        if network_created:
            result = docker("network", "rm", network, check=False)
            if result.returncode:
                reporter.failure("cleanup", f"network {network}: {result.stderr}")
        reporter.report(final=True, interrupted=interrupted)
        reporter.event("finished", failures=reporter.counts["failure"], uncertain=reporter.counts["uncertain"],
                       interrupted=interrupted, report=str(args.artifacts / "report.json"))
        reporter.output.close()
    return 130 if interrupted else 1 if reporter.counts["failure"] else 2 if reporter.counts["uncertain"] else 0


if __name__ == "__main__":
    sys.exit(main())
