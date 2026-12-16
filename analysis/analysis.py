import csv
from pathlib import Path
from statistics import fmean

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results" / "11-25 results"
AWS_RESULTS = ROOT / "results" / "aws"
AWS_GB_TO_LAPTOP_GB = 1e9 / 1024 ** 3
OUTPUT = ROOT / "results" / "analysis"
CONFIG_NAMES = {
    1: "Single zone",
    2: "Three zones",
    3: "Local routing",
    4: "Pinned leaseholder",
    5: "Follower reads",
    6: "Three regions",
}
METRICS = ["raw_per_million", "workload_per_million", "background_share", "background_per_hour",
           "p99_ms", "ops_per_sec"]


def read_rows(path):
    with path.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def total_cost(path):
    for row in read_rows(path):
        if row["category"] == "total" and row["class"] == "all":
            return float(row["estimated_cost_usd"])
    raise ValueError(f"No total cost in {path}")


def load_runs(results=RESULTS, price_scale=1):
    runs = []
    for folder in sorted(results.glob("cfg*")):
        summary = read_rows(folder / "summary.csv")[0]
        if float(summary["duration_s"]) < 300:
            continue
        idle_seconds = float(read_rows(folder / "idle" / "summary.csv")[0]["duration_s"])
        ops = int(summary["ops_total"])
        cost = total_cost(folder / "cost.csv") * price_scale
        background_rate = total_cost(folder / "idle" / "cost.csv") * price_scale / idle_seconds
        background = background_rate * float(summary["metered_s"])
        runs.append({
            "config": int(summary["config"]),
            "mix": summary["mix"],
            "repeat": int(summary["repeat"]),
            "ops_per_sec": float(summary["ops_per_sec"]),
            "p99_ms": float(summary["p99_ms"]),
            "raw_per_million": cost / ops * 1e6,
            "workload_per_million": max(cost - background, 0) / ops * 1e6,
            "background_share": min(background / cost, 1) if cost else 0,
            "background_per_hour": background_rate * 3600,
        })
    return runs


def write_csv(rows, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def summarize(runs):
    groups = {}
    for run in runs:
        groups.setdefault((run["config"], run["mix"]), []).append(run)
    summary = []
    for (config, mix), group in sorted(groups.items()):
        row = {"config": config, "name": CONFIG_NAMES[config], "mix": mix, "repeats": len(group)}
        for metric in METRICS:
            values = [run[metric] for run in group]
            row[f"{metric}_mean"] = fmean(values)
            row[f"{metric}_min"] = min(values)
            row[f"{metric}_max"] = max(values)
        summary.append(row)
    return summary


def spread(row, metric, fmt):
    return f"{row[metric + '_mean']:{fmt}} ({row[metric + '_min']:{fmt}}–{row[metric + '_max']:{fmt}})"


def cost_table(summary):
    return [{
        "Config": f"{row['config']} {row['name']}",
        "Mix": row["mix"],
        "Workload $/M ops": spread(row, "workload_per_million", ".4f"),
        "Background $/hour": spread(row, "background_per_hour", ".3f"),
    } for row in summary]


def latency_table(summary):
    return [{
        "Config": f"{row['config']} {row['name']}",
        "Mix": row["mix"],
        "p99 latency (ms)": spread(row, "p99_ms", ".1f"),
        "Throughput (ops/s)": spread(row, "ops_per_sec", ".0f"),
    } for row in summary]


def savings(summary):
    baseline = {row["mix"]: row for row in summary if row["config"] == 2}
    rows = []
    for row in summary:
        if row["config"] == 2:
            continue
        base = baseline[row["mix"]]
        rows.append({
            "config": row["config"],
            "name": row["name"],
            "mix": row["mix"],
            "raw_savings": 1 - row["raw_per_million_mean"] / base["raw_per_million_mean"],
            "workload_savings": 1 - row["workload_per_million_mean"] / base["workload_per_million_mean"],
        })
    return rows


def compare(laptop, aws, columns):
    base = {(row["config"], row["mix"]): row for row in laptop}
    rows = []
    for row in aws:
        local = base[row["config"], row["mix"]]
        out = {"Config": f"{row['config']} {row['name']}", "Mix": row["mix"]}
        for label, metric, fmt in columns:
            out[f"Laptop {label}"] = spread(local, metric, fmt)
            out[f"AWS {label}"] = spread(row, metric, fmt)
        rows.append(out)
    return rows


def compare_savings(laptop, aws):
    base = {(row["config"], row["mix"]): row for row in savings(laptop)}
    return [{
        "Config": f"{row['config']} {row['name']}",
        "Mix": row["mix"],
        "Laptop savings": f"{base[row['config'], row['mix']]['workload_savings']:.0%}",
        "AWS savings": f"{row['workload_savings']:.0%}",
    } for row in savings(aws)]


def main():
    runs = load_runs()
    write_csv(runs, OUTPUT / "runs.csv")
    summary = summarize(runs)
    write_csv(summary, OUTPUT / "summary.csv")
    write_csv(cost_table(summary), OUTPUT / "cost_table.csv")
    write_csv(latency_table(summary), OUTPUT / "latency_table.csv")
    write_csv(savings(summary), OUTPUT / "savings.csv")
    print(f"Saved {len(runs)} runs and {len(summary)} config/mix summaries to {OUTPUT}")

    aws_runs = load_runs(AWS_RESULTS, AWS_GB_TO_LAPTOP_GB)
    write_csv(aws_runs, OUTPUT / "aws_runs.csv")
    aws_summary = summarize(aws_runs)
    write_csv(aws_summary, OUTPUT / "aws_summary.csv")
    write_csv(compare(summary, aws_summary, [("$/M ops", "workload_per_million", ".4f"),
                                             ("background $/hour", "background_per_hour", ".3f")]),
              OUTPUT / "aws_cost_comparison.csv")
    write_csv(compare(summary, aws_summary, [("p99 (ms)", "p99_ms", ".1f"),
                                             ("ops/s", "ops_per_sec", ".0f")]),
              OUTPUT / "aws_speed_comparison.csv")
    write_csv(compare_savings(summary, aws_summary), OUTPUT / "aws_savings_comparison.csv")
    print(f"Saved {len(aws_runs)} AWS runs and the laptop vs AWS comparison tables to {OUTPUT}")


if __name__ == "__main__":
    main()
