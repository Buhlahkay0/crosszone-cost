#!/usr/bin/env python3
"""Run AWS EC2 validation of existing crosszone-cost Config 2 and Config 3.

Requires four *already launched* Ubuntu EC2 instances, SSH access from the
controller machine (Windows OpenSSH/WSL, macOS, or Linux), and restrictive VPC
security groups. Does not create or terminate billable AWS resources.

Examples (from repository root):
  python aws/aws_runner.py validate --config aws/hosts.json
  python aws/aws_runner.py setup --config aws/hosts.json
  python aws/aws_runner.py preflight --config aws/hosts.json
  python aws/aws_runner.py run --config aws/hosts.json --configs 2 3 \\
      --mixes A C --repeats 3 --yes-reset-data
"""
import argparse
import csv
import datetime as dt
import ipaddress
import json
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
PROJECT = HERE.parent
IMAGE = 'cockroachdb/cockroach:v25.2.4'
ROLES = ('a', 'b', 'c', 'client')
ZONES = {'a': 'us-east-1a', 'b': 'us-east-1b', 'c': 'us-east-1c', 'client': 'us-east-1a'}
NODES = {'a': (1, 2, 3), 'b': (4, 5, 6), 'c': (7, 8, 9)}
SUMMARY_KEYS = ['elapsed_s', 'errors', 'ops_total', 'ops_per_sec', 'avg_ms', 'p50_ms',
                'p95_ms', 'p99_ms', 'pmax_ms']


def validate(data):
    if set(data) < {'region', 'ssh_key', 'hosts'} or data['region'] != 'us-east-1':
        raise ValueError('hosts.json must include region=us-east-1, ssh_key, and hosts')
    key = pathlib.Path(data['ssh_key']).expanduser()
    if not key.is_absolute():
        # paths in config are relative to repository root, not current working dir
        key = PROJECT / key
    if not key.is_file():
        raise ValueError(f'SSH private key does not exist: {key}')
    data['ssh_key'] = str(key.resolve())
    hosts = data['hosts']
    if set(hosts) != set(ROLES):
        raise ValueError(f'hosts must contain exactly: {", ".join(ROLES)}')
    ips = set()
    for role in ROLES:
        host = hosts[role]
        for field in ('ssh_host', 'private_ip'):
            if not host.get(field) or not isinstance(host[field], str):
                raise ValueError(f'hosts.{role}.{field} required')
        host['ssh_user'] = host.get('ssh_user', 'ubuntu')
        if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', host['ssh_user']):
            raise ValueError(f'Unsafe SSH user for {role}')
        if not re.fullmatch(r'[A-Za-z0-9.:-]+', host['ssh_host']):
            raise ValueError(f'Unsafe SSH host for {role}')
        ip = ipaddress.ip_address(host['private_ip'])
        if ip.version != 4 or not ip.is_private or str(ip) in ips:
            raise ValueError(f'Invalid or repeated private IPv4 for {role}')
        ips.add(str(ip))
        host['zone'] = ZONES[role]
    return data


def load_config(path):
    return validate(json.loads(pathlib.Path(path).read_text(encoding='utf-8')))


def parse_workload_summary(out):
    """Match the final __result row from the user's CockroachDB YCSB logs."""
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line.startswith('_elapsed') and '__result' in line:
            for candidate in lines[i+1:]:
                if not candidate.strip():
                    continue
                nums = re.findall(r'[-+]?\d+(?:\.\d+)?', candidate)
                if len(nums) >= 9:
                    return dict(zip(SUMMARY_KEYS, nums[:9]))
                break
    raise ValueError('Could not parse CockroachDB __result summary; see workload.log')


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        raise ValueError(f'No data to save for {path}')
    with path.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)


def traffic_rows(hosts, meters, run_id):
    by_ip = {value['private_ip']: role for role, value in hosts.items()}
    rows = []
    for role, measured in meters.items():
        source = hosts[role]
        seen = set()
        for row in measured:
            ip = row['dest']
            if ip not in by_ip:
                raise ValueError(f'Unexpected metered destination {ip} on {role}')
            dest_role = by_ip[ip]
            if dest_role == role or source['zone'] == hosts[dest_role]['zone']:
                raise ValueError(f'Meter incorrectly includes a same-zone peer: {role} -> {dest_role}')
            if ip in seen:
                raise ValueError(f'Duplicate metered destination on {role}: {ip}')
            seen.add(ip)
            rows.append({'run_id': run_id, 'from_node': f'ec2-{role}',
                         'from_zone': source['zone'], 'from_region': 'us-east-1',
                         'to_node': f'ec2-{dest_role}', 'to_zone': hosts[dest_role]['zone'],
                         'to_region': 'us-east-1', 'class': 'other',
                         'bytes': int(row['bytes']), 'packets': int(row['packets']),
                         'cross_zone': 1, 'cross_region': 0})
    if len(rows) != 10:
        # A -> B,C (2), B -> A,C,client (3), C -> A,B,client (3),
        # client -> B,C (2): 10 directed host-pair counters.
        raise ValueError(f'Expected 10 directed cross-AZ meter rows, got {len(rows)}')
    return rows


def cost_rows(traffic, operations):
    """Same location/class report format as cost_calc.py but use decimal AWS GB.

    AWS EC2 same-region cross-AZ: model $0.01/GB sent + $0.01/GB received.
    Only outgoing host counters are included (each transfer counted once).
    No inter-region pricing or direct bill reconciliation is performed.
    """
    total_bytes = sum(int(row['bytes']) for row in traffic)
    if total_bytes < 0 or (operations is not None and operations < 0):
        raise ValueError('Negative bytes or operation count')
    usd = total_bytes / 1_000_000_000 * .02
    rows = []
    for category in ('same_zone', 'cross_zone', 'cross_region', 'total'):
        for traffic_class in ('sql', 'rpc', 'other', 'all'):
            selected = category in ('cross_zone', 'total') and traffic_class in ('other', 'all')
            bytes_ = total_bytes if selected else 0
            cost = usd if selected else 0.
            rows.append({'category': category, 'class': traffic_class,
                         'traffic_bytes': bytes_, 'traffic_gb': bytes_ / 1e9,
                         'estimated_cost_usd': cost, 'operations': operations,
                         'cost_per_million_ops_usd': cost / operations * 1e6 if operations else None})
    return rows


class Remote:
    def __init__(self, config):
        self.config = config
        self.key = config['ssh_key']

    def endpoint(self, role):
        host = self.config['hosts'][role]
        return f"{host['ssh_user']}@{host['ssh_host']}"

    def opts(self):
        return ['-i', self.key, '-o', 'BatchMode=yes',
                '-o', 'StrictHostKeyChecking=accept-new', '-o', 'ConnectTimeout=15',
                '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=9']

    def ssh(self, role, command, timeout=180, echo=False):
        endpoint = self.endpoint(role)
        if echo:
            print(f'[{role}] $ {" ".join(command)}', flush=True)
        remote = ' '.join(shlex.quote(str(a)) for a in command)
        cmd = ['ssh', *self.opts(), endpoint, remote]
        result = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError(f'SSH {role}: {remote} failed ({result.returncode})\n'
                               f'{result.stderr[-1500:]}\n{result.stdout[-500:]}')
        return result.stdout

    def helper(self, role, *args, timeout=180):
        user = self.config['hosts'][role]['ssh_user']
        return self.ssh(role, ['python3', f'/home/{user}/crosszone-aws/remote_host.py', *args], timeout)

    def upload(self, role):
        self.ssh(role, ['mkdir', '-p', 'crosszone-aws'])
        source = HERE / 'remote_host.py'
        cmd = ['scp', *self.opts(), str(source), f'{self.endpoint(role)}:crosszone-aws/remote_host.py']
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if p.returncode:
            raise RuntimeError(f'scp {role}: {p.stderr}')


def check_commands():
    for name in ('ssh', 'scp'):
        if shutil.which(name) is None:
            raise RuntimeError(f'{name} command not found. Install OpenSSH or use Git Bash/WSL.')


def setup(remote):
    for role in ROLES:
        print(f'Installing Docker and helper on EC2 {role}...', flush=True)
        remote.upload(role)
        print(remote.helper(role, 'setup', timeout=950).strip())


def preflight(remote):
    hosts = remote.config['hosts']
    for role in ROLES:
        ident = json.loads(remote.helper(role, 'identity', timeout=30))
        if ident.get('availability_zone') != ZONES[role] or ident.get('private_ip') != hosts[role]['private_ip']:
            raise RuntimeError(f'EC2 {role}: AWS identity mismatch! Expected {ZONES[role]}, '
                               f"{hosts[role]['private_ip']}, got {ident}. Check subnet/hosts.json.")
        print(f"[{role}] {ident['instance_id']} {ident['availability_zone']} {ident['private_ip']}")
    print('Preflight passed: EC2 instances match configured AZs/IPs.')


def host_peers(hosts, role):
    return [h['private_ip'] for peer, h in hosts.items() if h['zone'] != hosts[role]['zone']]


def meter_config_all(remote):
    for role in ROLES:
        peers = host_peers(remote.config['hosts'], role)
        remote.helper(role, 'meter-config', *peers)


def meter_reset_all(remote):
    for role in ROLES:
        remote.helper(role, 'meter-reset')


def meter_read_all(remote):
    return {role: json.loads(remote.helper(role, 'meter-read')) for role in ROLES}


def stop_db(remote, delete_data=False):
    for role in ('a', 'b', 'c'):
        remote.helper(role, 'stop-db', '--role', role,
                      *(['--delete-data'] if delete_data else []), timeout=120)


def deploy(remote):
    hosts = remote.config['hosts']
    for role in ('a', 'b', 'c'):
        h = hosts[role]
        print(f'Starting roach{NODES[role][0]}–roach{NODES[role][-1]} on EC2 {role}', flush=True)
        remote.helper(role, 'start-db', '--role', role, '--private-ip', h['private_ip'],
                      '--a', hosts['a']['private_ip'], '--b', hosts['b']['private_ip'],
                      '--c', hosts['c']['private_ip'], timeout=180)
    print('Initializing CockroachDB...', flush=True)
    start = time.monotonic()
    last_error = ''
    while time.monotonic()-start < 180:
        try:
            remote.helper('a', 'init-db', timeout=95)
            break
        except Exception as exc:
            last_error = str(exc)
            time.sleep(3)
    else:
        raise RuntimeError(f'Cluster initialization failed: {last_error}')
    start = time.monotonic()
    while time.monotonic()-start < 180:
        try:
            out = remote.helper('a', 'status', timeout=35)
            lines = [l.strip() for l in out.splitlines() if l.strip()]
            if lines and lines[-1] == '9':
                print('All nine CockroachDB nodes live.')
                return
        except Exception:
            pass
        time.sleep(5)
    raise RuntimeError('CockroachDB did not reach nine live nodes; inspect docker logs on DB hosts.')


def urls(config, hosts):
    roles = ('a', 'b', 'c') if config == 2 else ('a',)
    values = []
    for role in roles:
        ip = hosts[role]['private_ip']
        for offset in range(3):
            values.append(f'postgresql://root@{ip}:{26257+offset}?sslmode=disable')
    return values


def run_workload(remote, action, mix, duration, concurrency, endpoints):
    return remote.helper('client', 'workload', action, '--mix', mix,
                         '--duration', str(duration), '--concurrency', str(concurrency),
                         *endpoints, timeout=duration+1200 if action == 'init' else duration+480)


def save_run(remote, args, config, mix, repeat):
    rid = f'cfg{config}_{mix}_r{repeat}'
    batch = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    folder = pathlib.Path(args.output) / f'{rid}_{batch}'
    folder.mkdir(parents=True, exist_ok=False)
    remote_config = remote.config
    endpoints = urls(config, remote_config['hosts'])
    metadata = {'run_id': rid, 'configuration': config, 'mix': mix, 'repeat': repeat,
                'started_utc': batch, 'warmup_s': args.warmup, 'duration_s': args.duration,
                'idle_s': args.idle, 'concurrency': args.concurrency,
                'cockroach_image': IMAGE, 'gateways': endpoints,
                'host_ips_and_azs': {role: {'private_ip': h['private_ip'], 'zone': h['zone']}
                                     for role, h in remote_config['hosts'].items()},
                'meter_scope': 'Host-level outgoing cross-AZ packets; SQL/RPC not distinguished',
                'pricing': '0.01 USD/decimal GB outbound + 0.01 inbound; model, not actual bill',
                'db_data_reset': True}
    (folder / 'metadata.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    print(f'\n=== {rid}: fresh cluster ===', flush=True)
    # Destructive but scoped: ONLY the nine crosszone-aws-roach* Docker volumes.
    stop_db(remote, delete_data=True)
    deploy(remote)
    print('Initializing YCSB dataset...', flush=True)
    initlog = run_workload(remote, 'init', mix, 1, args.concurrency, endpoints)
    (folder / 'init.log').write_text(initlog, encoding='utf-8')
    # Save evidence of actual node and range placement (locality flags alone are not proof).
    for filename, query in (('nodes.tsv', 'SELECT node_id, address, locality FROM crdb_internal.gossip_nodes ORDER BY node_id'),
                            ('ranges.tsv', 'SHOW RANGES FROM TABLE ycsb.usertable WITH DETAILS')):
        try:
            (folder / filename).write_text(remote.helper('a', 'sql', query), encoding='utf-8')
        except Exception as exc:
            (folder / filename).write_text(f'Placement query unavailable: {exc}\n', encoding='utf-8')
    time.sleep(10)
    print(f'{rid}: warmup {args.warmup}s...', flush=True)
    warm = run_workload(remote, 'run', mix, args.warmup, args.concurrency, endpoints)
    (folder / 'warmup.log').write_text(warm, encoding='utf-8')

    meter_config_all(remote)
    meter_reset_all(remote)
    print(f'{rid}: measuring {args.duration}s...', flush=True)
    begun = time.monotonic()
    out = run_workload(remote, 'run', mix, args.duration, args.concurrency, endpoints)
    duration = time.monotonic() - begun
    (folder / 'workload.log').write_text(out, encoding='utf-8')
    samples = meter_read_all(remote)
    traffic = traffic_rows(remote_config['hosts'], samples, rid)
    write_csv(folder / 'traffic.csv', traffic)
    stats = parse_workload_summary(out)
    operations = int(stats['ops_total'])
    if operations <= 0:
        raise RuntimeError(f'{rid}: benchmark completed zero operations; inspect {folder / "workload.log"}')
    summary = {'run_id': rid, 'config': config, 'preset': 'three-zone-ec2', 'mix': mix,
               'repeat': repeat, 'started': batch, 'warmup_s': args.warmup,
               'duration_s': args.duration, 'metered_s': round(duration, 2),
               'concurrency': args.concurrency, 'targets': len(endpoints), **stats}
    write_csv(folder / 'summary.csv', [summary])
    write_csv(folder / 'cost.csv', cost_rows(traffic, operations))

    print(f'{rid}: idle {args.idle}s...', flush=True)
    meter_reset_all(remote)
    time.sleep(args.idle)
    idle_traffic = traffic_rows(remote_config['hosts'], meter_read_all(remote), rid)
    write_csv(folder / 'idle' / 'traffic.csv', idle_traffic)
    write_csv(folder / 'idle' / 'cost.csv', cost_rows(idle_traffic, None))
    write_csv(folder / 'idle' / 'summary.csv', [{'run_id': rid, 'phase': 'idle', 'duration_s': args.idle}])

    total = next(r for r in cost_rows(traffic, operations) if r['category']=='total' and r['class']=='all')
    print(f"{rid}: {operations:,} operations; p99 {stats['p99_ms']} ms; "
          f"cross-AZ {total['traffic_gb']:.4f} GB; "
          f"transfer estimate ${total['cost_per_million_ops_usd']:.5f}/million ops")
    print(f'Saved: {folder}')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('command', choices=['validate', 'setup', 'preflight', 'run', 'stop'])
    p.add_argument('--config', default=str(HERE / 'hosts.json'))
    p.add_argument('--configs', nargs='+', type=int, choices=(2,3), default=[2,3])
    p.add_argument('--mixes', nargs='+', choices=('A','B','C'), default=['A','C'])
    p.add_argument('--repeats', type=int, default=1)
    p.add_argument('--warmup', type=int, default=300)
    p.add_argument('--duration', type=int, default=300)
    p.add_argument('--idle', type=int, default=60)
    p.add_argument('--concurrency', type=int, default=8)
    p.add_argument('--output', default=str(PROJECT / 'results' / 'aws'))
    p.add_argument('--yes-reset-data', action='store_true',
                   help='required for run; deletes only crosszone-aws-roach* Docker volumes each trial')
    args = p.parse_args()
    if min(args.repeats, args.warmup, args.duration, args.idle, args.concurrency) < 1:
        p.error('repeats, durations and concurrency must all be positive')
    check_commands()
    data = load_config(args.config)
    if args.command == 'validate':
        print('Config valid, role->AZ mapping:')
        for role in ROLES:
            print(f"  {role}: {data['hosts'][role]['ssh_host']} -> {data['hosts'][role]['private_ip']} "
                  f"({data['hosts'][role]['zone']})")
        print('Commands are prepared; no EC2 connectivity checked by validate.')
        return
    remote = Remote(data)
    if args.command == 'setup':
        setup(remote); return
    if args.command == 'preflight':
        preflight(remote); return
    if args.command == 'stop':
        stop_db(remote, delete_data=False)
        print('Stopped CockroachDB Docker containers ONLY. EC2 instances are STILL RUNNING/BILLABLE.')
        return
    if args.command == 'run':
        if not args.yes_reset_data:
            p.error('run requires --yes-reset-data to confirm deleting ONLY its managed DB volumes per case')
        preflight(remote)
        try:
            for config in dict.fromkeys(args.configs):
                for repeat in range(1, args.repeats+1):
                    for mix in dict.fromkeys(args.mixes):
                        save_run(remote, args, config, mix, repeat)
        finally:
            try:
                stop_db(remote, delete_data=False)
                print('Stopped database containers; EC2 instances still incur compute charges.')
            except Exception as e:
                print('WARNING: Could not automatically stop containers:', e, file=sys.stderr)
        print('Finished. Manually stop/terminate the four EC2 instances to end compute charges.')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError) as e:
        print('ERROR:', e, file=sys.stderr)
        sys.exit(1)
