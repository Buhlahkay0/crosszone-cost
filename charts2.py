"""Plot mean transaction latency by configuration and YCSB workload.

    python3 charts2.py          # save results/figures/transaction_latency.png
    python3 charts2.py --show   # also open the chart window

Each bar averages the avg_ms values in the saved summary.csv files for one
configuration and workload. Input files are only read.
"""
import argparse
import csv
import math
from pathlib import Path
from statistics import fmean

import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results" / "raw"
OUTPUT = ROOT / "results" / "figures" / "transaction_latency.png"
CONFIGURATIONS = (1, 2, 3)
WORKLOADS = ("A", "B", "C")
COLORS = ("#0072B2", "#D55E00", "#009E73")


def load_mean_latencies(results=RESULTS):
    groups = {(config, mix): [] for config in CONFIGURATIONS for mix in WORKLOADS}
    for report in sorted(Path(results).rglob("summary.csv")):
        with report.open(newline="", encoding="utf-8-sig") as file:
            summary = next(csv.DictReader(file))
        key = (int(summary["config"]), summary["mix"])
        if key not in groups:
            continue
        if not summary["avg_ms"]:
            raise ValueError(f"Missing average transaction latency in {report}")
        value = float(summary["avg_ms"])
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid average transaction latency in {report}")
        groups[key].append(value)
    missing = [f"configuration {config}, YCSB {mix}" for (config, mix), values in groups.items() if not values]
    if missing:
        raise ValueError("No saved latency data for: " + "; ".join(missing))
    return {key: fmean(values) for key, values in groups.items()}


def create_chart(means):
    fig, ax = plt.subplots(figsize=(9, 5.5), layout="constrained")
    width = 0.24
    for index, (mix, color) in enumerate(zip(WORKLOADS, COLORS)):
        positions = [config + (index - 1) * width for config in CONFIGURATIONS]
        values = [means[config, mix] for config in CONFIGURATIONS]
        label = f"YCSB {mix}" + (" (read-only)" if mix == "C" else "")
        bars = ax.bar(positions, values, width=width, color=color, label=label)
        ax.bar_label(bars, fmt="%.2f", padding=4, fontsize=9)

    ax.set_xticks(CONFIGURATIONS, [str(config) for config in CONFIGURATIONS])
    ax.set_xlabel("Configuration")
    ax.set_ylabel("Transaction latency (ms)")
    ax.set_title("Mean transaction latency by configuration", pad=40)
    ax.set_ylim(bottom=0)
    ax.margins(y=0.18)
    ax.set_axisbelow(True)
    ax.grid(axis="y", alpha=0.25)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(frameon=False, loc="lower center", bbox_to_anchor=(0.5, 1.01), ncol=3)
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--show", action="store_true", help="also display the chart in a window")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="output image path")
    args = parser.parse_args()
    try:
        fig = create_chart(load_mean_latencies())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(args.output, dpi=200)
    except (OSError, ValueError, KeyError, StopIteration) as error:
        parser.exit(1, f"Could not create latency chart: {error}\n")
    print(f"Saved chart to: {args.output}")
    if args.show:
        plt.show()
    plt.close(fig)


if __name__ == "__main__":
    main()
