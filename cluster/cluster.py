"""Start and stop the local CockroachDB cluster in Docker.

    python cluster/cluster.py up three-zone      # build and start the cluster
    python cluster/cluster.py gen three-region   # only write the files in cluster/out/
    python cluster/cluster.py down               # stop and delete everything
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "cluster" / "out"
COMPOSE_FILE = OUT / "compose.json"     # Docker Compose reads JSON as well as YAML
TOPOLOGY_FILE = OUT / "topology.txt"    # read by every netagent

IMAGE = "cockroachdb/cockroach:v25.2.4"
SUBNET = "172.28.0.0/24"
SQL_PORT = 26257    # apps -> database
RPC_PORT = 26357    # database node -> database node
HTTP_PORT = 8080    # DB Console (web UI)

# (region, zone) for nodes roach1..roach9 and clients client1..client3.
PRESETS = {
    "single-zone": {
        "nodes": [("us-east-1", "us-east-1a")] * 9,
        "clients": [("us-east-1", "us-east-1a")] * 3,
    },
    "three-zone": {
        "nodes": [
            ("us-east-1", "us-east-1a"), ("us-east-1", "us-east-1a"), ("us-east-1", "us-east-1a"),
            ("us-east-1", "us-east-1b"), ("us-east-1", "us-east-1b"), ("us-east-1", "us-east-1b"),
            ("us-east-1", "us-east-1c"), ("us-east-1", "us-east-1c"), ("us-east-1", "us-east-1c"),
        ],
        "clients": [("us-east-1", "us-east-1a"), ("us-east-1", "us-east-1b"), ("us-east-1", "us-east-1c")],
    },
    "three-region": {
        "nodes": [
            ("us-east-1", "us-east-1a"), ("us-east-1", "us-east-1b"), ("us-east-1", "us-east-1c"),
            ("us-west-2", "us-west-2a"), ("us-west-2", "us-west-2b"), ("us-west-2", "us-west-2c"),
            ("eu-west-1", "eu-west-1a"), ("eu-west-1", "eu-west-1b"), ("eu-west-1", "eu-west-1c"),
        ],
        "clients": [("us-east-1", "us-east-1a"), ("us-west-2", "us-west-2a"), ("eu-west-1", "eu-west-1a")],
    },
}


def members(preset):
    """The 9 nodes and 3 clients of a preset, each as a dict."""
    result = []
    for i, (region, zone) in enumerate(PRESETS[preset]["nodes"], start=1):
        result.append({"name": f"roach{i}", "ip": f"172.28.0.{10 + i}",
                       "region": region, "zone": zone, "kind": "node"})
    for i, (region, zone) in enumerate(PRESETS[preset]["clients"], start=1):
        result.append({"name": f"client{i}", "ip": f"172.28.0.{100 + i}",
                       "region": region, "zone": zone, "kind": "client"})
    return result


def container(name):
    """Docker's name for a member's container, e.g. roach1 -> crosszone-roach1-1."""
    return f"crosszone-{name}-1"


def write_topology(member_list):
    lines = ["# name ip region zone kind"]
    for m in member_list:
        lines.append(f"{m['name']} {m['ip']} {m['region']} {m['zone']} {m['kind']}")
    TOPOLOGY_FILE.write_text("\n".join(lines) + "\n")


def read_topology():
    result = []
    for line in TOPOLOGY_FILE.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        name, ip, region, zone, kind = line.split()
        result.append({"name": name, "ip": ip, "region": region, "zone": zone, "kind": kind})
    return result


# ---- the three kinds of containers ------------------------------------------
#   https://docs.docker.com/reference/compose-file/services/

def netagent_service(m, zone_delay, region_delay):
    """Owns the member's network: adds delay and counts bytes (see netagent/)."""
    return {
        "image": "crosszone-netagent",
        "pull_policy": "never",
        "init": True,                         # lets the container stop cleanly
        "cap_add": ["NET_ADMIN"],             # needed for tc and iptables
        "environment": {
            "MEMBER_NAME": m["name"],
            "ZONE_DELAY": zone_delay,
            "REGION_DELAY": region_delay,
        },
        "volumes": ["./topology.txt:/topology.txt:ro"],
        "networks": {"xz": {"ipv4_address": m["ip"], "aliases": [m["name"]]}},
    }


def node_service(m):
    """One CockroachDB node, using its netagent's network.
    https://www.cockroachlabs.com/docs/stable/cockroach-start"""
    return {
        "image": IMAGE,
        "network_mode": f"service:net-{m['name']}",
        "depends_on": [f"net-{m['name']}"],
        "command": [
            "start", "--insecure",
            f"--listen-addr=:{RPC_PORT}", f"--advertise-addr={m['name']}:{RPC_PORT}",
            f"--sql-addr=:{SQL_PORT}", f"--advertise-sql-addr={m['name']}:{SQL_PORT}",
            f"--http-addr=:{HTTP_PORT}",
            # One node per zone to find the cluster through.
            f"--join=roach1:{RPC_PORT},roach4:{RPC_PORT},roach7:{RPC_PORT}",
            # Tells CockroachDB which zone the node is in.
            f"--locality=region={m['region']},zone={m['zone']}",
            # Keep memory small: 9 nodes share one laptop.
            "--cache=64MiB", "--max-sql-memory=128MiB",
        ],
    }


def client_service(m):
    """An app machine: idles until the run script starts a workload in it.
    It uses the CockroachDB image only because that contains the workload tool."""
    return {
        "image": IMAGE,
        "network_mode": f"service:net-{m['name']}",
        "depends_on": [f"net-{m['name']}"],
        "entrypoint": ["sleep", "infinity"],
        "init": True,
    }


def generate(preset, zone_delay="500us", region_delay="30ms", sql_host_port=SQL_PORT, ui_host_port=8090):
    """Write cluster/out/topology.txt and cluster/out/compose.json."""
    member_list = members(preset)
    OUT.mkdir(parents=True, exist_ok=True)
    write_topology(member_list)

    services = {}
    for m in member_list:
        services[f"net-{m['name']}"] = netagent_service(m, zone_delay, region_delay)
        if m["kind"] == "node":
            services[m["name"]] = node_service(m)
        else:
            services[m["name"]] = client_service(m)

    # Make roach1's SQL port and web UI reachable from the laptop.
    services["net-roach1"]["ports"] = [f"{sql_host_port}:{SQL_PORT}", f"{ui_host_port}:{HTTP_PORT}"]

    compose = {
        "name": "crosszone",
        "services": services,
        "networks": {"xz": {"ipam": {"config": [{"subnet": SUBNET}]}}},
    }
    COMPOSE_FILE.write_text(json.dumps(compose, indent=2) + "\n")
    print(f"wrote {COMPOSE_FILE.relative_to(ROOT)} and {TOPOLOGY_FILE.relative_to(ROOT)} ({preset})")


# ---- running things -----------------------------------------------------------

def sql(statement, check=True):
    """Run one SQL statement on roach1. Output is tab-separated, header first."""
    return subprocess.run(
        ["docker", "exec", container("roach1"), "./cockroach", "sql", "--insecure",
         f"--host=roach1:{SQL_PORT}", "--format=tsv", "-e", statement],
        capture_output=True, text=True, check=check)


def live_node_count():
    result = sql("SELECT count(*) FROM crdb_internal.gossip_nodes WHERE is_live", check=False)
    words = result.stdout.split()     # ["count", "9"]
    if result.returncode != 0 or len(words) < 2:
        return 0
    return int(words[-1])


def build_netagent(quiet=False):
    """"Build the netagent image once. Fixes issue where all 12 netagent services build
    it themselves and causes it to fail."""
    subprocess.run(["docker", "build", "-t", "crosszone-netagent", str(ROOT / "netagent")],
                   check=True, capture_output=quiet)


def up(preset, zone_delay="500us", region_delay="30ms", sql_port=SQL_PORT, ui_port=8090, quiet=False):
    generate(preset, zone_delay, region_delay, sql_port, ui_port)
    build_netagent(quiet)
    subprocess.run(["docker", "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--quiet-pull"],
                   check=True, capture_output=quiet)
    deadline = time.time() + 120

    # A new cluster does nothing until "cockroach init" runs once.
    # Retry while the nodes are still starting.
    #   https://www.cockroachlabs.com/docs/stable/cockroach-init
    while True:
        result = subprocess.run(
            ["docker", "exec", container("roach1"), "./cockroach", "init", "--insecure",
             f"--host=roach1:{RPC_PORT}"],
            capture_output=True, text=True)
        if result.returncode == 0 or "already been initialized" in result.stderr:
            break
        if time.time() > deadline:
            sys.exit(f"cockroach init failed:\n{result.stderr}")
        time.sleep(2)

    # Wait until every node has joined.
    node_count = len(PRESETS[preset]["nodes"])
    while live_node_count() < node_count:
        if time.time() > deadline:
            sys.exit(f"only {live_node_count()}/{node_count} nodes joined")
        time.sleep(2)

    if not quiet:
        print(sql("SELECT node_id, address, locality FROM crdb_internal.gossip_nodes ORDER BY node_id").stdout)
    print(f"cluster up ({preset}). SQL: postgresql://root@localhost:{sql_port}?sslmode=disable"
          f"  UI: http://localhost:{ui_port}")


def down(quiet=False):
    """Stop and delete all containers and their data."""
    if not COMPOSE_FILE.exists():
        return    # nothing was ever started
    subprocess.run(["docker", "compose", "-f", str(COMPOSE_FILE), "down", "-v", "--remove-orphans"],
                   check=True, capture_output=quiet)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("gen", "up"):
        command = commands.add_parser(name)
        command.add_argument("preset", choices=PRESETS)
        command.add_argument("--zone-delay", default="500us", help="one-way cross-zone delay")
        command.add_argument("--region-delay", default="30ms", help="one-way cross-region delay")
        command.add_argument("--sql-port", type=int, default=SQL_PORT, help="laptop port for roach1 SQL")
        command.add_argument("--ui-port", type=int, default=8090, help="laptop port for the web UI")
    commands.add_parser("down")
    args = parser.parse_args()

    if args.command == "gen":
        generate(args.preset, args.zone_delay, args.region_delay, args.sql_port, args.ui_port)
    elif args.command == "up":
        up(args.preset, args.zone_delay, args.region_delay, args.sql_port, args.ui_port)
    elif args.command == "down":
        down()


if __name__ == "__main__":
    main()
