"""Combine cost and latency in vertically aligned panels with a shared legend.

    python3 analysis/charts3.py          # save results/figures/cost_and_latency.png
    python3 analysis/charts3.py --show   # also open the chart window

Cost is above latency, with separate Y-axis units and one configuration X-axis.
Both metrics use the same mean-across-repeats calculations as charts.py and
charts2.py. Saved inputs are only read.
"""
import argparse
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.ticker import StrMethodFormatter

from charts import COLORS, CONFIGURATIONS, ROOT, WORKLOADS, bar_points, load_mean_costs
from charts2 import load_mean_latencies

OUTPUT = ROOT / "results" / "figures" / "cost_and_latency.png"
CONFIGURATION_LABELS = {
    1: "Single zone\nClient connects\nto all nodes",
    2: "Three zones\nClient connects\nto all nodes",
    3: "Three zones\nClient connects\nto local nodes",
    4: "Three zones\nLocal nodes +\npinned leaseholder",
    5: "Three zones\nAll nodes +\nfollower reads",
    6: "Three regions\nClient connects\nto local region",
}
WORKLOAD_LABELS = {
    "A": "YCSB A\n50% reads / 50% updates",
    "B": "YCSB B\n95% reads / 5% updates",
    "C": "YCSB C\n100% reads (read-only)",
}


def create_chart(costs, latencies):
    fig, (cost_axis, latency_axis) = plt.subplots(
        2, 1, figsize=(14, 8), sharex=True, layout="constrained",
        gridspec_kw={"hspace": 0.12},
    )
    width = 0.24
    for index, (mix, color) in enumerate(zip(WORKLOADS, COLORS)):
        label = WORKLOAD_LABELS[mix]
        positions, values = bar_points(costs, mix, index, width)
        cost_bars = cost_axis.bar(positions, values, width=width, color=color, label=label)
        positions, values = bar_points(latencies, mix, index, width)
        latency_bars = latency_axis.bar(positions, values, width=width, color=color)
        cost_axis.bar_label(cost_bars, fmt="%.4f", padding=4, fontsize=9)
        latency_axis.bar_label(latency_bars, fmt="%.1f", padding=4, fontsize=9)

    cost_axis.set_title("Mean workload transfer cost (background removed)", loc="left", fontsize=12, pad=10)
    cost_axis.set_ylabel("Workload USD per\nmillion operations")
    cost_axis.yaxis.set_major_formatter(StrMethodFormatter("${x:.3f}"))
    latency_axis.set_title("Mean p99 transaction latency", loc="left", fontsize=12, pad=10)
    latency_axis.set_ylabel("p99 transaction latency (ms)")
    latency_axis.set_xticks(CONFIGURATIONS, [CONFIGURATION_LABELS[config] for config in CONFIGURATIONS])
    latency_axis.set_xlabel("Configuration", fontweight="bold", labelpad=12)
    cost_axis.tick_params(axis="x", bottom=False)

    for axis in (cost_axis, latency_axis):
        axis.set_ylim(bottom=0)
        axis.margins(y=0.2)
        axis.set_axisbelow(True)
        axis.grid(axis="y", alpha=0.25)
        axis.spines[["top", "right"]].set_visible(False)

    handles, labels = cost_axis.get_legend_handles_labels()
    fig.legend(handles, labels, loc="outside upper center", ncol=3, frameon=False)
    fig.align_ylabels((cost_axis, latency_axis))
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--show", action="store_true", help="also display the chart in a window")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="output image path")
    args = parser.parse_args()
    try:
        fig = create_chart(load_mean_costs(), load_mean_latencies())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(args.output, dpi=200)
    except (OSError, ValueError, KeyError, StopIteration) as error:
        parser.exit(1, f"Could not create combined chart: {error}\n")
    print(f"Saved chart to: {args.output}")
    if args.show:
        plt.show()
    plt.close(fig)


if __name__ == "__main__":
    main()
