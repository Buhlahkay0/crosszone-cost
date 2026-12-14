"""Zone-failure numbers: unavailability, recovery time and re-replication traffic.

    python3 analysis/zone_failure_table.py

Reads every batch in results/zone_failure/ and writes two tables to results/analysis/,
each with the mean, min and max over the repeats of every config and mix:

zone_failure_10min.csv  (10-minute outages, configs 2-6)
    Uses the measurements those runs saved themselves (availability.csv, phase_metrics.csv).
    CockroachDB re-replicates a dead node's data after 5 minutes (server.time_until_store_dead),
    so only these runs show re-replication.
    healthy_probe_fail_pct     % of 1.5 s SQL probes that failed BEFORE the kill: the noise floor
    longest_failure_s          longest stretch of failed probes, anywhere in the run
    first_success_after_restart_s, throughput_recovery_s
                               seconds after the restart until a probe succeeds / until throughput
                               is back (throughput_recovery_not_reached counts runs where it never was)
    snapshot_mb_outage, snapshot_cross_zone_mb_outage, snapshot_cross_region_mb_outage
                               bytes of range snapshots sent while the zone was down: re-replication
                               (all of them / between zones of one region / between regions)
    snapshot_mb_recovery       bytes of range snapshots sent after the restart: catching the zone up
    new_voter_ranges           ranges that gained a new replica while the zone was down

zone_failure_1min.csv  (1-minute outages, configs 1-6, each compared with its no-outage control)
    zero_s             seconds with no successful operations, from the kill to the end of the run
    outage_tput_pct    throughput while the zone is down, as % of the control's in the same window
    recovery_s         seconds after the restart until throughput (5 s average) is back to 80% of
                       the control's recovery-phase throughput (recovery_not_reached counts the rest)

A case run in more than one batch uses the most recent batch.
"""
import csv
import re
from collections import defaultdict
from pathlib import Path
from statistics import fmean

ROOT = Path(__file__).resolve().parent.parent
BATCHES = ROOT / "results" / "zone_failure"
OUTPUT = ROOT / "results" / "analysis"
CASE = re.compile(r"cfg(\d)_([ABC])_r(\d)_(control|outage)")
MB = 1e6


def read_rows(path):
    with path.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def number(value):
    return float(value) if value not in ("", None) else None


def latest_runs():
    """{(minutes, config, mix, repeat, mode): folder}. Batch names are timestamps, so later ones win."""
    runs = {}
    folders = [*BATCHES.glob("*/cfg*"), *BATCHES.glob("config */*/cfg*")]
    for folder in sorted(folders, key=lambda f: (f.parent.name, f.name)):
        match = CASE.fullmatch(folder.name)
        if not match or not (folder / "phases.csv").exists():
            continue
        events = {row["event"]: row for row in read_rows(folder / "events.csv")}
        minutes = round((float(events["start"]["start_s"]) - float(events["kill"]["start_s"])) / 60)
        if minutes in (1, 10):      # skips the cfg4_A_r3 outage that ran ~51 minutes by mistake
            config, mix, repeat, mode = match.groups()
            runs[minutes, int(config), mix, int(repeat), mode] = folder
    return runs


def ten_minute_metrics(folder):
    availability = read_rows(folder / "availability.csv")[0]
    phases = {row["phase"]: row for row in read_rows(folder / "phase_metrics.csv")}
    healthy = phases["healthy"]
    recovery_s = number(availability["throughput_recovery_after_restart_approx_s"])
    return {
        "healthy_probe_fail_pct": 100 * int(healthy["failed_read_probes"]) / int(healthy["read_probes"]),
        "longest_failure_s": number(availability["longest_probe_failure_window_s"]),
        "first_success_after_restart_s": number(availability["first_success_after_restart_s"]),
        "throughput_recovery_s": recovery_s,
        "throughput_recovery_not_reached": int(recovery_s is None),
        "snapshot_mb_outage": number(phases["outage"]["range_snapshots_sent_bytes_observed"]) / MB,
        "snapshot_cross_zone_mb_outage": number(phases["outage"]["range_snapshots_cross_zone_sent_bytes_observed"]) / MB,
        "snapshot_cross_region_mb_outage":
            number(phases["outage"]["range_snapshots_cross_region_sent_bytes_observed"]) / MB,
        "snapshot_mb_recovery": number(phases["recovery"]["range_snapshots_sent_bytes_observed"]) / MB,
        "new_voter_ranges": number(availability["ranges_with_new_voters_during_outage"]),
    }


def throughput_by_second(folder):
    seconds = defaultdict(float)        # every operation type added together
    for row in read_rows(folder / "intervals.csv"):
        seconds[int(float(row["elapsed_s"]))] += float(row["ops_per_sec"])
    return seconds


def one_minute_metrics(outage, control):
    phases = {row["phase"]: row for row in read_rows(outage / "phases.csv")}
    control_phases = {row["phase"]: row for row in read_rows(control / "phases.csv")}
    events = {row["event"]: row for row in read_rows(outage / "events.csv")}
    kill, restart = float(events["kill"]["start_s"]), float(events["start"]["start_s"])
    end = int(float(phases["recovery"]["end_s"]))
    seconds = throughput_by_second(outage)
    target = 0.8 * float(control_phases["recovery"]["sampled_ops_per_sec"])
    recovery_s = next((t - restart for t in range(int(restart) + 1, end - 4)
                       if fmean(seconds.get(x, 0) for x in range(t, t + 5)) >= target), None)
    return {
        "zero_s": sum(1 for t in range(int(kill) + 1, end + 1) if seconds.get(t, 0) == 0),
        "outage_tput_pct": 100 * float(phases["outage"]["sampled_ops_per_sec"])
                           / float(control_phases["outage"]["sampled_ops_per_sec"]),
        "recovery_s": recovery_s,
        "recovery_not_reached": int(recovery_s is None),
    }


def summarize(groups):
    """One row per (config, mix): mean/min/max of each metric; *_not_reached columns are counts."""
    rows = []
    for (config, mix), runs in sorted(groups.items()):
        row = {"config": config, "mix": mix, "repeats": len(runs)}
        for metric in runs[0]:
            values = [run[metric] for run in runs if run[metric] is not None]
            if metric.endswith("_not_reached"):
                row[metric] = sum(values)
                continue
            for name, value in (("mean", fmean), ("min", min), ("max", max)):
                row[f"{metric}_{name}"] = round(value(values), 3) if values else ""
        rows.append(row)
    return rows


def save_and_print(rows, name, columns):
    path = OUTPUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"\n{name}: mean [min-max]")
    print("cfg mix  n " + "".join(f"{label:>20}" for _, label in columns))
    for row in rows:
        cells = "".join((f"{row[m + '_mean']:.0f} [{row[m + '_min']:.0f}-{row[m + '_max']:.0f}]"
                         if row[m + "_mean"] != "" else "-").rjust(20) for m, _ in columns)
        print(f"{row['config']:>3} {row['mix']:>3} {row['repeats']:>2} {cells}")


def main():
    runs = latest_runs()
    long_runs, short_runs = defaultdict(list), defaultdict(list)
    for (minutes, config, mix, repeat, mode), folder in sorted(runs.items()):
        if mode != "outage":
            continue
        if minutes == 10 and (folder / "availability.csv").exists():
            long_runs[config, mix].append(ten_minute_metrics(folder))
        control = runs.get((minutes, config, mix, repeat, "control"))
        if minutes == 1 and control:
            short_runs[config, mix].append(one_minute_metrics(folder, control))

    save_and_print(summarize(long_runs), "zone_failure_10min.csv", [
        ("healthy_probe_fail_pct", "healthy fail %"), ("longest_failure_s", "longest fail s"),
        ("first_success_after_restart_s", "1st ok after rst s"), ("snapshot_mb_outage", "snapshot MB down"),
        ("snapshot_cross_zone_mb_outage", "x-zone MB down"),
        ("snapshot_cross_region_mb_outage", "x-region MB down"), ("snapshot_mb_recovery", "snapshot MB after")])
    save_and_print(summarize(short_runs), "zone_failure_1min.csv", [
        ("zero_s", "zero-ops s"), ("outage_tput_pct", "outage tput %"), ("recovery_s", "recovery s")])


if __name__ == "__main__":
    main()
