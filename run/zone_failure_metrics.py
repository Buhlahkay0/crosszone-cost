"""Collect SQL availability and replica repair measurements for a zone-failure case."""
import csv
import io
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from statistics import fmean
from threading import Event, Thread

from run import CLIENT, CONFIGS, cluster, db_url, node_vars, target_nodes, write_csv


COUNTERS = ('range_snapshots_rebalancing_sent_bytes', 'range_snapshots_recovery_sent_bytes',
            'range_snapshots_sent_bytes', 'range_snapshots_cross_zone_sent_bytes',
            'range_snapshots_cross_region_sent_bytes')
GAUGES = ('ranges_underreplicated', 'ranges_unavailable')
PLACEMENT = ('SELECT range_id, voting_replicas, replica_localities '
             'FROM [SHOW RANGES FROM TABLE ycsb.public.usertable] ORDER BY range_id')


def query(container, url, statement, timeout):
    return subprocess.run(['docker', 'exec', cluster.container(container), './cockroach', 'sql',
                           '--url', url, '--format=csv', '-e', statement],
                          text=True, capture_output=True, check=True, timeout=timeout)


def sample_store(node, origin):
    started = time.monotonic() - origin
    metrics = dict.fromkeys((*GAUGES, *COUNTERS))
    error = ''
    try:
        for line in node_vars(node, timeout=3).splitlines():
            if line.startswith('#') or not line.strip():
                continue
            name, value, *_ = line.split()
            name = name.split('{', 1)[0]
            if name in metrics:
                metrics[name] = (metrics[name] or 0) + int(float(value))
        missing = [name for name, value in metrics.items() if value is None]
        if missing:
            error = 'Missing metrics: ' + ', '.join(missing)
    except (subprocess.SubprocessError, ValueError) as exc:
        error = str(exc)
    return {'node': node, 'start_s': round(started, 3),
            'end_s': round(time.monotonic() - origin, 3), 'error': error, **metrics}


def phase_at(elapsed, events):
    for event, before, transition in zip(events, ('healthy', 'outage'), ('kill', 'start')):
        if elapsed < event['start_s']:
            return before
        if elapsed < event['end_s']:
            return transition
    return ('healthy', 'outage', 'recovery')[len(events)]


def counter_deltas(samples, events, stopped_nodes):
    previous = {}
    restart = events[1]['start_s'] if len(events) == 2 else None
    for sample in samples:
        node = sample['node']
        before = previous.get(node)
        previous[node] = sample
        if before is None:
            continue
        start = before['start_s']
        end = sample['end_s']
        if restart is not None and node in stopped_nodes and start <= restart <= end:
            continue
        start_phase, end_phase = phase_at(start, events), phase_at(end, events)
        deltas = {}
        for key in COUNTERS:
            low, high = before[key], sample[key]
            deltas[key + '_delta'] = high - low if low is not None and high is not None and high >= low else None
        if any(value is not None for value in deltas.values()):
            yield {'node': node, 'start_s': start, 'end_s': end,
                   'phase': start_phase if start_phase == end_phase else 'boundary', **deltas}


def ranges_with_new_voters(placement):
    baseline = {}
    comparable = set()
    changed = set()
    for row in placement:
        if not row['range_id'] or row['voting_replicas'] is None:
            continue
        range_id = row['range_id']
        voters = set(filter(None, row['voting_replicas'].strip('{}').split(',')))
        if row['phase'] == 'healthy':
            baseline[range_id] = voters
        elif row['phase'] == 'outage' and range_id in baseline:
            comparable.add(range_id)
            if voters - baseline[range_id]:
                changed.add(range_id)
    return len(changed) if comparable else None, len(comparable)


def phase_metrics(metadata, phases, intervals, probes, deltas):
    """Join the existing phase reports and observed repair metrics by case and phase."""
    for phase in phases:
        name = phase['phase']
        phase_deltas = [row for row in deltas if row['phase'] == name]
        phase_probes = [row for row in probes if row['phase'] == name]
        row = {**metadata, **phase, 'read_probes': len(phase_probes),
               'failed_read_probes': sum(not row['success'] for row in phase_probes),
               'snapshot_delta_intervals': len(phase_deltas),
               'nodes_with_snapshot_deltas': len({row['node'] for row in phase_deltas})}
        for metric in COUNTERS:
            values = [item[metric + '_delta'] for item in phase_deltas if item[metric + '_delta'] is not None]
            row[metric + '_observed'] = sum(values) if values else None
        for operation in ('read', 'update'):
            samples = [item for item in intervals if item['phase'] == name and item['operation'] == operation
                       and float(item['ops_per_sec']) > 0]
            weight = sum(float(item['ops_per_sec']) for item in samples)
            row[f'{operation}_weighted_interval_p99_ms'] = (
                sum(float(item['p99_ms']) * float(item['ops_per_sec']) for item in samples) / weight if weight else None)
        yield row


def availability_summary(probes, events, intervals, control):
    stop, restart = events
    after_failure = [row for row in probes if row['start_s'] >= stop['start_s']]
    after_restart = [row for row in probes if row['start_s'] >= restart['start_s']]
    first = next((row['end_s'] for row in after_failure if row['success']), None)
    resumed = next((row['end_s'] for row in after_restart if row['success']), None)
    failed_at = None
    longest = 0 if after_failure else None
    for row in after_failure:
        if not row['success'] and failed_at is None:
            failed_at = row['start_s']
        if failed_at is not None:
            longest = max(longest, row['end_s'] - failed_at)
        if row['success']:
            failed_at = None

    rates = {}
    for row in intervals:
        key = row['phase'], float(row['elapsed_s'])
        rates[key] = rates.get(key, 0) + float(row['ops_per_sec'])
    healthy = [rate for (phase, _), rate in rates.items() if phase == 'healthy']
    baseline = fmean(healthy) if healthy else None
    recovery = sorted((tick, rate) for (phase, tick), rate in rates.items() if phase == 'recovery')
    sustained = None
    if baseline:
        for index in range(9, len(recovery)):
            window = recovery[index - 9:index + 1]
            if window[-1][0] - window[0][0] == 9 and fmean(rate for _, rate in window) >= .9 * baseline:
                sustained = max(0, window[-1][0] - restart['start_s'])
                break

    return {'control': control, 'actual_outage_or_control_window_s': round(restart['start_s'] - stop['end_s'], 3),
            'observed_probe_count': len(after_failure),
            'failed_probe_count': sum(not row['success'] for row in after_failure),
            'longest_probe_failure_window_s': round(longest, 3) if longest is not None else None,
            'failure_window_open_at_end': failed_at is not None,
            'first_success_after_failure_s': round(first - stop['start_s'], 3) if first is not None else None,
            'first_success_after_restart_s': round(resumed - restart['start_s'], 3) if resumed is not None else None,
            'healthy_baseline_ops_per_sec': baseline,
            'throughput_recovery_after_restart_approx_s': round(sustained, 3) if sustained is not None else None}


class Observer:
    def __init__(self, config, mix, control, topology, zone, folder):
        self.folder = folder
        self.control = control
        self.nodes = [row['name'] for row in topology if row['kind'] == 'node']
        surviving = [row['name'] for row in topology if row['kind'] == 'node' and row['zone'] != zone]
        self.stopped_nodes = set(self.nodes) - set(surviving) if not control else set()
        targets = target_nodes(config, topology)
        self.gateway = next((node for node in targets if node in surviving), targets[0])
        self.probe_url = db_url(self.gateway) + CONFIGS[config].get('url_options', '') + '&connect_timeout=1'
        self.placement_node = surviving[0] if surviving else targets[0]
        settings = cluster.sql('SHOW CLUSTER SETTING server.time_until_store_dead').stdout.splitlines()
        self.metadata = {'run_id': folder.name, 'config': config, 'mix': mix, 'control': control, 'zone': zone,
                         'probe_gateway': self.gateway, 'placement_gateway': self.placement_node,
                         'store_dead_after': settings[-1]}
        self.stop = Event()
        self.probes = []
        self.stores = []
        self.placement = []
        self.threads = []
        self.errors = []

    def start(self, origin):
        self.origin = origin
        for work in (self.probe_loop, self.replication_loop):
            thread = Thread(target=self.run_observer, args=(work,))
            thread.start()
            self.threads.append(thread)

    def run_observer(self, work):
        try:
            work()
        except Exception as exc:
            self.errors.append(exc)
            self.stop.set()

    def probe_loop(self):
        while not self.stop.is_set():
            start = time.monotonic()
            error = ''
            try:
                result = query(CLIENT, self.probe_url,
                               'SELECT ycsb_key FROM ycsb.public.usertable ORDER BY ycsb_key LIMIT 1', 1.5)
                if len(result.stdout.splitlines()) < 2:
                    error = 'No YCSB row returned'
            except subprocess.CalledProcessError as exc:
                error = exc.stderr.strip() or str(exc)
            except subprocess.TimeoutExpired:
                error = 'Probe timed out after 1.5 seconds'
            end = time.monotonic()
            self.probes.append({'gateway': self.gateway, 'start_s': round(start - self.origin, 3),
                                'end_s': round(end - self.origin, 3), 'latency_ms': round((end - start) * 1000, 1),
                                'success': not error, 'error': error})
            self.stop.wait(max(0, 1 - (end - start)))

    def replication_loop(self):
        with ThreadPoolExecutor(max_workers=len(self.nodes)) as pool:
            while not self.stop.is_set():
                start = time.monotonic()
                pending = [pool.submit(sample_store, node, self.origin) for node in self.nodes]
                self.sample_placement()
                self.stores.extend(future.result() for future in pending)
                self.stop.wait(max(0, 10 - (time.monotonic() - start)))

    def sample_placement(self):
        start = time.monotonic()
        error = ''
        rows = []
        try:
            result = query(self.placement_node, db_url('localhost') + '&connect_timeout=1', PLACEMENT, 3)
            rows = list(csv.DictReader(io.StringIO(result.stdout)))
        except subprocess.CalledProcessError as exc:
            error = exc.stderr.strip() or str(exc)
        except subprocess.TimeoutExpired:
            error = 'Replica placement query timed out'
        for row in rows or [dict.fromkeys(('range_id', 'voting_replicas', 'replica_localities'))]:
            self.placement.append({'start_s': round(start - self.origin, 3),
                                   'end_s': round(time.monotonic() - self.origin, 3), 'error': error, **row})

    def close(self, events, planned_outage):
        self.stop.set()
        for thread in self.threads:
            thread.join()
        for name, rows in (('sql_probes', self.probes), ('replication_samples', self.stores),
                           ('replica_placement', self.placement)):
            for row in rows:
                start_phase = phase_at(row['start_s'], events)
                end_phase = phase_at(row['end_s'], events)
                row.update(run_id=self.folder.name, phase=start_phase if start_phase == end_phase else 'boundary')
            write_csv(self.folder / f'{name}.csv', rows)
        self.metadata['planned_outage_s'] = planned_outage
        write_csv(self.folder / 'run_metadata.csv', [self.metadata])
        deltas = [{'run_id': self.folder.name, **row}
                  for row in counter_deltas(self.stores, events, self.stopped_nodes)]
        write_csv(self.folder / 'replication_deltas.csv', deltas)
        if len(events) == 2:
            with (self.folder / 'intervals.csv').open(newline='') as file:
                intervals = list(csv.DictReader(file))
            with (self.folder / 'phases.csv').open(newline='') as file:
                phases = list(csv.DictReader(file))
            summary = availability_summary(self.probes, events, intervals, self.control)
            summary['outage_timing_valid'] = abs(summary['actual_outage_or_control_window_s'] - planned_outage) <= 2
            summary['recovery_window_recorded'] = any(row.get('phase') == 'recovery' for row in phases)
            changed, compared = ranges_with_new_voters(self.placement)
            summary['ranges_with_new_voters_during_outage'] = changed
            summary['ranges_compared_during_outage'] = compared
            write_csv(self.folder / 'availability.csv', [{**self.metadata, **summary}])
            write_csv(self.folder / 'phase_metrics.csv', list(phase_metrics(
                self.metadata, phases, intervals, self.probes, deltas)))
        if self.errors:
            raise RuntimeError(f'Follow-up measurement failed for {self.folder.name}') from self.errors[0]
