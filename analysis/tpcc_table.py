"""TPC-C cost tables, made the same way as the YCSB ones in analysis.py.

    python3 analysis/tpcc_table.py

Reads results/12-13 tpcc results/ and writes the same tables as analysis.py
(background removed) to results/analysis/tpcc/. An "operation" is a whole TPC-C
transaction, so compare savings %, not $ amounts, with YCSB.
"""
from analysis import OUTPUT, ROOT, cost_table, latency_table, load_runs, savings, summarize, write_csv

RESULTS = ROOT / "results" / "12-13 tpcc results"
TPCC_OUTPUT = OUTPUT / "tpcc"


def main():
    runs = load_runs(RESULTS)
    summary = summarize(runs)
    write_csv(runs, TPCC_OUTPUT / "runs.csv")
    write_csv(summary, TPCC_OUTPUT / "summary.csv")
    write_csv(cost_table(summary), TPCC_OUTPUT / "cost_table.csv")
    write_csv(latency_table(summary), TPCC_OUTPUT / "latency_table.csv")
    write_csv(savings(summary), TPCC_OUTPUT / "savings.csv")

    cost = {row["config"]: row["workload_per_million_mean"] for row in summary}
    print(f"Saved {len(runs)} runs and {len(summary)} config summaries to {TPCC_OUTPUT}")
    print(f"Raft share (config 4 / config 2): {cost[4] / cost[2]:.0%}")


if __name__ == "__main__":
    main()
