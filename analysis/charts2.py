"""Plot mean p99 transaction latency by configuration and YCSB workload.

    python3 analysis/charts2.py          # save results/figures/transaction_latency.png
    python3 analysis/charts2.py --show   # also open the chart window

Each bar averages the p99_ms values in the saved summary.csv files for one
configuration and workload. Input files are only read.
"""
import argparse
import csv
import math
from pathlib import Path
from statistics import fmean

import matplotlib.pyplot as plt

from charts import COLORS, CONFIGURATIONS, RESULTS, ROOT, WORKLOADS, bar_points

OUTPUT = ROOT / "results" / "figures" / "transaction_latency.png"


def load_mean_latencies(results=RESULTS):
    groups = {}
    for report in sorted(Path(results).glob("*/summary.csv")):
        with report.open(newline="", encoding="utf-8-sig") as file:
            summary = next(csv.DictReader(file))
        key = (int(summary["config"]), summary["mix"])
        if not summary["p99_ms"]:
            raise ValueError(f"Missing p99 transaction latency in {report}")
        value = float(summary["p99_ms"])
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid p99 transaction latency in {report}")
        groups.setdefault(key, []).append(value)
    if not groups:
        raise ValueError(f"No saved latency data in {results}")
    return {key: fmean(values) for key, values in groups.items()}


def create_chart(means):
    fig, ax = plt.subplots(figsize=(12, 5.5), layout="constrained")
    width = 0.24
    for index, (mix, color) in enumerate(zip(WORKLOADS, COLORS)):
        positions, values = bar_points(means, mix, index, width)
        label = f"YCSB {mix}" + (" (read-only)" if mix == "C" else "")
        bars = ax.bar(positions, values, width=width, color=color, label=label)
        ax.bar_label(bars, fmt="%.1f", padding=4, fontsize=9)

    ax.set_xticks(CONFIGURATIONS, [str(config) for config in CONFIGURATIONS])
    ax.set_xlabel("Configuration")
    ax.set_ylabel("p99 transaction latency (ms)")
    ax.set_title("Mean p99 transaction latency by configuration", pad=40)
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
