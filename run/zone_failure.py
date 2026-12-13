"""Compare timed zone outages with healthy controls using the existing YCSB configs."""
import argparse
import re
import shutil
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from run import (CLIENT, CONCURRENCY, CONFIGS, MIXES, cluster, collect_traffic,
                 db_url, log, mixes_for, setup_sql, start_cluster, target_nodes, workload,
                 write_csv)
from cost_calc import calculate_cost, cost_summary, save_costs


RESULTS = Path(__file__).resolve().parents[1] / "results" / "zone_failure"
INTERVAL = re.compile(r"\s*(\d+\.\d+)s\s+(\d+)\s+([\d.]+)\s+[\d.]+"
                      r"\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+[\d.]+\s+(read|update)\s*")


def failure_nodes(topology, requested_zone):
    nodes = [member for member in topology if member["kind"] == "node"]
    client = next(member for member in topology if member["name"] == CLIENT)
    client_zone = client["zone"]
    zones = {member["zone"] for member in nodes}
    regional_zones = {member["zone"] for member in nodes if member["region"] == client["region"]}
    zone = requested_zone or min(regional_zones - {client_zone}, default=client_zone)
    if zone not in zones:
        raise ValueError(f"Zone {zone} is unavailable. Choose from {', '.join(sorted(zones))}.")
    return zone, [cluster.container(member["name"]) for member in nodes if member["zone"] == zone]


def interval_rows(output, windows):
    rows = []
    for line in output.splitlines():
        match = INTERVAL.fullmatch(line)
        if match is None:
            continue
        elapsed, errors, rate, p50, p95, p99, operation = match.groups()
        end = float(elapsed)
        phase = next((name for name, start, stop in windows if start <= end - 1 and end <= stop), "boundary")
        rows.append({"phase": phase, "elapsed_s": elapsed, "operation": operation,
                     "errors_reported": errors, "ops_per_sec": rate,
                     "p50_ms": p50, "p95_ms": p95, "p99_ms": p99})
    return rows


def take_snapshot(run_id, topology, origin):
    started = time.monotonic() - origin
    traffic = collect_traffic(run_id, topology)
    ended = time.monotonic() - origin
    return (started + ended) / 2, ended - started, traffic


def save_phases(folder, snapshots, output):
    windows = [(phase, before[0], after[0]) for phase, before, after in snapshots]
    intervals = interval_rows(output, windows)
    write_csv(folder / "intervals.csv", intervals)
    summaries = []
    for phase, before, after in snapshots:
        initial = {(row["from_node"], row["to_node"], row["class"]): row["bytes"] for row in before[2]}
        traffic = [{**row, "bytes": row["bytes"] - initial[row["from_node"], row["to_node"], row["class"]]}
                   for row in after[2]]
        write_csv(folder / phase / "traffic.csv", traffic)
        # The one-second rates are rounded by YCSB. Use them as an estimate for phase costs.
        samples = [row for row in intervals if row["phase"] == phase]
        operations = round(sum(float(row["ops_per_sec"]) for row in samples)) if samples else None
        sample_seconds = len({row["elapsed_s"] for row in samples})
        costs = cost_summary(calculate_cost(traffic), operations)
        save_costs(costs, folder / phase / "cost.csv")
        total = next(row for row in costs if row["category"] == "total" and row["class"] == "all")
        summaries.append({"phase": phase, "start_s": round(before[0], 3), "end_s": round(after[0], 3),
                          "start_snapshot_s": round(before[1], 3), "end_snapshot_s": round(after[1], 3),
                          "sample_seconds": sample_seconds, "estimated_successful_ops": operations,
                          "sampled_ops_per_sec": operations / sample_seconds if sample_seconds else None,
                          "estimated_cost_usd": total["estimated_cost_usd"],
                          "cost_per_million_ops_usd": total["cost_per_million_ops_usd"]})
    write_csv(folder / "phases.csv", summaries)


def run_case(config, mix, repeat, control, args, batch):
    settings = CONFIGS[config]
    topology = start_cluster(settings["preset"])
    zone, containers = failure_nodes(topology, args.zone)
    run_id = f"cfg{config}_{mix}_r{repeat}_{'control' if control else 'outage'}"
    log(f"{run_id}: target zone {zone}")
    folder = batch / run_id
    folder.mkdir(parents=True)
    sql = setup_sql(config, mix)
    if sql:
        cluster.sql(sql)
    urls = [db_url(node) + settings.get("url_options", "") for node in target_nodes(config, topology)]
    common = ["ycsb", f"--workload={mix}", f"--concurrency={CONCURRENCY}"]
    warm = workload(["run", *common, *settings.get("workload_flags", []), f"--duration={args.warmup}s", *urls])
    warm.check_returncode()

    # Keep the same client process and connection pool through failure and recovery.
    command = ["docker", "exec", cluster.container(CLIENT), "./cockroach", "workload",
               "run", *common, "--tolerate-errors", f"--duration={args.healthy + args.outage + args.recovery + 60}s", *urls]
    events = []
    snapshots = []
    with (folder / "workload.log").open("w") as stdout, (folder / "workload-errors.log").open("w") as stderr:
        started = time.monotonic()
        traffic = collect_traffic(run_id, topology)
        origin = time.monotonic()
        first = (0, origin - started, traffic)
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr)
        restore = False
        try:
            before = first
            for phase, seconds, action in (("healthy", args.healthy, "kill"),
                                           ("outage", args.outage, "start"),
                                           ("recovery", args.recovery, None)):
                try:
                    process.wait(timeout=seconds)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise RuntimeError(f"YCSB exited during {phase}. See {folder / 'workload-errors.log'}")
                after = take_snapshot(run_id, topology, origin)
                snapshots.append((phase, before, after))
                before = after
                if action:
                    log(f"{run_id}: {'control marker' if control else action} at the end of {phase}")
                    start = time.monotonic() - origin
                    if not control:
                        if action == "kill":
                            restore = True
                        subprocess.run(["docker", action, *containers], check=True, timeout=30, capture_output=True)
                        if action == "start":
                            restore = False
                    end = time.monotonic() - origin
                    events.append({"event": action, "zone": zone, "control": control,
                                   "start_s": round(start, 3), "end_s": round(end, 3)})
                    # Measure transitions separately from the steady phase on either side.
                    before = take_snapshot(run_id, topology, origin)
                    snapshots.append((action, after, before))
        finally:
            # Only the host-side Docker CLI is terminated here. The batch tears down
            # the disposable client container before starting another case or exiting.
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            if restore:
                subprocess.run(["docker", "start", *containers], timeout=30, capture_output=True)
            write_csv(folder / "events.csv", events)
            save_phases(folder, snapshots, (folder / "workload.log").read_text(errors="replace"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configs", nargs="+", type=int, choices=CONFIGS, default=sorted(CONFIGS))
    parser.add_argument("--mixes", nargs="+", choices=MIXES, default=MIXES,
                        help="workloads to test (default: A B C)")
    parser.add_argument("--repeats", type=int, default=3,
                        help="repeats per configuration and workload (default: 3)")
    parser.add_argument("--zone", help="zone to fail (default: another zone in the client's region if available)")
    parser.add_argument("--warmup", type=int, default=300)
    parser.add_argument("--healthy", type=int, default=60)
    parser.add_argument("--outage", type=int, default=60)
    parser.add_argument("--recovery", type=int, default=60)
    parser.add_argument("--no-control", action="store_true")
    parser.add_argument("--overwrite", metavar="TIMESTAMP", help="replace an existing results batch after all runs succeed")
    args = parser.parse_args()
    if min(args.repeats, args.warmup, args.healthy, args.outage, args.recovery) < 1:
        parser.error("repeats and phase durations must be positive")
    cases = [(config, mix) for config in dict.fromkeys(args.configs)
             for mix in mixes_for(config, dict.fromkeys(args.mixes))]
    if not cases:
        parser.error("no configuration supports the requested workload mixes")
    if args.zone:
        for config, _ in cases:
            try:
                failure_nodes(cluster.members(CONFIGS[config]["preset"]), args.zone)
            except ValueError as error:
                parser.error(f"config {config}: {error}")
    destination = None
    if args.overwrite:
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}", args.overwrite):
            parser.error("--overwrite requires an existing batch timestamp in YYYYMMDD-HHMMSS format")
        destination = RESULTS / args.overwrite
        if not destination.is_dir() or destination.resolve() != RESULTS.resolve() / args.overwrite:
            parser.error(f"no local results batch named {args.overwrite}")
        batch = RESULTS / f"rerun-{args.overwrite}-{uuid4().hex}"
        batch.mkdir()
    else:
        batch = RESULTS / time.strftime("%Y%m%d-%H%M%S")
        batch.mkdir(parents=True)
    try:
        for config, mix in cases:
            for repeat in range(1, args.repeats + 1):
                for control in ([False] if args.no_control else [True, False]):
                    run_case(config, mix, repeat, control, args, batch)
    finally:
        cluster.down(quiet=True)
    if destination is not None:
        backup = batch.with_name(f"{batch.name}-previous")
        destination.rename(backup)
        try:
            batch.rename(destination)
        except OSError:
            backup.rename(destination)
            raise
        if backup.resolve() != RESULTS.resolve() / backup.name:
            raise RuntimeError(f"Cannot remove backup outside the results directory: {backup}")
        shutil.rmtree(backup)
        batch = destination
    log(f"Zone failure results: {batch}")


if __name__ == "__main__":
    main()
