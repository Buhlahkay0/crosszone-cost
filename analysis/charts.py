"""Plot mean estimated transfer cost per million operations across saved runs.

    python3 analysis/charts.py          # save results/figures/cost_per_million_operations.png
    python3 analysis/charts.py --show   # also open the chart window

Each bar is the arithmetic mean of the per-run costs for one configuration and
YCSB workload. Input traffic, summary, and cost files are only read.
"""
import argparse
import csv
import math
from pathlib import Path
from statistics import fmean

import matplotlib.pyplot as plt
from matplotlib.ticker import StrMethodFormatter

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results" / "11-25 results"
OUTPUT = ROOT / "results" / "figures" / "cost_per_million_operations.png"
CONFIGURATIONS = (1, 2, 3, 4, 5, 6)
WORKLOADS = ("A", "B", "C")
COLORS = ("#0072B2", "#D55E00", "#009E73")


def load_mean_costs(results=RESULTS):
    groups = {}
    for report in sorted(Path(results).glob("*/cost.csv")):
        with report.with_name("summary.csv").open(newline="", encoding="utf-8-sig") as file:
            summary = next(csv.DictReader(file))
        key = (int(summary["config"]), summary["mix"])
        with report.open(newline="", encoding="utf-8-sig") as file:
            total = next((row for row in csv.DictReader(file)
                          if row["category"] == "total" and row["class"] == "all"), None)
        if total is None or not total["cost_per_million_ops_usd"]:
            raise ValueError(f"Missing total cost per million operations in {report}")
        value = float(total["cost_per_million_ops_usd"])
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"Invalid cost per million operations in {report}")
        groups.setdefault(key, []).append(value)
    if not groups:
        raise ValueError(f"No saved costs in {results}")
    return {key: fmean(values) for key, values in groups.items()}


def bar_points(means, mix, index, width):
    points = [(config + (index - 1) * width, means[config, mix])
              for config in CONFIGURATIONS if (config, mix) in means]
    return zip(*points)


def create_chart(means):
    fig, ax = plt.subplots(figsize=(12, 5.5), layout="constrained")
    width = 0.24
    for index, (mix, color) in enumerate(zip(WORKLOADS, COLORS)):
        positions, values = bar_points(means, mix, index, width)
        label = f"YCSB {mix}" + (" (read-only)" if mix == "C" else "")
        bars = ax.bar(positions, values, width=width, color=color, label=label)
        ax.bar_label(bars, fmt="%.4f", padding=4, fontsize=9)

    ax.set_xticks(CONFIGURATIONS, [str(config) for config in CONFIGURATIONS])
    ax.set_xlabel("Configuration")
    ax.set_ylabel("Estimated USD per million operations")
    ax.set_title("Mean estimated transfer cost by configuration", pad=16)
    ax.yaxis.set_major_formatter(StrMethodFormatter("${x:.3f}"))
    ax.set_ylim(bottom=0)
    ax.margins(y=0.18)
    ax.set_axisbelow(True)
    ax.grid(axis="y", alpha=0.25)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(frameon=False, loc="upper left")
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--show", action="store_true", help="also display the chart in a window")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="output image path")
    args = parser.parse_args()
    try:
        fig = create_chart(load_mean_costs())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(args.output, dpi=200)
    except (OSError, ValueError, KeyError, StopIteration) as error:
        parser.exit(1, f"Could not create cost chart: {error}\n")
    print(f"Saved chart to: {args.output}")
    if args.show:
        plt.show()
    plt.close(fig)


if __name__ == "__main__":
    main()

