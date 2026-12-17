import contextlib
import csv
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cluster import cluster
from run import run
from cost_calc import BYTES_PER_GB


def no_cluster_reads():
    """Fake the readings run_single takes from the cluster besides netagent: lease zones,
    follower reads and CockroachDB's own byte counters (empty, so attribution.csv is empty)."""
    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(run, "lease_zones", return_value="us-east-1a"))
    stack.enter_context(patch.object(run, "follower_reads", return_value=0))
    stack.enter_context(patch.object(run, "read_crdb_counters", return_value={}))
    return stack


class WorkflowTests(unittest.TestCase):
    def test_run_writes_traffic_summary_workload_and_cost_report(self):
        topology = [
            {"name": "roach1", "region": "us-east-1", "zone": "a", "kind": "node"},
            {"name": "client1", "region": "us-east-1", "zone": "b", "kind": "client"},
        ]
        result = subprocess.CompletedProcess([], 0, stdout=(
            "_elapsed___errors_____ops(total)___ops/sec(cum)__avg(ms)__p50(ms)__p95(ms)__p99(ms)_pMax(ms)__result\n"
            "20.0s 0 500000 25000.0 1.0 1.0 2.0 3.0 4.0\n"), stderr="")

        def netagent(member, command):
            peer = "client1" if member == "roach1" else "roach1"
            output = f"out {peer} sql 100 {BYTES_PER_GB}\nin {peer} sql 100 {BYTES_PER_GB}\n"
            return SimpleNamespace(stdout=output if command == "counters" else "")

        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with patch.object(run, "ROOT", Path(directory)), patch.object(run, "RESULTS", Path(directory)), \
                    patch.object(run, "workload", return_value=result), \
                    patch.object(run, "netagent", side_effect=netagent), no_cluster_reads(), \
                    contextlib.redirect_stdout(output):
                run.run_single(2, "A", 1, 10, 20, 0, topology)
            folder = Path(directory) / "cfg2_A_r1"
            self.assertTrue((folder / "workload.log").exists())
            with (folder / "traffic.csv").open(newline="") as file:
                self.assertEqual(len(list(csv.DictReader(file))), 2)
            with (folder / "summary.csv").open(newline="") as file:
                summary = next(csv.DictReader(file))
            self.assertEqual(summary["ops_total"], "500000")
            self.assertEqual(summary["p99_ms"], "3.0")
            with (folder / "cost.csv").open(newline="") as file:
                total = list(csv.DictReader(file))[-1]
            self.assertEqual(float(total["traffic_gb"]), 2)
            self.assertAlmostEqual(float(total["estimated_cost_usd"]), 0.04)
            self.assertAlmostEqual(float(total["cost_per_million_ops_usd"]), 0.08)
            self.assertIn("Cost per million operations: $0.08000000 USD", output.getvalue())

    def test_matrix_saves_costs_for_every_mix_and_repeat(self):
        topology = cluster.members("three-zone")
        traffic = [{"from_region": "us-east-1", "from_zone": "a", "to_region": "us-east-1",
                    "to_zone": "b", "class": "rpc", "bytes": BYTES_PER_GB, "cross_zone": 1}]
        stats = {key: "" for key in run.parse_workload_summary("")}
        stats.update(ops_total="250000", p99_ms="5.0")
        result = subprocess.CompletedProcess([], 0, stdout="workload output", stderr="")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(run, "ROOT", root), patch.object(run, "RESULTS", root), \
                    patch.object(run, "start_cluster", return_value=topology), \
                    patch.object(run, "workload", return_value=result), patch.object(run, "netagent"), \
                    patch.object(run, "collect_traffic", return_value=traffic), \
                    patch.object(run, "parse_workload_summary", return_value=stats), \
                    patch.object(run.cluster, "down") as shutdown, no_cluster_reads(), \
                    patch("sys.argv", ["run.py", "matrix", "--configs", "2", "--mixes", "A", "C", "--repeats", "2",
                                       "--idle", "0"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                run.main()
            expected = {"cfg2_A_r1", "cfg2_A_r2", "cfg2_C_r1", "cfg2_C_r2"}
            self.assertEqual({file.parent.name for file in root.glob("*/cost.csv")}, expected)
            for name in expected:
                with (root / name / "cost.csv").open(newline="") as file:
                    total = list(csv.DictReader(file))[-1]
                self.assertEqual(total["operations"], "250000")
                self.assertAlmostEqual(float(total["estimated_cost_usd"]), 0.02)
                self.assertAlmostEqual(float(total["cost_per_million_ops_usd"]), 0.08)
            shutdown.assert_called_once_with(quiet=True)

    def test_run_with_zero_or_missing_operations_still_saves_costs(self):
        topology = cluster.members("single-zone")
        result = subprocess.CompletedProcess([], 0, stdout="workload output", stderr="")
        for operations in ("0", ""):
            with self.subTest(operations=operations), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                stats = {key: "" for key in run.parse_workload_summary("")}
                stats["ops_total"] = operations
                with patch.object(run, "ROOT", root), patch.object(run, "RESULTS", root), \
                        patch.object(run, "workload", return_value=result), patch.object(run, "netagent"), \
                        patch.object(run, "collect_traffic", return_value=[]), \
                        patch.object(run, "parse_workload_summary", return_value=stats), no_cluster_reads(), \
                        contextlib.redirect_stdout(io.StringIO()):
                    run.run_single(1, "A", 1, 10, 20, 0, topology)
                with (root / "cfg1_A_r1" / "cost.csv").open(newline="") as file:
                    total = list(csv.DictReader(file))[-1]
                self.assertEqual(float(total["traffic_gb"]), 0)
                self.assertEqual(total["operations"], operations)
                self.assertEqual(total["cost_per_million_ops_usd"], "")


if __name__ == "__main__":
    unittest.main()
