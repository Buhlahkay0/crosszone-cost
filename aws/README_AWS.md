# CSCI5144 — AWS validation harness for Configurations 2 and 3

This **adds an `aws/` folder** to the uploaded `crosszone-cost` project. It does not replace `run/run.py`, `run/zone_failure.py`, `cluster/cluster.py`, `cost_calc.py`, or any previous results.

**Implemented scope:** CockroachDB v25.2.4, nine logical database nodes on **three EC2 database hosts in three genuine availability zones**, YCSB client on a fourth EC2 host in Zone A, Config 2 (9 gateways) and Config 3 (3 local gateways), YCSB A/B/C, fresh-cluster trials, warm-up, throughput/latency, per-host directed *cross-AZ* outbound byte counters, approximate data-transfer cost, and idle baseline. All run outputs are downloaded automatically to the **controller computer** under `results/aws/`.

**Not implemented:** AWS account creation, VPC/EC2 provisioning or termination, multi-host `docker compose`, AWS billing API, per-Raft-RPC traffic attribution, and zone-failure tests on AWS. The existing local scripts cover more configurations and failure experiments.

## What you need before running

1. Wait for the requested vCPU quota increase and launch **four Ubuntu 24.04 x86_64 EC2 instances** in `us-east-1`, all in the same VPC:

   | Role in `hosts.json` | AZ | Software | Suggested instance |
   |---|---|---|---|
   | `a` | `us-east-1a` | roach1–roach3 | m6i.xlarge |
   | `b` | `us-east-1b` | roach4–roach6 | m6i.xlarge |
   | `c` | `us-east-1c` | roach7–roach9 | m6i.xlarge |
   | `client` | `us-east-1a` | YCSB | t3.medium |

   This is a **14-vCPU** configuration. Confirm instance availability, pricing, quotas, and your AWS account plan. All four running instances incur compute charges whether or not YCSB is active.

2. Set AWS **security groups**: DB hosts should accept TCP `26357–26359` from the **DB security group**, SQL TCP `26257–26259` from **DB and client security groups**, SSH TCP `22` from your specific public IP. Client needs SSH `22` from your IP. Outbound must allow DB-to-DB and client-to-DB private traffic. **Do not expose SQL/RPC ports to `0.0.0.0/0`.** The client EC2 is a separate EC2 instance in Zone A, not the local computer.
3. Enable **IMDSv2** instance metadata on the four EC2 instances (normal EC2 default). The preflight checks the real AWS AZ and private IP of *each instance*. Configure SSH with a private `.pem` file that you keep outside the repository. **Do not commit any private key.**
4. Each EC2 host needs outbound access to Ubuntu package mirrors and Docker Hub (through an allowed Internet gateway or other appropriate route). The control computer needs Python 3.10+ and command-line `ssh` and `scp`. No Python packages beyond the standard library are required locally.
5. **Security:** The harness uses `--insecure` to match the local project. It disables CockroachDB authentication and TLS. Use only for a **temporary, isolated research VPC with synthetic data**, and do not expose database ports to the Internet. A secured TLS deployment is required for any production/sensitive use.

## Installation into the existing project

Extract this overlay ZIP. Copy its `aws/` folder into the root of the uploaded project, at the same level as `cluster/`, `run/`, and `cost_calc.py`. Do **not** replace the existing files.

Repository layout after merging:

```
crosszone-cost/
  cluster/
  run/
  cost_calc.py
  aws/
    aws_runner.py
    remote_host.py
    hosts.example.json
    README_AWS.md
    CODEX_PROMPT.md
    test_aws_runner.py
  results/
```

From the repository root, **copy** `aws/hosts.example.json` to **`aws/hosts.json`**, edit it, and supply **actual EC2 public SSH addresses** and **actual private IPv4 addresses** for the four roles. The SSH key path points to the key on *your Windows PC*, **not** to the EC2 machines. Keep `hosts.json` local; it is gitignored by `aws/.gitignore`.

For Windows PowerShell:

```powershell
Copy-Item aws/hosts.example.json aws/hosts.json
notepad aws/hosts.json
```

Edit all `ssh_host` and `private_ip` fields, and the absolute `ssh_key` path. If using Ubuntu on WSL, use `/mnt/c/Users/.../csci5144-key.pem` instead of `C:/Users/...`.

## One-time setup and checks (run on your Windows PC / controller)

```powershell
python aws/aws_runner.py validate --config aws/hosts.json
python aws/aws_runner.py setup --config aws/hosts.json
python aws/aws_runner.py preflight --config aws/hosts.json
```

- `validate` checks local config fields, private IPs, and key path; does **not** connect to AWS.
- `setup` copies `remote_host.py` to all four EC2 instances via SSH and installs Docker + iptables and pulls CockroachDB **v25.2.4** on each machine. It needs passwordless `sudo` (normal Ubuntu EC2 users), internet access, and correct SSH permissions.
- `preflight` reads the **actual AWS availability zone and private IP** from IMDSv2 on each instance and fails if the EC2 launch subnet or recorded IP is wrong.

If you cannot connect, check public IP/SSH firewall and SSH-key permissions. If metadata checks fail, ensure each instance's metadata endpoint is enabled with IMDSv2 support. Do **not** bypass an AZ mismatch; it invalidates the cross-AZ comparison.

## Run a short smoke test

```powershell
python aws/aws_runner.py run --config aws/hosts.json --configs 2 --mixes A --repeats 1 --warmup 30 --duration 30 --idle 15 --yes-reset-data
```

**CAUTION:** `--yes-reset-data` explicitly allows deleting the harness's nine named CockroachDB Docker volumes at the start of **each trial**. It does not delete your local project data or files, and it does not terminate EC2. The script starts a fresh 9-node cluster, initializes YCSB, and performs warm-up, measured work, and idle traffic measurement.

## Run Config 2 vs. Config 3 for the paper

Run one repetition of A and C:

```powershell
python aws/aws_runner.py run --config aws/hosts.json --configs 2 3 --mixes A C --repeats 1 --warmup 300 --duration 300 --idle 60 --yes-reset-data
```

Run three repetitions of A, B, and C:

```powershell
python aws/aws_runner.py run --config aws/hosts.json --configs 2 3 --mixes A B C --repeats 3 --warmup 300 --duration 300 --idle 60 --yes-reset-data
```

You do **not** have to run `run/run.py` on the cloud. This runner preserves the conceptual Config 2/3 gateway distinction from that file and works around the fact that Docker Compose on your laptop cannot control remote EC2 instances.

### Exact experiment design

- Each trial removes and recreates the nine research CockroachDB containers and Docker volumes; it reinitializes the YCSB dataset, then waits 10 seconds before warming up.
- Config 2 sends YCSB from the **client EC2 in AZ A** to **all nine SQL gateway endpoints** (three endpoints on each DB EC2).
- Config 3 sends the **same workload** from the **same client EC2** to **only the three AZ A SQL gateway endpoints**.
- All database nodes have the same `region=us-east-1,zone=...` locality flags, with real cross-AZ links; there is **no `tc netem` applied** because AWS supplies the physical network latency.
- Default concurrency = 8. Default warm-up = 300 seconds, measured run = 300 seconds, idle period = 60 seconds.
- For stronger reproducibility, compare consistent repetitions, check workload error counts and cluster placement, and report uncertainty. Cloud hardware/load may vary despite controls.

### Results on the controller

Each trial creates `results/aws/cfg{2|3}_{A|B|C}_rN_YYYYMMDDTHHMMSSZ/`:

```
metadata.json
nodes.tsv
ranges.tsv
init.log
warmup.log
workload.log
summary.csv
traffic.csv
cost.csv
idle/traffic.csv
idle/cost.csv
idle/summary.csv
```

- `nodes.tsv` and `ranges.tsv` store CockroachDB node localities and a range-placement inspection captured after YCSB initialization. If a query fails, its file records the error; review placement before drawing zone-survivability conclusions.
- `summary.csv` has the same core YCSB fields as your existing `run/run.py`: ops total, throughput, avg/p50/p95/p99 latency, error count, plus configuration metadata.
- `traffic.csv` has one outgoing host-level counter **per directed cross-AZ EC2-host pair** (10 rows). Both database hosts and the YCSB client are measured. This excludes **same-AZ** traffic; counts are not tagged by SQL vs RPC vs Raft. The `class` is `other` because it is **unknown at this measurement level**, not because all bytes are actually other communication.
- `cost.csv` has the compatible location/class layout, but **uses decimal GB (1,000,000,000 bytes)** and a **simplified AWS cross-AZ rate** of `$0.01/GB outbound + $0.01/GB inbound = $0.02 per outgoing GB`. Unlike the repo's local `cost_calc.py`, which uses 1024^3 per "GB", this produces an AWS pricing-oriented decimal-GB estimate. Compare carefully; this is **not actual AWS billing** and may include background/control traffic.
- `idle/*` measures the cluster's background traffic without a workload so you can discuss baseline overhead. The normal measured result includes background traffic; the script does **not** silently subtract idle traffic from cost.

**Host-level limitation:** Three CockroachDB nodes share each DB EC2 host, so the host counters cannot distinguish node-level flows within an AZ. They do measure actual cross-AZ host-to-host traffic. Do not interpret these byte totals as `raft_sent_cross_zone_bytes` or assume every range has one voting replica per zone. Check CockroachDB range placement separately.

## Stop when finished — avoid charges

`aws_runner.py` stops **the Docker database containers** after the experiment (including failures in most cases), but **does not stop, terminate, or delete the EC2 virtual machines, EBS volumes, or public IPs.**

```powershell
python aws/aws_runner.py stop --config aws/hosts.json
```

The command above stops Docker containers **only**. It does **not** end AWS EC2 compute billing. In the **EC2 Console**, stop or terminate **all four instances** when you no longer need them and examine EBS volumes, Elastic IPs, load balancers, etc. Your AWS Budget is an alert, not a spending cap.

## Offline checks (safe, no cloud account needed)

```powershell
python -m unittest discover -s aws -p "test_aws_runner.py" -v
python -m py_compile aws/aws_runner.py aws/remote_host.py
```

## Troubleshooting

- **Quota still 5:** You cannot run the 14-vCPU four-instance setup simultaneously. Wait for approval, or deliberately resize the instances within your account's approved limits.
- **`Connection timed out` over SSH:** Confirm the current EC2 *public* IP, your current home IP in the SSH security group, and correct key. If an EC2 instance was stopped and restarted, its auto-assigned public IP could have changed.
- **Preflight says AZ mismatch:** The instance is in the wrong subnet or `hosts.json` assigns the wrong role. Fix it before benchmarking.
- **Node cluster never reaches nine:** Check `docker ps -a` and `sudo docker logs crosszone-aws-roach1` etc. Ensure the DB-to-DB RPC security group rules cover TCP 26357–26359 and intra-host Docker processes use distinct ports.
- **`iptables` command fails:** Confirm Ubuntu `iptables` is installed and `setup` completed. The test uses mangle OUTPUT user-defined counting chains and needs `sudo`.
- **`ERROR` from YCSB / no `__result` row:** Read `workload.log` and SSH stderr output. An aborted benchmark must not be treated as a valid sample.
- **Cost / ops unexpectedly zero:** Check that the client can contact B/C using their **private** IPs, the meter chain counters increased, and the actual workload reported nonzero operations.
- **YCSB init retried after partially succeeding:** `run` destroys/recreates the nine test volumes on its next invocation; do not reuse an ambiguously initialized dataset as a fair fresh control.

### About Codex

Use `CODEX_PROMPT.md` as an implementation/testing brief for Codex. Codex can inspect your repository and run the offline validation; an actual AWS run still needs your AWS instances, SSH credentials, and budget approval. **Never paste the PEM private key into chat or commit it to GitHub.**
