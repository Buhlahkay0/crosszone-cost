"""The entire run script for experimentation.

Commonly used setups:
    python3 run/run.py smoke                    # Confirms if everything is working. 20-second test of config 2, mix A
    python3 run/run.py single 2 A               # Single full run: config 2, mix A, repeat 1
    python3 run/run.py single 3 B --repeat 2    # Single full run: config 3, mix B, repeat 2
    python3 run/run.py matrix                   # Configs 1-3 x mixes A/B/C x 3 repeats
    python3 run/run.py matrix --configs 2 --mixes A C --repeats 1   # Self explanatory

Each run writes one folder in results/raw/:
    traffic.csv    bytes each machine SENT to each other machine
    summary.csv    one row: throughput and latency from the workload
    cost.csv       traffic GB, estimated AWS transfer cost, and cost per million operations
    workload.log   the workload's full output

Costs are calculated and printed automatically after every measured run.
No separate cost-calculation command is needed for smoke, single, or matrix.

Configs:
    1  single-zone   all 9 nodes in one zone           client1 talks to all 9 nodes
    2  three-zone    3 nodes per zone                  client1 talks to all 9 nodes
    3  three-zone    same cluster as config 2          client1 talks only to roach1-3 (its own zone)

YCSB mixes: A = 50% reads / 50% updates, B = 95/5, C = 100% reads.
"""
import argparse
import csv
import datetime
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cluster import cluster
from cost_calc import calculate_cost, cost_summary, print_totals, save_costs

RESULTS = ROOT / "results" / "raw"
CLIENT = "client1"
CONCURRENCY = 8

CONFIGS = {
    1: {"preset": "single-zone", "targets": "all"},
    2: {"preset": "three-zone", "targets": "all"},
    3: {"preset": "three-zone", "targets": "local"},
}
MIXES = ["A", "B", "C"]


# Helpers

def log(message):
    print(f"[{datetime.datetime.now():%H:%M:%S}] {message}", flush=True)


def db_url(node):
    return f"postgresql://root@{node}:{cluster.SQL_PORT}?sslmode=disable"


def target_nodes(config, topology):
    """'all' = every node (default); 'local' = only nodes in the client's zone."""
    nodes = [m for m in topology if m["kind"] == "node"]
    if CONFIGS[config]["targets"] == "local":
        client_zone = next(m["zone"] for m in topology if m["name"] == CLIENT)
        nodes = [m for m in nodes if m["zone"] == client_zone]
    return [m["name"] for m in nodes]


def workload(args_list, capture=True):
    """Run 'cockroach workload ...' inside the client container."""
    command = ["docker", "exec", cluster.container(CLIENT), "./cockroach", "workload", *args_list]
    return subprocess.run(command, capture_output=capture, text=True)


def netagent(member, *args_list):
    command = ["docker", "exec", cluster.container(f"net-{member}"), "netagent", *args_list]
    return subprocess.run(command, capture_output=True, text=True, check=True)


# Parsing

def parse_workload_summary(output):
    """Read the final summary line that 'cockroach workload run' prints, e.g.

    _elapsed___errors_____ops(total)___ops/sec(cum)__avg(ms)__p50(ms)__p95(ms)__p99(ms)_pMax(ms)__result
      300.0s        0         612000         2040.0      3.9      1.9      9.4     15.7    104.9

    """
    keys = ["elapsed_s", "errors", "ops_total", "ops_per_sec", "avg_ms", "p50_ms", "p95_ms", "p99_ms", "pmax_ms"]
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("_elapsed") and "__result" in line:
            for next_line in lines[i + 1:]:
                numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", next_line)
                if len(numbers) >= len(keys):
                    return dict(zip(keys, numbers[:len(keys)]))
    return {key: "" for key in keys}


def collect_traffic(run_id, topology):
    """Get netagent counters. Keep only bytes SENT."""
    by_name = {m["name"]: m for m in topology}
    rows = []
    for member in topology:
        output = netagent(member["name"], "counters").stdout
        for line in output.splitlines():
            parts = line.split()
            if len(parts) != 5 or parts[0] != "out":
                continue
            _, peer, traffic_class, packets, bytes_ = parts
            other = by_name[peer]
            rows.append({
                "run_id": run_id,
                "from_node": member["name"], "from_zone": member["zone"], "from_region": member["region"],
                "to_node": peer, "to_zone": other["zone"], "to_region": other["region"],
                "class": traffic_class,
                "bytes": int(bytes_),
                "cross_zone": int(member["zone"] != other["zone"]),
                "cross_region": int(member["region"] != other["region"]),
            })
    return rows


# Single run

def run_folder(run_id):
    """results/raw/<run_id>/ and add a timestamp if that run already exists"""
    folder = RESULTS / run_id
    if folder.exists():
        folder = RESULTS / f"{run_id}_{datetime.datetime.now():%Y%m%d-%H%M%S}"
    folder.mkdir(parents=True)
    return folder


def run_single(config, mix, repeat, warmup, duration, topology):
    run_id = f"cfg{config}_{mix}_r{repeat}"
    urls = [db_url(node) for node in target_nodes(config, topology)]
    common = ["ycsb", f"--workload={mix}", f"--concurrency={CONCURRENCY}"]
    log(f"{run_id}: client talks to {len(urls)} node(s)")

    # 1. Let caches fill and connections settle. Throw away
    log(f"{run_id}: warm-up {warmup}s")
    warm = workload(["run", *common, f"--duration={warmup}s", *urls])
    if warm.returncode != 0:
        sys.exit(f"warm-up failed:\n{warm.stderr[-2000:]}")

    # 2. Zero meters right before the measured run
    for member in topology:
        netagent(member["name"], "counters-reset")

    # 3. Measured run
    log(f"{run_id}: measuring {duration}s")
    started = datetime.datetime.now()
    result = workload(["run", *common, f"--duration={duration}s", *urls])
    if result.returncode != 0:
        sys.exit(f"workload failed:\n{result.stderr[-2000:]}")

    # 4. Read every meter immediately after
    traffic = collect_traffic(run_id, topology)
    stats = parse_workload_summary(result.stdout)

    # 5. Save
    folder = run_folder(run_id)
    with open(folder / "traffic.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(traffic[0].keys()) if traffic else ["run_id"])
        writer.writeheader()
        writer.writerows(traffic)
    summary = {"run_id": run_id, "config": config, "preset": CONFIGS[config]["preset"], "mix": mix,
            "repeat": repeat, "started": f"{started:%Y-%m-%d %H:%M:%S}",
            "warmup_s": warmup, "duration_s": duration,
            "concurrency": CONCURRENCY, "targets": len(urls), **stats}
    with open(folder / "summary.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(summary.keys()))
        writer.writeheader()
        writer.writerow(summary)
    (folder / "workload.log").write_text(result.stdout + "\n--- stderr ---\n" + result.stderr)

    # 6. Calculate costs using this run's traffic and measured operation count.
    operations = int(stats["ops_total"]) if stats["ops_total"] else None
    costs = cost_summary(calculate_cost(traffic), operations)
    save_costs(costs, folder / "cost.csv")
    print_totals(costs)

    # 7. Sanity line
    cross_zone_bytes = sum(r["bytes"] for r in traffic if r["cross_zone"])
    ops = float(stats["ops_total"] or 0)
    per_op = f"{cross_zone_bytes / ops:,.0f} bytes/op" if ops else "n/a"
    log(f"{run_id}: done -> {folder.relative_to(ROOT)} | ops {stats['ops_total'] or '?'} | "
        f"p99 {stats['p99_ms'] or '?'} ms | cross-zone {cross_zone_bytes / 1e6:,.1f} MB ({per_op})")


# cluster lifecycle

def start_cluster(preset):
    log(f"starting cluster: {preset}")
    cluster.down(quiet=True)
    cluster.up(preset, quiet=True)
    log("loading YCSB data")
    init = workload(["init", "ycsb", db_url("roach1")])
    if init.returncode != 0:
        sys.exit(f"workload init failed:\n{init.stderr[-2000:]}")
    return cluster.read_topology()


def run_matrix(configs, mixes, repeats, warmup, duration, keep):
    """One fresh cluster per config, then every mix and repeat on it."""
    total = len(configs) * len(mixes) * repeats
    done = 0
    t0 = time.time()
    try:
        for config in configs:
            topology = start_cluster(CONFIGS[config]["preset"])
            for repeat in range(1, repeats + 1):
                for mix in mixes:
                    run_single(config, mix, repeat, warmup, duration, topology)
                    done += 1
                    elapsed = time.time() - t0
                    log(f"progress {done}/{total} ({elapsed / 60:.0f} min so far, "
                        f"~{elapsed / done * (total - done) / 60:.0f} min left)")
    finally:
        if not keep:
            log("shutting cluster down")
            cluster.down(quiet=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def timing(p, warmup, duration):
        p.add_argument("--warmup", type=int, default=warmup, help=f"seconds of warm-up (default {warmup})")
        p.add_argument("--duration", type=int, default=duration, help=f"seconds measured (default {duration})")
        p.add_argument("--keep", action="store_true", help="leave the cluster running afterwards")

    smoke = commands.add_parser("smoke", help="20-second test that everything works")
    timing(smoke, 10, 20)

    single = commands.add_parser("single", help="one config + one mix")
    single.add_argument("config", type=int, choices=CONFIGS)
    single.add_argument("mix", choices=MIXES)
    single.add_argument("--repeat", type=int, default=1)
    timing(single, 60, 300)

    matrix = commands.add_parser("matrix", help="every config x mix x repeat")
    matrix.add_argument("--configs", type=int, nargs="+", choices=CONFIGS, default=[1, 2, 3])
    matrix.add_argument("--mixes", nargs="+", choices=MIXES, default=MIXES)
    matrix.add_argument("--repeats", type=int, default=3)
    timing(matrix, 60, 300)

    args = parser.parse_args()
    if args.command == "smoke":
        run_matrix([2], ["A"], 1, args.warmup, args.duration, args.keep)
    elif args.command == "single":
        topology = start_cluster(CONFIGS[args.config]["preset"])
        try:
            run_single(args.config, args.mix, args.repeat, args.warmup, args.duration, topology)
        finally:
            if not args.keep:
                cluster.down(quiet=True)
    elif args.command == "matrix":
        run_matrix(args.configs, args.mixes, args.repeats, args.warmup, args.duration, args.keep)


if __name__ == "__main__":
    main()
