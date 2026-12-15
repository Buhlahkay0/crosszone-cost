"""Offline tests; no AWS account or Docker required."""
import importlib.util
import pathlib
import unittest
import zipfile

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('aws_runner', HERE / 'aws_runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.hosts = {
            role: {'private_ip': ip, 'zone': runner.ZONES[role]}
            for role, ip in zip(runner.ROLES, ('10.0.1.10', '10.0.2.10', '10.0.3.10', '10.0.1.20'))
        }

    def test_gateway_lists(self):
        all_nodes = runner.urls(2, self.hosts)
        local = runner.urls(3, self.hosts)
        self.assertEqual(len(all_nodes), 9)
        self.assertEqual(len(local), 3)
        self.assertTrue(all('10.0.1.10:' in s for s in local))
        self.assertIn('10.0.3.10:26259', all_nodes[-1])

    def test_host_peers(self):
        self.assertEqual(len(runner.host_peers(self.hosts, 'a')), 2)
        self.assertEqual(len(runner.host_peers(self.hosts, 'client')), 2)
        self.assertEqual(len(runner.host_peers(self.hosts, 'b')), 3)
        self.assertEqual(len(runner.host_peers(self.hosts, 'c')), 3)

    def test_traffic_and_cost(self):
        meters = {
            role: [{'dest': peer, 'packets': 1, 'bytes': 100_000_000}
                   for peer in runner.host_peers(self.hosts, role)]
            for role in runner.ROLES
        }
        rows = runner.traffic_rows(self.hosts, meters, 'cfg2_A_r1')
        self.assertEqual(len(rows), 10)
        self.assertTrue(all(r['cross_zone'] for r in rows))
        cost = runner.cost_rows(rows, 100_000)
        total = next(r for r in cost if r['category']=='total' and r['class']=='all')
        self.assertEqual(total['traffic_bytes'], 1_000_000_000)
        self.assertAlmostEqual(total['estimated_cost_usd'], .02)
        self.assertAlmostEqual(total['cost_per_million_ops_usd'], .2)
        self.assertEqual(total['traffic_gb'], 1.)

    def test_real_ycsb_parser(self):
        # Representative output format from uploaded crosszone-cost project.
        sample = ('_elapsed___errors_____ops(total)___ops/sec(cum)__avg(ms)__p50(ms)__p95(ms)__p99(ms)_pMax(ms)__result\n'
                  '  300.0s        0         280148          933.8      8.6      5.5     21.0     48.2   4563.4\n')
        stats = runner.parse_workload_summary(sample)
        self.assertEqual(stats['ops_total'], '280148')
        self.assertEqual(stats['p99_ms'], '48.2')
        self.assertEqual(stats['avg_ms'], '8.6')

    def test_no_summary_fails(self):
        with self.assertRaises(ValueError):
            runner.parse_workload_summary('benchmark crashed')

    def test_bad_traffic_fails(self):
        with self.assertRaises(ValueError):
            runner.traffic_rows(self.hosts, {'a': [{'dest': '10.0.1.20', 'bytes': 100, 'packets': 1}]}, 'x')


if __name__ == '__main__':
    unittest.main()
