import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results" / "11-25 results"
OUTPUT = ROOT / "results" / "analysis"


def read_rows(path):
    with path.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def total_cost(path):
    for row in read_rows(path):
        if row["category"] == "total" and row["class"] == "all":
            return float(row["estimated_cost_usd"])
    raise ValueError(f"No total cost in {path}")


def load_runs(results=RESULTS):
    runs = []
    for folder in sorted(results.glob("cfg*")):
        summary = read_rows(folder / "summary.csv")[0]
        idle_seconds = float(read_rows(folder / "idle" / "summary.csv")[0]["duration_s"])
        ops = int(summary["ops_total"])
        cost = total_cost(folder / "cost.csv")
        background = total_cost(folder / "idle" / "cost.csv") / idle_seconds * float(summary["metered_s"])
        runs.append({
            "config": int(summary["config"]),
            "mix": summary["mix"],
            "repeat": int(summary["repeat"]),
            "ops_per_sec": float(summary["ops_per_sec"]),
            "p99_ms": float(summary["p99_ms"]),
            "raw_per_million": cost / ops * 1e6,
            "workload_per_million": max(cost - background, 0) / ops * 1e6,
            "background_share": min(background / cost, 1) if cost else 0,
        })
    return runs


def write_csv(rows, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    runs = load_runs()
    write_csv(runs, OUTPUT / "runs.csv")
    print(f"Saved {len(runs)} runs to {OUTPUT / 'runs.csv'}")


if __name__ == "__main__":
    main()
