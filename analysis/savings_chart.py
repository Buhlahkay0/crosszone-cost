import csv
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import PercentFormatter

ROOT = Path(__file__).resolve().parent.parent
SAVINGS = ROOT / "results" / "analysis" / "savings.csv"
OUTPUT = ROOT / "results" / "figures" / "savings_vs_mix.png"
MIXES = {"A": "A\n50% updates", "B": "B\n5% updates", "C": "C\nread-only"}
CONFIGS = {3: ("Local routing", "#0072B2"), 4: ("Pinned leaseholder", "#D55E00"), 5: ("Follower reads", "#009E73")}
HYPOTHESIS = {"A": 0.30, "C": 0.75}


def load_savings():
    with SAVINGS.open(newline="", encoding="utf-8") as file:
        return {(int(row["config"]), row["mix"]): row for row in csv.DictReader(file)}


def main():
    savings = load_savings()
    fig, ax = plt.subplots(figsize=(8, 5.5), layout="constrained")
    width = 0.25
    for index, (config, (name, color)) in enumerate(CONFIGS.items()):
        points = [(position + (index - 1) * width, float(savings[config, mix]["workload_savings"]))
                  for position, mix in enumerate(MIXES) if (config, mix) in savings]
        positions, values = zip(*points)
        bars = ax.bar(positions, values, width=width, color=color, label=f"{config} {name}")
        ax.bar_label(bars, labels=[f"{value:.0%}" for value in values], padding=3, fontsize=9)
    for position, mix in enumerate(MIXES):
        if mix in HYPOTHESIS:
            ax.hlines(HYPOTHESIS[mix], position - 0.45, position + 0.45,
                      colors="black", linestyles="dashed", linewidth=1)
    ax.set_title("Workload cost savings vs config 2 (three zones, default)")
    ax.set_ylabel("Savings")
    ax.set_xticks(range(len(MIXES)), MIXES.values())
    ax.yaxis.set_major_formatter(PercentFormatter(1))
    ax.set_ylim(0, 1.1)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)
    ax.spines[["top", "right"]].set_visible(False)
    handles, labels = ax.get_legend_handles_labels()
    handles.append(Line2D([], [], color="black", linestyle="dashed", linewidth=1))
    labels.append("Predicted max (hypothesis)")
    fig.legend(handles, labels, loc="outside upper center", ncol=2, frameon=False)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUTPUT, dpi=200)
    plt.close(fig)
    print(f"Saved chart to: {OUTPUT}")


if __name__ == "__main__":
    main()
