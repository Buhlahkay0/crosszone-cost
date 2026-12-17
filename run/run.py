"""The entire run script for experimentation.

Commonly used setups:
    python3 run/run.py smoke                    # Confirms if everything is working. Short test of config 2, mix A
    python3 run/run.py single 2 A               # Single full run: config 2, mix A, repeat 1
    python3 run/run.py single 3 B --repeat 2    # Single full run: config 3, mix B, repeat 2
    python3 run/run.py matrix                   # Configs 1-6 x mixes A/B/C x 3 repeats
    python3 run/run.py matrix --configs 2 --mixes A C --repeats 1   # Self explanatory
    python3 run/run.py smoke --workload tpcc                        # Same as smoke, but TPC-C
    python3 run/run.py single 2 --workload tpcc                     # TPC-C, config 2 (no mix)
    python3 run/run.py matrix --workload tpcc --configs 2 3 4       # TPC-C on configs 2-4

Every run gets a fresh cluster, then: load data -> warm-up (thrown away) -> measured run
-> idle period with no workload (the traffic the cluster makes on its own).
The warm-up is 5 minutes because a new cluster spends its first ~4 minutes on startup
work that sends extra traffic between zones; this keeps that out of the measured run.

Each run writes one folder in results/raw/:
    traffic.csv      bytes each machine SENT to each other machine (iptables: bytes on the wire)
    attribution.csv  bytes each node sent, by cause: raft / forwarding / snapshot (CockroachDB's own counters)
    summary.csv      one row: throughput and latency from the workload, where the leases were,
                     and how many follower reads there were
    cost.csv         traffic GB, estimated AWS transfer cost, and cost per million operations
    workload.log     the workload's full output
    idle/            traffic.csv, attribution.csv, summary.csv and cost.csv for the idle period

Costs are calculated and printed automatically after every measured run.
No separate cost-calculation command is needed for smoke, single, or matrix.

Configs:
    1  single-zone   all 9 nodes in one zone           client1 talks to all 9 nodes
    2  three-zone    3 nodes per zone                  client1 talks to all 9 nodes
    3  three-zone    same cluster as config 2          client1 talks only to roach1-3 (its own zone)
    4  three-zone    config 3 + leases pinned to       client1 talks only to roach1-3, and the table's
                     us-east-1a (client1's zone)       leaseholders are in that zone too
    5  three-zone    config 2 + follower reads         client1 talks to all 9 nodes; each read is answered
                     (mix C only)                      by the copy in that node's zone, ~4.2 s stale
    6  three-region  roach1-3 us-east-1, roach4-6      client1 talks to roach1-3 (its own region, one node
                     us-west-2, roach7-9 eu-west-1     per zone); copies go one per region

YCSB mixes: A = 50% reads / 50% updates, B = 95/5, C = 100% reads.

TPC-C (--workload tpcc) has no mix: it runs the standard TPC-C transaction mix over
--warehouses warehouses, with "tpcc" standing in for the mix in run ids and summary.csv
(e.g. cfg2_tpcc_r1). It uses --workers=CONCURRENCY and --wait=false (no think/keying
time), so like YCSB it is a closed loop of CONCURRENCY workers going as fast as they can.
One "operation" in ops_total / cost-per-million-ops is one TPC-C transaction, of any type.
Config 5 is skipped: follower reads make every transaction read-only, and TPC-C writes.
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
    4: {"preset": "three-zone", "targets": "local",
        "lease_preferences": "[[+zone=us-east-1a]]"},
    5: {"preset": "three-zone", "targets": "all",
        "url_options": "&options=-c%20default_transaction_use_follower_reads%3Don",
        "workload_flags": ["--tolerate-errors"],
        "mixes": ["C"]},
    6: {"preset": "three-region", "targets": "region",
        "lease_preferences": "[[+region=us-east-1]]"},
}
MIXES = ["A", "B", "C"]
TPCC = "tpcc"           # TPC-C's stand-in for a mix (run ids, summary.csv's mix column)
WAREHOUSES = 5          # default TPC-C size: ~500 MB of data, ~3 min to load (10 takes ~6 min)


def mixes_for(config, mixes):
    """The mixes from `mixes` that this config can run (all of them, TPC-C included, unless CONFIGS says otherwise)."""
    return [mix for mix in mixes if mix in CONFIGS[config].get("mixes", [*MIXES, TPCC])]


def data_target(mix):
    """What holds the workload's data: YCSB's one table, or TPC-C's whole database."""
    return "DATABASE tpcc" if mix == TPCC else "TABLE ycsb.usertable"


def setup_sql(config, mix):
    """SQL that pins this config's leases for the workload's data, or None if the config doesn't pin them."""
    preferences = CONFIGS[config].get("lease_preferences")
    if not preferences:
        return None
    return (f"ALTER {data_target(mix)} CONFIGURE ZONE USING "
            f"constraints = '[]', lease_preferences = '{preferences}'")


def workload_args(mix, warehouses):
    """Arguments after 'cockroach workload run' that pick the workload, the same in every config."""
    if mix == TPCC:
        # tpcc ignores --concurrency; its workers are --workers. --conns defaults to --workers with --wait=false.
        return ["tpcc", f"--warehouses={warehouses}", f"--workers={CONCURRENCY}", "--wait=false"]
    return ["ycsb", f"--workload={mix}", f"--concurrency={CONCURRENCY}"]

# CockroachDB's byte counters by what caused the traffic. iptables can't tell these
# apart because they all use the RPC port. They count messages BEFORE
# compression so they will have to be used for each cause's share of the traffic, not for dollars.
CRDB_COUNTERS = {
    "raft_sent_cross_zone_bytes":                    ("raft",       "cross_zone"),
    "raft_sent_cross_region_bytes":                  ("raft",       "cross_region"),
    "distsender_batch_requests_cross_zone_bytes":    ("forwarding", "cross_zone"),
    "distsender_batch_requests_cross_region_bytes":  ("forwarding", "cross_region"),
    "distsender_batch_responses_cross_zone_bytes":   ("forwarding", "cross_zone"),
    "distsender_batch_responses_cross_region_bytes": ("forwarding", "cross_region"),
    "range_snapshots_cross_zone_sent_bytes":         ("snapshot",   "cross_zone"),
    "range_snapshots_cross_region_sent_bytes":       ("snapshot",   "cross_region"),
}


# Helpers

def log(message):
    print(f"[{datetime.datetime.now():%H:%M:%S}] {message}", flush=True)


def db_url(node):
    return f"postgresql://root@{node}:{cluster.SQL_PORT}?sslmode=disable"


def target_nodes(config, topology):
    """'all' = every node (default); 'local' = only nodes in the client's zone;
    'region' = only nodes in the client's region."""
    nodes = [m for m in topology if m["kind"] == "node"]
    client = next(m for m in topology if m["name"] == CLIENT)
    if CONFIGS[config]["targets"] == "local":
        nodes = [m for m in nodes if m["zone"] == client["zone"]]
    elif CONFIGS[config]["targets"] == "region":
        nodes = [m for m in nodes if m["region"] == client["region"]]
    return [m["name"] for m in nodes]


def lease_zones(mix):
    """Zone of each usertable range's leaseholder (every range of the tpcc database for TPC-C),
    e.g. "us-east-1a us-east-1a us-east-1b".
    Leases can move during a run, so run_single reads this before and after measuring."""
    result = cluster.sql(f"SELECT lease_holder_locality FROM [SHOW RANGES FROM {data_target(mix)} "
                         "WITH DETAILS] ORDER BY range_id")
    return " ".join(line.split("zone=")[-1] for line in result.stdout.splitlines()[1:])


def workload(args_list, capture=True, timeout=None):
    """Run 'cockroach workload ...' inside the client container."""
    command = ["docker", "exec", cluster.container(CLIENT), "./cockroach", "workload", *args_list]
    return subprocess.run(command, capture_output=capture, text=True, timeout=timeout)


def netagent(member, *args_list):
    command = ["docker", "exec", cluster.container(f"net-{member}"), "netagent", *args_list]
    return subprocess.run(command, capture_output=True, text=True, check=True)


def node_vars(node, timeout=None):
    """Magic function that gets a node's /_status/vars page (every counter it keeps). Fetched with wget inside the
    node's netagent, which shares the node's network, so it goes over localhost and adds
    no traffic between machines.
    https://www.cockroachlabs.com/docs/stable/monitoring-and-alerting#prometheus-endpoint"""
    command = ["docker", "exec", cluster.container(f"net-{node}"),
               "wget", "-qO-", f"http://localhost:{cluster.HTTP_PORT}/_status/vars"]
    return subprocess.run(command, capture_output=True, text=True, check=True, timeout=timeout).stdout


def follower_reads(topology):
    """Reads answered by a copy that isn't the leaseholder, so far, added up over all nodes.
    Can't be reset, so run_single reads it before and after measuring and subtracts."""
    total = 0.0
    for member in topology:
        if member["kind"] != "node":
            continue
        values = [float(line.split()[-1]) for line in node_vars(member["name"]).splitlines()
                  if line.split("{")[0].split(" ")[0] == "follower_reads_success_count"]
        if not values:
            sys.exit(f"{member['name']}: /_status/vars has no follower_reads_success_count")
        total += sum(values)
    return total


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["run_id"])
        writer.writeheader()
        writer.writerows(rows)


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


def parse_counters(page):
    """Pick CRDB_COUNTERS out of a /_status/vars page"""
    values = {}
    for line in page.splitlines():
        if line.startswith("#"):
            continue
        name = line.split("{")[0].split(" ")[0]
        if name in CRDB_COUNTERS:
            values[name] = float(line.split()[-1])
    return values


def read_crdb_counters(topology):
    """CRDB_COUNTERS on every node, as {node name: {counter: value}}."""
    result = {}
    for member in topology:
        if member["kind"] != "node":
            continue
        values = parse_counters(node_vars(member["name"]))
        missing = [name for name in CRDB_COUNTERS if name not in values]
        if missing:
            sys.exit(f"{member['name']}: /_status/vars has no {', '.join(missing)}")
        result[member["name"]] = values
    return result


def attribution_rows(run_id, topology, before, after):
    """One row per node per counter: the bytes it counted between the two readings."""
    rows = []
    for member in topology:
        if member["name"] not in after:
            continue
        for name, (mechanism, scope) in CRDB_COUNTERS.items():
            rows.append({
                "run_id": run_id,
                "node": member["name"], "zone": member["zone"], "region": member["region"],
                "mechanism": mechanism, "scope": scope, "metric": name,
                "bytes": round(after[member["name"]][name] - before[member["name"]][name]),
            })
    return rows


# Meters

def start_meters(topology):
    """Zero the iptables meters and take a "before" reading of CockroachDB's counters
    since they can't be zeroed"""
    started = time.monotonic()
    for member in topology:
        netagent(member["name"], "counters-reset")
    return started, read_crdb_counters(topology)


def stop_meters(run_id, topology, before):
    """Take the "after" reading of CockroachDB's counters and read the iptables meters"""
    started, counters_before = before
    counters_after = read_crdb_counters(topology)
    seconds = time.monotonic() - started
    traffic = collect_traffic(run_id, topology)
    return traffic, attribution_rows(run_id, topology, counters_before, counters_after), seconds


# Single run

def run_folder(run_id):
    """results/raw/<run_id>/ and add a timestamp if that run already exists"""
    folder = RESULTS / run_id
    if folder.exists():
        folder = RESULTS / f"{run_id}_{datetime.datetime.now():%Y%m%d-%H%M%S}"
    folder.mkdir(parents=True)
    return folder


def run_single(config, mix, repeat, warmup, duration, idle, topology, warehouses=WAREHOUSES):
    """`mix` is A/B/C for YCSB, or TPCC for TPC-C with `warehouses` warehouses."""
    run_id = f"cfg{config}_{mix}_r{repeat}"
    urls = [db_url(node) + CONFIGS[config].get("url_options", "") for node in target_nodes(config, topology)]
    common = [*workload_args(mix, warehouses), *CONFIGS[config].get("workload_flags", [])]
    log(f"{run_id}: client talks to {len(urls)} node(s)")

    sql = setup_sql(config, mix)
    if sql:
        setup = cluster.sql(sql, check=False)
        if setup.returncode != 0:
            sys.exit(f"setup SQL failed:\n{setup.stderr}")

    # 1. Warm-up (thrown away). Lets caches fill, and lets a fresh cluster finish its
    #    startup work (~4 min) so that traffic isn't counted as the workload's.
    log(f"{run_id}: warm-up {warmup}s")
    warm = workload(["run", *common, f"--duration={warmup}s", *urls])
    if warm.returncode != 0:
        sys.exit(f"warm-up failed:\n{warm.stderr[-2000:]}")

    # 2. Measured run
    log(f"{run_id}: measuring {duration}s")
    started = datetime.datetime.now()
    leases_start = lease_zones(mix)
    follower_start = follower_reads(topology)
    before = start_meters(topology)
    result = workload(["run", *common, f"--duration={duration}s", *urls])
    traffic, attribution, metered = stop_meters(run_id, topology, before)
    follower_count = round(follower_reads(topology) - follower_start)
    leases_end = lease_zones(mix)
    log(f"{run_id}: leases in {leases_start} (start) -> {leases_end} (end), "
        f"{follower_count:,} follower reads")
    if result.returncode != 0:
        sys.exit(f"workload failed:\n{result.stderr[-2000:]}")
    stats = parse_workload_summary(result.stdout)

    # 3. Idle: same meters with no workload. Measures what the cluster sends on its own (liveness
    #    heartbeats, etc.). Cost per second not per operation.
    log(f"{run_id}: idle {idle}s (no workload)")
    idle_started = datetime.datetime.now()
    before = start_meters(topology)
    time.sleep(idle)
    idle_traffic, idle_attribution, idle_seconds = stop_meters(run_id, topology, before)

    # 4. Save
    folder = run_folder(run_id)
    write_csv(folder / "traffic.csv", traffic)
    write_csv(folder / "attribution.csv", attribution)
    summary = {"run_id": run_id, "config": config, "preset": CONFIGS[config]["preset"], "mix": mix,
            "repeat": repeat, "started": f"{started:%Y-%m-%d %H:%M:%S}",
            "warmup_s": warmup, "duration_s": duration, "metered_s": round(metered, 1),
            "concurrency": CONCURRENCY, "warehouses": warehouses if mix == TPCC else "", "targets": len(urls),
            "lease_zones_start": leases_start, "lease_zones_end": leases_end,
            "follower_reads": follower_count, **stats}
    write_csv(folder / "summary.csv", [summary])
    (folder / "workload.log").write_text(result.stdout + "\n--- stderr ---\n" + result.stderr)
    write_csv(folder / "idle" / "traffic.csv", idle_traffic)
    write_csv(folder / "idle" / "attribution.csv", idle_attribution)
    write_csv(folder / "idle" / "summary.csv", [{
        "run_id": run_id, "phase": "idle", "started": f"{idle_started:%Y-%m-%d %H:%M:%S}",
        "duration_s": round(idle_seconds, 1)}])

    # 5. Calculate costs using this run's traffic and measured operation count.
    #    The idle period has no operations, so its cost.csv only has dollars.
    operations = int(stats["ops_total"]) if stats["ops_total"] else None
    costs = cost_summary(calculate_cost(traffic), operations)
    save_costs(costs, folder / "cost.csv")
    print_totals(costs)
    save_costs(cost_summary(calculate_cost(idle_traffic)), folder / "idle" / "cost.csv")

    # 6. Sanity line
    cross_zone_bytes = sum(r["bytes"] for r in traffic if r["cross_zone"])
    ops = float(stats["ops_total"] or 0)
    per_op = f"{cross_zone_bytes / ops:,.0f} bytes/op" if ops else "n/a"
    log(f"{run_id}: done -> {folder.relative_to(ROOT)} | ops {stats['ops_total'] or '?'} | "
        f"p99 {stats['p99_ms'] or '?'} ms | cross-zone {cross_zone_bytes / 1e6:,.1f} MB ({per_op})")


# cluster lifecycle

def start_cluster(preset, mix="A", warehouses=WAREHOUSES):
    """Fresh cluster loaded with the data `mix` needs: YCSB's usertable, or TPC-C's `warehouses` warehouses."""
    attempts = 1 if mix == TPCC else 3
    transient_errors = ("remote wall time is too far ahead", "lost quorum", "replica unavailable")
    t0 = time.monotonic()
    for attempt in range(1, attempts + 1):
        log(f"starting fresh cluster: {preset} (attempt {attempt}/{attempts})")
        cluster.down(quiet=True)
        cluster.up(preset, quiet=True)
        if mix == TPCC:
            log(f"loading TPC-C data ({warehouses} warehouses)")
            # INSERT avoids the memory limit that the default IMPORT can exceed.
            init = workload(["init", "tpcc", f"--warehouses={warehouses}",
                             "--data-loader=INSERT", db_url("roach1")])
        else:
            log("loading YCSB data")
            init = workload(["init", "ycsb", db_url("roach1")])
        if init.returncode == 0:
            time.sleep(10)
            log(f"cluster ready in {time.monotonic() - t0:.0f}s")
            return cluster.read_topology()

        # An ambiguous import may have partially committed. Recreate the test
        # cluster before retrying so every attempt starts with an empty database.
        error = init.stderr.lower()
        reason = next((message for message in transient_errors if message in error), None)
        if reason is None or attempt == attempts:
            sys.exit(f"workload init failed (attempt {attempt}/{attempts}):\n{init.stderr[-2000:]}")
        log(f"YCSB setup failed ({reason}). Retrying with a fresh cluster.")


def run_matrix(configs, mixes, repeats, warmup, duration, idle, keep, warehouses=WAREHOUSES):
    """One fresh cluster per config, then every mix and repeat on it."""
    total = sum(len(mixes_for(config, mixes)) for config in configs) * repeats
    done = 0
    t0 = time.time()
    try:
        for config in configs:
            for repeat in range(1, repeats + 1):
                for mix in mixes_for(config, mixes):
                    topology = start_cluster(CONFIGS[config]["preset"], mix, warehouses)
                    run_single(config, mix, repeat, warmup, duration, idle, topology, warehouses)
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

    def timing(p, warmup, duration, idle):
        p.add_argument("--warmup", type=int, default=warmup, help=f"seconds of warm-up (default {warmup})")
        p.add_argument("--duration", type=int, default=duration, help=f"seconds measured (default {duration})")
        p.add_argument("--idle", type=int, default=idle, help=f"seconds of idle measurement (default {idle})")
        p.add_argument("--keep", action="store_true", help="leave the cluster running afterwards")
        p.add_argument("--workload", choices=["ycsb", "tpcc"], default="ycsb",
                       help="ycsb (default) or tpcc; tpcc takes no mix")
        p.add_argument("--warehouses", type=int, default=WAREHOUSES,
                       help=f"TPC-C warehouses to load and run against (default {WAREHOUSES})")

    smoke = commands.add_parser("smoke", help="short test that everything works (a few minutes)")
    timing(smoke, 10, 20, 20)

    single = commands.add_parser("single", help="one config + one mix")
    single.add_argument("config", type=int, choices=CONFIGS)
    single.add_argument("mix", choices=MIXES, nargs="?", help="YCSB mix (required for ycsb, omitted for tpcc)")
    single.add_argument("--repeat", type=int, default=1)
    timing(single, 300, 300, 60)

    matrix = commands.add_parser("matrix", help="every config x mix x repeat")
    matrix.add_argument("--configs", type=int, nargs="+", choices=CONFIGS, default=[1, 2, 3, 4, 5, 6])
    matrix.add_argument("--mixes", nargs="+", choices=MIXES, help="YCSB mixes (default A B C; not for tpcc)")
    matrix.add_argument("--repeats", type=int, default=3)
    timing(matrix, 300, 300, 60)

    args = parser.parse_args()
    tpcc = args.workload == "tpcc"
    if args.command == "smoke":
        run_matrix([2], [TPCC if tpcc else "A"], 1, args.warmup, args.duration, args.idle, args.keep,
                   args.warehouses)
    elif args.command == "single":
        if tpcc and args.mix:
            parser.error("tpcc has no mix: leave it out")
        if not tpcc and not args.mix:
            parser.error("ycsb needs a mix: A, B or C")
        mix = TPCC if tpcc else args.mix
        if not mixes_for(args.config, [mix]):
            parser.error(f"config {args.config} only runs mix {' '.join(CONFIGS[args.config]['mixes'])}")
        topology = start_cluster(CONFIGS[args.config]["preset"], mix, args.warehouses)
        try:
            run_single(args.config, mix, args.repeat, args.warmup, args.duration, args.idle, topology,
                       args.warehouses)
        finally:
            if not args.keep:
                cluster.down(quiet=True)
    elif args.command == "matrix":
        if tpcc and args.mixes:
            parser.error("tpcc has no mixes: leave out --mixes")
        mixes = [TPCC] if tpcc else args.mixes or MIXES
        run_matrix(args.configs, mixes, args.repeats, args.warmup, args.duration, args.idle, args.keep,
                   args.warehouses)


if __name__ == "__main__":
    main()
