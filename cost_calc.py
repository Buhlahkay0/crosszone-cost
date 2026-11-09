"""Estimate EC2 data-transfer costs from live netagents or a run's traffic.csv.

    # Saved run: reads ops_total from summary.csv and writes cost.csv beside traffic.csv.
    python cost_calc.py results/raw/cfg2_A_r1/traffic.csv
    # Live counters: supply the operation count for the same measurement interval.
    python cost_calc.py --ops 1000000
    # Override the operation count and output file.
    python cost_calc.py results/raw/cfg2_A_r1/traffic.csv --ops 500000 --output costs.csv

Live mode reads cluster/out/topology.txt and each netagent's counters. CSV mode
uses the saved regions/zones, since the current topology may belong to a later run.
Only outbound counters count toward traffic; inbound counters duplicate them.
Cost per million operations = estimated transfer cost / operations * 1,000,000.

Costs are split two ways: by where the bytes went (same zone, cross-zone,
cross-region) and by traffic class (sql = app <-> database, rpc = database <->
database, other). Rows with class "all" add up every class.
rows with category "total" add up every location.
"""
import argparse
import csv
import subprocess
from pathlib import Path

from cluster.cluster import TOPOLOGY_FILE, container, read_topology

BYTES_PER_GB = 1024 ** 3
# Standard EC2 private-IP data transfer, USD per GB:
# https://aws.amazon.com/ec2/pricing/on-demand/#Data_Transfer
# https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/index.json
CROSS_ZONE_RATE = 0.01 + 0.01  # Sender's outbound + receiver's inbound charge.
# Inter-region inbound is free; each direction has its own outbound rate.
# Limit the table to the region pairs used by cluster.PRESETS.
# Verified against the AWS price list published 2026-09-16.
INTER_REGION_RATES = {
    ("us-east-1", "us-west-2"): 0.02,
    ("us-east-1", "eu-west-1"): 0.02,
    ("us-west-2", "us-east-1"): 0.02,
    ("us-west-2", "eu-west-1"): 0.02,
    ("eu-west-1", "us-east-1"): 0.02,
    ("eu-west-1", "us-west-2"): 0.02,
}

LOCATIONS = ("same_zone", "cross_zone", "cross_region")
CLASSES = ("sql", "rpc", "other")  # The labels netagent.sh puts on its counters.


def live_traffic(topology):
    """Read the dir/peer/class/packets/bytes format emitted by netagent.sh."""
    by_name = {member["name"]: member for member in topology}
    for member in topology:
        output = subprocess.run(
            ["docker", "exec", container(f"net-{member['name']}"), "netagent", "counters"],
            capture_output=True, text=True, check=True,
        ).stdout
        for line in output.splitlines():
            if not line.strip():
                continue
            direction, peer, traffic_class, packets, byte_count = line.split()
            if direction == "in":
                continue
            if direction != "out":
                raise ValueError(f"Unknown counter direction: {direction}")
            if peer not in by_name:
                raise ValueError(f"Unknown peer in {member['name']} counters: {peer}")
            other = by_name[peer]
            yield {
                "from_region": member["region"], "from_zone": member["zone"],
                "to_region": other["region"], "to_zone": other["zone"],
                "class": traffic_class,
                "bytes": byte_count,
            }


def calculate_cost(traffic):
    """Aggregate each directed transfer once and apply its endpoint charges.
    Totals are kept per (location, class) pair, e.g. ("cross_zone", "rpc")."""
    totals = {(kind, traffic_class): {"bytes": 0, "cost_usd": 0.0}
              for kind in LOCATIONS for traffic_class in CLASSES}
    for row in traffic:
        byte_count = int(row["bytes"])
        if byte_count < 0:
            raise ValueError("Traffic bytes must be nonnegative")
        if byte_count == 0:
            continue
        traffic_class = row["class"]
        if traffic_class not in CLASSES:
            raise ValueError(f"Unknown traffic class: {traffic_class}")
        source, destination = row["from_region"], row["to_region"]
        if source != destination:
            kind = "cross_region"
            try:
                rate = INTER_REGION_RATES[source, destination]
            except KeyError:
                raise ValueError(f"No AWS transfer rate for {source} -> {destination}") from None
        elif row["from_zone"] != row["to_zone"]:
            kind, rate = "cross_zone", CROSS_ZONE_RATE
        else:
            kind, rate = "same_zone", 0.0
        totals[kind, traffic_class]["bytes"] += byte_count
        totals[kind, traffic_class]["cost_usd"] += byte_count / BYTES_PER_GB * rate
    return totals


def cost_summary(totals, operations=None):
    """Build the rows shared by console and CSV output: one row per (category, class).
    category "total" adds up the locations; class "all" adds up the classes."""
    if operations is not None and operations < 0:
        raise ValueError("Operation count must be nonnegative")
    rows = []
    for kind in (*LOCATIONS, "total"):
        for traffic_class in (*CLASSES, "all"):
            matching = [values for (k, c), values in totals.items()
                        if (kind == "total" or k == kind) and (traffic_class == "all" or c == traffic_class)]
            byte_count = sum(values["bytes"] for values in matching)
            cost = sum(values["cost_usd"] for values in matching)
            rows.append({
                "category": kind,
                "class": traffic_class,
                "traffic_bytes": byte_count,
                "traffic_gb": byte_count / BYTES_PER_GB,
                "estimated_cost_usd": cost,
                "operations": operations,
                "cost_per_million_ops_usd": cost / operations * 1_000_000 if operations else None,
            })
    return rows


def print_totals(rows):
    print("Traffic counted once per transfer (1 GB = 1,073,741,824 bytes)")
    labels = {"same_zone": "Same zone", "cross_zone": "Cross-zone, same region",
              "cross_region": "Cross-region"}
    by_key = {(row["category"], row["class"]): row for row in rows}
    for kind in LOCATIONS:
        row = by_key[kind, "all"]
        print(f"{labels[kind]}: {row['traffic_gb']:,.6f} GB | ${row['estimated_cost_usd']:,.8f}")
    total = by_key["total", "all"]
    print(f"Total traffic: {total['traffic_gb']:,.6f} GB")
    print(f"Estimated AWS cost (data transfer only): ${total['estimated_cost_usd']:,.8f} USD")
    print("  by class: " + " | ".join(
        f"{c} ${by_key['total', c]['estimated_cost_usd']:,.8f}" for c in CLASSES))
    operations = total["operations"]
    print(f"Operations: {operations:,}" if operations is not None else "Operations: N/A")
    per_million = total["cost_per_million_ops_usd"]
    if per_million is None:
        print("Cost per million operations: N/A (requires a positive operation count)")
    else:
        print(f"Cost per million operations: ${per_million:,.8f} USD")
        print("  by class: " + " | ".join(
            f"{c} ${by_key['total', c]['cost_per_million_ops_usd']:,.8f}" for c in CLASSES))


def save_costs(rows, output):
    """Save a cost report for either the run script or this command."""
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("traffic", nargs="?", type=Path,
                        help="saved traffic.csv; omit to read live netagent counters")
    parser.add_argument("--ops", type=int,
                        help="operation count; overrides ops_total from the run's summary.csv")
    parser.add_argument("--output", type=Path,
                        help="output CSV (default: cost.csv beside traffic.csv, or in the current directory for live mode)")
    args = parser.parse_args()
    try:
        operations = args.ops
        if operations is not None and operations < 0:
            raise ValueError("Operation count must be nonnegative")
        output = args.output or (args.traffic.with_name("cost.csv") if args.traffic else Path("cost.csv"))
        if args.traffic:
            summary = args.traffic.with_name("summary.csv")
            if output.resolve() in {args.traffic.resolve(), summary.resolve()}:
                raise ValueError("Output CSV must differ from the traffic and summary input files")
            if operations is None and summary.exists():
                with summary.open(newline="", encoding="utf-8-sig") as file:
                    stats = next(csv.DictReader(file), {})
                    raw_operations = stats.get("ops_total")
                    operations = int(raw_operations) if raw_operations else None
        if args.traffic:
            with args.traffic.open(newline="", encoding="utf-8-sig") as file:
                reader = csv.DictReader(file)
                required = {"from_region", "from_zone", "to_region", "to_zone", "class", "bytes"}
                if not required.issubset(reader.fieldnames or []):
                    raise ValueError(f"Traffic CSV requires columns: {', '.join(sorted(required))}")
                totals = calculate_cost(reader)
        else:
            if not TOPOLOGY_FILE.exists():
                raise ValueError(f"Topology not found: {TOPOLOGY_FILE}. Start the cluster or pass a saved traffic.csv.")
            totals = calculate_cost(live_traffic(read_topology()))
        rows = cost_summary(totals, operations)
        save_costs(rows, output)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Could not read netagent counters: {error.stderr.strip()}\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print_totals(rows)
    print(f"Saved costs to: {output}")


if __name__ == "__main__":
    main()

