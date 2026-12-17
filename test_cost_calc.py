import contextlib
import csv
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cost_calc


def transfer(source_region, source_zone, destination_region, destination_zone, gb, traffic_class="rpc"):
    return {"from_region": source_region, "from_zone": source_zone,
            "to_region": destination_region, "to_zone": destination_zone,
            "class": traffic_class, "bytes": gb * cost_calc.BYTES_PER_GB}


def location(totals, kind, field):
    """Add up one location's totals over every traffic class."""
    return sum(values[field] for (k, _), values in totals.items() if k == kind)


class CostCalculationTests(unittest.TestCase):
    def test_transfer_categories_and_reverse_direction(self):
        rows = [
            transfer("us-east-1", "a", "us-east-1", "a", 10),
            transfer("us-east-1", "a", "us-east-1", "b", 2),
            transfer("us-east-1", "b", "us-east-1", "a", 3),
        ]
        for source, destination in cost_calc.INTER_REGION_RATES:
            rows.append(transfer(source, "a", destination, "a", 1))
        totals = cost_calc.calculate_cost(rows)
        self.assertEqual(location(totals, "same_zone", "cost_usd"), 0)
        self.assertAlmostEqual(location(totals, "cross_zone", "cost_usd"), 0.10)
        self.assertAlmostEqual(location(totals, "cross_region", "cost_usd"), 0.12)
        self.assertEqual(sum(item["bytes"] for item in totals.values()), 21 * cost_calc.BYTES_PER_GB)

    def test_live_counters_count_outbound_once_for_all_classes(self):
        topology = [
            {"name": "roach1", "region": "us-east-1", "zone": "a"},
            {"name": "client1", "region": "us-east-1", "zone": "b"},
        ]
        gb = cost_calc.BYTES_PER_GB
        outputs = [
            SimpleNamespace(stdout=f"out client1 sql 1 {gb}\nout client1 rpc 1 {gb}\nin client1 other 1 {gb}\n"),
            SimpleNamespace(stdout=f"in roach1 sql 1 {gb}\nin roach1 rpc 1 {gb}\nout roach1 other 1 {gb}\n"),
        ]
        with patch("cost_calc.subprocess.run", side_effect=outputs) as run:
            totals = cost_calc.calculate_cost(cost_calc.live_traffic(topology))
        self.assertEqual(location(totals, "cross_zone", "bytes"), 3 * gb)
        self.assertAlmostEqual(location(totals, "cross_zone", "cost_usd"), 0.06)
        self.assertEqual(run.call_args_list[0].args[0],
                         ["docker", "exec", "crosszone-net-roach1-1", "netagent", "counters"])

    def test_saved_csv_uses_original_topology_and_prints_totals(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            traffic = Path(folder) / "traffic.csv"
            traffic.write_text("from_region,from_zone,to_region,to_zone,class,bytes\n"
                               f"us-east-1,a,eu-west-1,b,rpc,{cost_calc.BYTES_PER_GB}\n")
            output = io.StringIO()
            with patch("sys.argv", ["cost_calc.py", str(traffic)]), \
                    patch("cost_calc.read_topology", side_effect=AssertionError("must use saved topology")), \
                    contextlib.redirect_stdout(output):
                cost_calc.main()
            with (Path(folder) / "cost.csv").open(newline="") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), 16)  # 4 categories x 4 classes
            self.assertEqual((rows[-1]["category"], rows[-1]["class"]), ("total", "all"))
            self.assertEqual(float(rows[-1]["traffic_gb"]), 1.0)
            self.assertEqual(float(rows[-1]["estimated_cost_usd"]), 0.02)
            self.assertEqual(rows[-1]["cost_per_million_ops_usd"], "")
        self.assertIn("Total traffic: 1.000000 GB", output.getvalue())
        self.assertIn("Estimated AWS cost (data transfer only): $0.02000000 USD", output.getvalue())
        self.assertIn("Cost per million operations: N/A", output.getvalue())

    def test_summary_operation_count_and_cli_override(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as folder:
            traffic = Path(folder) / "traffic.csv"
            traffic.write_text("from_region,from_zone,to_region,to_zone,class,bytes\n"
                               f"us-east-1,a,us-east-1,b,rpc,{cost_calc.BYTES_PER_GB}\n")
            (Path(folder) / "summary.csv").write_text("run_id,ops_total\nexample,250000\n")
            output_path = Path(folder) / "reports" / "costs.csv"
            for options, expected_operations, expected_cost in [
                ([], 250000, 0.08), (["--ops", "500000"], 500000, 0.04),
                (["--ops", "0"], 0, None),
            ]:
                with self.subTest(options=options):
                    output = io.StringIO()
                    with patch("sys.argv", ["cost_calc.py", str(traffic), "--output", str(output_path), *options]), \
                            contextlib.redirect_stdout(output):
                        cost_calc.main()
                    with output_path.open(newline="") as file:
                        total = list(csv.DictReader(file))[-1]
                    self.assertEqual(int(total["operations"]), expected_operations)
                    if expected_cost is None:
                        self.assertEqual(total["cost_per_million_ops_usd"], "")
                    else:
                        self.assertAlmostEqual(float(total["cost_per_million_ops_usd"]), expected_cost)
                        self.assertIn(f"Cost per million operations: ${expected_cost:.8f} USD", output.getvalue())

    def test_cost_summary_normalization_and_invalid_operation_count(self):
        totals = cost_calc.calculate_cost([
            transfer("us-east-1", "a", "us-east-1", "b", 2),
            transfer("us-east-1", "a", "eu-west-1", "b", 3),
        ])
        rows = {(row["category"], row["class"]): row for row in cost_calc.cost_summary(totals, 200000)}
        self.assertAlmostEqual(rows["cross_zone", "all"]["cost_per_million_ops_usd"], 0.2)
        self.assertAlmostEqual(rows["cross_region", "all"]["cost_per_million_ops_usd"], 0.3)
        self.assertAlmostEqual(rows["total", "all"]["cost_per_million_ops_usd"], 0.5)
        with self.assertRaisesRegex(ValueError, "nonnegative"):
            cost_calc.cost_summary(totals, -1)

    def test_invalid_bytes_and_unknown_region_fail(self):
        with self.assertRaisesRegex(ValueError, "nonnegative"):
            cost_calc.calculate_cost([transfer("us-east-1", "a", "us-east-1", "b", -1)])
        with self.assertRaisesRegex(ValueError, "No AWS transfer rate"):
            cost_calc.calculate_cost([transfer("us-east-1", "a", "ap-south-1", "b", 1)])
        self.assertEqual(location(cost_calc.calculate_cost([]), "same_zone", "bytes"), 0)


if __name__ == "__main__":
    unittest.main()
