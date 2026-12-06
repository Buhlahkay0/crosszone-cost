"""Plot mean estimated transfer cost per million operations across saved runs.

    python3 analysis/charts.py          # save results/figures/cost_per_million_operations.png
    python3 analysis/charts.py --show   # also open the chart window

Each bar is the mean workload-only cost (background traffic removed) for one
configuration and YCSB workload, read from results/analysis/summary.csv.
Run analysis/analysis.py first.
"""
import argparse
import csv
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.ticker import StrMethodFormatter

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results" / "11-25 results"
SUMMARY = ROOT / "results" / "analysis" / "summary.csv"
OUTPUT = ROOT / "results" / "figures" / "cost_per_million_operations.png"
CONFIGURATIONS = (1, 2, 3, 4, 5, 6)
WORKLOADS = ("A", "B", "C")
COLORS = ("#0072B2", "#D55E00", "#009E73")


def load_mean_costs(summary=SUMMARY):
    with Path(summary).open(newline="", encoding="utf-8") as file:
        return {(int(row["config"]), row["mix"]): float(row["workload_per_million_mean"])
                for row in csv.DictReader(file)}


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
    ax.set_ylabel("Workload USD per million operations")
    ax.set_title("Mean workload transfer cost by configuration (background removed)", pad=16)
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

