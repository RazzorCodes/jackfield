# Container mDNS integration test

This opt-in test exercises the installed **Python Jackrabbit binding** with five real peers. Each container has its own system D-Bus and Avahi daemon and listens on the bridge interface; no static peer addresses, host D-Bus, host networking, PunkFS or FUSE are involved. The test waits for both discovery events and enrollment, checks fanout and application replies, kills one node, occupies its old IP, restarts it with the same durable clock, and verifies discovery, connection and delivery on the new IP.

Prerequisites: Docker daemon access, bridge multicast, network access to install the image's Debian packages, maturin, and a host wheel compatible with the image's libc/CPU. The image is test-only and starts D-Bus/Avahi as root, then drops the peer process to the invoking host UID/GID. It does not need `--privileged`, host networking, `/dev/fuse`, or additional capabilities. The Docker SELinux `label=disable` exception allows the test's bind-mounted temporary clock directories on SELinux hosts. Run only on a trusted development host.

From the repository root:

```sh
(cd src/integrations/python && ../../../.venv/bin/maturin build --out ../../../target/wheels)
ctx=$(mktemp -d)
cp target/wheels/jackfield-0.3.0-*.whl "$ctx/"
docker build -f tests/mdns/Dockerfile -t jackfield-mdns-test:local "$ctx"
rm -rf "$ctx"
JACKFIELD_MDNS_TEST=1 .venv/bin/python -m pytest -v -s tests/test_mdns_container.py
```

`JACKFIELD_MDNS_IMAGE` overrides the local image name. The opt-in test fails if the image, multicast, discovery, re-enrollment or application replies are unavailable; it does not silently pass on infrastructure failures. Without the opt-in environment variable, pytest reports an explicit skip. It cleans up only its random `io.jackfield.mdns`-labelled containers and network and retains per-container stderr in pytest's temporary directory. A killed pytest/controller may leave these resources; inspect the labels before removing anything.

## Stress runner

After building the image above:

```sh
python3 tests/mdns/soak.py --short --seed 73032   # 90-second workload
python3 tests/mdns/soak.py --seed 73032           # six one-hour workload cycles
```

The stress runner also uses no static peer addresses. It alternates addressed and type-fanout offers with unique, checksummed payloads; verifies received IDs, data and correlated application replies; and never retries an uncertain offer. The short run crashes and restarts each node once for 2–5 seconds. The full run staggers the first crash between 5 and 45 minutes, with 1–5-minute offline timers and later crashes 45–75 minutes after restart. Restart and enrollment overhead is additional to the offline timer. At most two nodes are offline or rejoining, and each outage must show an application reply between healthy peers. Restart completion requires rediscovery on the restarted node and enrollment with currently online peers. The separate integration test above explicitly changes the IP; the stress runner does not force an address change at each restart.

Artifacts default to `.docs/mdns-soak/<timestamp>-<seed>/`, including frozen controller/agent scripts, per-start stderr, durable clocks, `events.jsonl` and atomic `report.json`. The image is pinned to its local ID for the run. Reports contain delivery/outcome/reply counts, bounded reply latency buckets, process RSS/FD/socket high-water marks, and pairwise established IPv4 TCP snapshots. TCP counts cover all connections in each container namespace, not a specific stream type. Counts are sampled and paired endpoint snapshots can differ transiently. Resources cover the Python/Rust peer process, not its D-Bus/Avahi children.

The event and publication ledger are bounded; a reported queue or ledger overflow is not a pass. The runner checks its default 2 GiB logical artifact budget and a 1 GiB free-space floor periodically; external writes can still exhaust disk between samples. Artifacts are retained after both success and failure. Exit 0 means no failures or unresolved outcomes; 1 means failure; 2 means an inconclusive unresolved outcome; 130 means interruption. Check the `finished` event for final status. SIGINT/SIGTERM request cleanup. A hard-killed controller can leave labelled resources, so inspect before removal. Seeds reproduce random choices, not scheduling or network timing.

Containers share a host kernel. This is a bridge multicast test, not a physical LAN, Wi-Fi, firewall, routed multicast or packet-loss simulation.
