#!/usr/bin/env python3
"""Remote EC2 host helper for the CSCI5144 AWS Config 2/3 validation.

Copy to ~/crosszone-aws/remote_host.py on four Ubuntu hosts. Invoked over SSH by
aws_runner.py. This uses Docker host networking, not the project's local Compose
network. Intended ONLY for isolated, temporary research VPCs.
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.request

IMAGE = 'cockroachdb/cockroach:v25.2.4'
PREFIX = 'crosszone-aws-roach'
CHAIN = 'CSCI5144_XZ'


def run(args, capture=False, check=True, timeout=180):
    p = subprocess.run(args, text=True, stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.PIPE if capture else None, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f"Failed {args!r} (exit {p.returncode}): {p.stderr if capture else ''}")
    return p


def docker(*args, capture=False, check=True, timeout=180):
    return run(['sudo', 'docker', *map(str, args)], capture=capture, check=check, timeout=timeout)


def iptables(*args, capture=False, check=True):
    return run(['sudo', 'iptables', '-w', '3', '-t', 'mangle', *map(str, args)],
               capture=capture, check=check, timeout=30)


def identity():
    """IMDSv2 validation; no static AWS credentials required."""
    try:
        req = urllib.request.Request('http://169.254.169.254/latest/api/token',
                                     data=b'', method='PUT',
                                     headers={'X-aws-ec2-metadata-token-ttl-seconds': '60'})
        with urllib.request.urlopen(req, timeout=2) as resp:
            token = resp.read().decode()
        def get(path):
            req = urllib.request.Request('http://169.254.169.254/latest/meta-data/' + path,
                                         headers={'X-aws-ec2-metadata-token': token})
            with urllib.request.urlopen(req, timeout=2) as resp:
                return resp.read().decode()
        return {'availability_zone': get('placement/availability-zone'),
                'private_ip': get('local-ipv4'), 'instance_id': get('instance-id')}
    except Exception as e:
        return {'metadata_error': f'{type(e).__name__}: {e}'}


def setup():
    run(['sudo', 'apt-get', 'update'], timeout=300)
    run(['sudo', 'env', 'DEBIAN_FRONTEND=noninteractive', 'apt-get', 'install', '-y',
         'docker.io', 'iptables'], timeout=400)
    run(['sudo', 'systemctl', 'enable', '--now', 'docker'], timeout=60)
    docker('pull', IMAGE, timeout=450)
    print(json.dumps({'status': 'installed', 'docker_image': IMAGE, **identity()}))


def node_range(role):
    return {'a': range(1, 4), 'b': range(4, 7), 'c': range(7, 10)}[role]


def db_stop(role, delete_data=False):
    for i in node_range(role):
        docker('rm', '-f', f'{PREFIX}{i}', check=False)
        if delete_data:
            docker('volume', 'rm', f'{PREFIX}{i}-data', check=False)
    print(json.dumps({'role': role, 'stopped': True, 'data_deleted': delete_data}))


def db_start(role, private_ip, a, b, c, cache, sql_mem):
    ips = {'a': a, 'b': b, 'c': c}
    if private_ip != ips[role]:
        raise ValueError(f'Host IP {private_ip} must match configured IP {ips[role]}')
    if any(not re.fullmatch(r'\d+(?:\.\d+){3}', ip) for ip in ips.values()):
        raise ValueError('Invalid private IP')
    join = ','.join(f'{ip}:26357' for ip in (a, b, c))
    for offset, i in enumerate(node_range(role)):
        sql_port, rpc_port, http_port = 26257 + offset, 26357 + offset, 8080 + offset
        name = f'{PREFIX}{i}'
        cmd = ['run', '-d', '--name', name, '--network', 'host',
               '--restart', 'no', '--log-opt', 'max-size=20m', '--log-opt', 'max-file=3',
               '-v', f'{name}-data:/cockroach/cockroach-data', IMAGE,
               'start', '--insecure', '--store=/cockroach/cockroach-data',
               f'--listen-addr=0.0.0.0:{rpc_port}', f'--advertise-addr={private_ip}:{rpc_port}',
               f'--sql-addr=0.0.0.0:{sql_port}', f'--advertise-sql-addr={private_ip}:{sql_port}',
               f'--http-addr=127.0.0.1:{http_port}', f'--join={join}',
               f'--locality=region=us-east-1,zone=us-east-1{role}',
               f'--cache={cache}', f'--max-sql-memory={sql_mem}']
        docker(*cmd)
    print(json.dumps({'role': role, 'started': list(node_range(role)), 'join': join}))


def sql(statement):
    p = docker('exec', f'{PREFIX}1', './cockroach', 'sql', '--insecure',
               '--host=127.0.0.1:26257', '--format=tsv', '-e', statement,
               capture=True, timeout=60)
    return p.stdout


def init_db():
    p = docker('exec', f'{PREFIX}1', './cockroach', 'init', '--insecure',
               '--host=127.0.0.1:26357', capture=True, check=False, timeout=90)
    if p.returncode and 'already been initialized' not in (p.stderr or '').lower():
        raise RuntimeError(f'Cockroach init failed: {p.stderr}')
    print(json.dumps({'initialized': True, 'message': (p.stdout or p.stderr).strip()[:350]}))


def node_status():
    print(sql('SELECT count(*) FROM crdb_internal.gossip_nodes WHERE is_live').strip())


def remote_workload(action, mix, duration, concurrency, urls):
    if not urls:
        raise ValueError('At least one SQL URL required')
    if action == 'init':
        cmd = ['workload', 'init', 'ycsb', urls[0]]
    else:
        cmd = ['workload', 'run', 'ycsb', f'--workload={mix}',
               f'--concurrency={concurrency}', f'--duration={duration}s', *urls]
    # Preserve workload stdout + diagnostic stderr (e.g. random seed) on controller.
    p = docker('run', '--rm', '--network', 'host', IMAGE, *cmd, capture=True,
               check=False, timeout=duration + 420 if action == 'run' else 900)
    sys.stdout.write(p.stdout or '')
    sys.stdout.write('\n--- stderr ---\n' + (p.stderr or ''))
    sys.stdout.flush()
    if p.returncode:
        raise RuntimeError(f'Workload {action} exit code {p.returncode}; see output above')


def configure_meter(peers):
    # Chain is only a non-mutating counting hop. RETURN does not ACCEPT or DROP.
    iptables('-N', CHAIN, check=False)
    jump = iptables('-C', 'OUTPUT', '-j', CHAIN, capture=True, check=False)
    if jump.returncode != 0:
        iptables('-I', 'OUTPUT', '1', '-j', CHAIN)
    iptables('-F', CHAIN)
    for peer in peers:
        iptables('-A', CHAIN, '-d', peer, '-j', 'RETURN')
    print(json.dumps({'chain': CHAIN, 'peers': peers}))


def read_meter():
    # 'iptables -L -v -x -n' fields: pkts bytes target prot opt in out source destination
    p = iptables('-L', CHAIN, '-v', '-x', '-n', capture=True)
    entries = []
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 9 and parts[0].isdigit() and parts[1].isdigit() and parts[2] == 'RETURN':
            entries.append({'packets': int(parts[0]), 'bytes': int(parts[1]),
                            'dest': parts[8].split('/')[0]})
    print(json.dumps(entries))


def reset_meter():
    iptables('-Z', CHAIN)
    print(json.dumps({'reset': True}))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('identity'); sub.add_parser('setup')
    stop = sub.add_parser('stop-db'); stop.add_argument('--role', choices=['a','b','c'], required=True)
    stop.add_argument('--delete-data', action='store_true')
    start = sub.add_parser('start-db')
    start.add_argument('--role', choices=['a','b','c'], required=True)
    for item in ['private-ip','a','b','c']:
        start.add_argument('--'+item, required=True)
    start.add_argument('--cache', default='256MiB'); start.add_argument('--sql-mem', default='512MiB')
    sub.add_parser('init-db'); sub.add_parser('status')
    sq = sub.add_parser('sql'); sq.add_argument('statement')
    wrk = sub.add_parser('workload'); wrk.add_argument('action', choices=['init','run'])
    wrk.add_argument('--mix', choices=['A','B','C'], default='A')
    wrk.add_argument('--duration', type=int, default=300)
    wrk.add_argument('--concurrency', type=int, default=8)
    wrk.add_argument('urls', nargs='+')
    meter = sub.add_parser('meter-config'); meter.add_argument('peers', nargs='*')
    sub.add_parser('meter-read'); sub.add_parser('meter-reset')
    args = p.parse_args()
    if args.command == 'identity': print(json.dumps(identity()))
    elif args.command == 'setup': setup()
    elif args.command == 'stop-db': db_stop(args.role, args.delete_data)
    elif args.command == 'start-db': db_start(args.role, args.private_ip, args.a, args.b, args.c,
                                             args.cache, args.sql_mem)
    elif args.command == 'init-db': init_db()
    elif args.command == 'status': node_status()
    elif args.command == 'sql': print(sql(args.statement))
    elif args.command == 'workload': remote_workload(args.action, args.mix, args.duration,
                                                    args.concurrency, args.urls)
    elif args.command == 'meter-config': configure_meter(args.peers)
    elif args.command == 'meter-read': read_meter()
    elif args.command == 'meter-reset': reset_meter()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        sys.exit(1)
