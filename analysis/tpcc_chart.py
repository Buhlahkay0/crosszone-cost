"""TPC-C cost savings vs config 2, in the same style as savings_chart.py.

    python3 analysis/tpcc_chart.py      # save results/figures/tpcc/savings.png

Reads results/analysis/tpcc/savings.csv, so run analysis/tpcc_table.py first.
Bars are workload-only savings (background removed), mean of 3 runs.
A negative bar means that config cost more than config 2.
"""
import csv
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter

ROOT = Path(__file__).resolve().parent.parent
SAVINGS = ROOT / "results" / "analysis" / "tpcc" / "savings.csv"
OUTPUT = ROOT / "results" / "figures" / "tpcc" / "savings.png"
# Same colors as savings_chart.py for configs 3 and 4.
CONFIGS = {3: ("Local routing", "#0072B2"), 4: ("Pinned leaseholder", "#D55E00"),
           6: ("Three regions", "#8C8C8C")}


def main():
    with SAVINGS.open(newline="", encoding="utf-8") as file:
        savings = {int(row["config"]): float(row["workload_savings"]) for row in csv.DictReader(file)}
    fig, ax = plt.subplots(figsize=(6.5, 4.5), layout="constrained")
    labels = [f"{config} {name}" for config, (name, _) in CONFIGS.items()]
    values = [savings[config] for config in CONFIGS]
    bars = ax.bar(labels, values, width=0.5, color=[color for _, color in CONFIGS.values()])
    ax.bar_label(bars, labels=[f"{value:.0%}" for value in values], padding=3, fontsize=9)
    ax.axhline(0, color="black", linewidth=0.8)
    ax.set_title("TPC-C workload cost savings vs config 2 (three zones, default)")
    ax.set_ylabel("Savings (negative = costs more)")
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.set_ylim(-0.3, 0.7)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUTPUT, dpi=200)
    plt.close(fig)
    print(f"Saved chart to: {OUTPUT}")


if __name__ == "__main__":
    main()
