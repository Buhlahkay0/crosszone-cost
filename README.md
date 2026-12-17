# Cross-Zone Cost of Replicated Distributed SQL

We measure how much a 9-node CockroachDB cluster would pay in
AWS data-transfer charges when it is spread across availability zones, and how
much of that cost placement settings can remove. The cluster runs locally in
Docker. A small sidecar container next to each node adds cross-zone (or
cross-region) network delay and counts every byte sent between members, and the
byte counts are priced at AWS rates.

The main experiments use YCSB workloads A, B and C. We also ran TPC-C, a
zone-failure benchmark, and a smaller check of configs 2 and 3 on real EC2 hosts.

## Results at a glance

Workload-only cost (background traffic removed) per million YCSB operations,
mean of 3 runs. Full tables with min and max are in `results/analysis/`.

| Config | A (50% updates) | B (5% updates) | C (reads only) |
| --- | --- | --- | --- |
| 1 Single zone | $0 | $0 | $0 |
| 2 Three zones (baseline) | $0.0386 | $0.0326 | $0.0319 |
| 3 Local routing | $0.0373 (3% less) | $0.0203 (38% less) | $0.0153 (52% less) |
| 4 Pinned leaseholder | $0.0137 (64% less) | $0.0013 (96% less) | $0.0002 (~100% less) |
| 5 Follower reads | | | $0.0112 (65% less) |
| 6 Three regions | $0.0434 | $0.0325 | $0.0377 |

- Pinning leaseholders to the client's zone (config 4) is the cheapest
  three-zone setup. What it still pays is mostly Raft replication, which no
  placement setting removes. For mix A, that is 36% of config 2's cost.
- TPC-C shows the same ordering: config 4 cuts cost by 51% against config 2,
  and Raft is 49% of config 2's cost (`results/analysis/tpcc/`).
- On EC2, config 3's savings for mixes B and C were similar to or larger than
  the laptop's (`results/analysis/aws_*.csv`).
- A cluster that idles still costs about $0.05 an hour in cross-zone traffic
  (heartbeats, monitoring, gossip).

## Requirements

- Docker Desktop, with enough memory for 9 CockroachDB containers (each runs with
  `--cache=64MiB --max-sql-memory=128MiB`).
- Python 3.10 or newer. The experiment scripts use only the standard library; the
  chart scripts need `matplotlib`.

The scripts were run on Windows with PowerShell. The commands below use
`python`; use `python3` on macOS or Linux.

## Repository layout

```
cluster/cluster.py         starts and stops the Docker cluster (three topologies)
netagent/                  sidecar image: adds network delay and counts bytes with iptables
run/run.py                 main experiment runner (smoke, single, matrix)
run/zone_failure.py        zone-outage experiment runner
run/zone_failure_metrics.py  availability and re-replication measurements for zone outages
cost_calc.py               turns byte counts into AWS transfer cost
analysis/                  tables and charts built from saved results
zone_failure_plots.py      charts for the 1-minute zone outages
aws/                       harness for running configs 2 and 3 on EC2 (see aws/README_AWS.md)
results/                   saved runs, tables and figures
NOTES.md                   design notes: why runs use fresh clusters and an idle window
```

## Configurations

| Config | Topology | What changes |
| --- | --- | --- |
| 1 | Single zone | All 9 nodes in `us-east-1a`. No cross-zone traffic; the cost floor |
| 2 | Three zones | 3 nodes per zone, default placement. The client uses all 9 nodes. Baseline for savings |
| 3 | Three zones | Same cluster. The client only connects to the 3 nodes in its own zone |
| 4 | Three zones | Config 3, plus leaseholders pinned to the client's zone |
| 5 | Three zones | Config 2, plus follower reads: each read is answered by a replica in the gateway's zone, about 4.2 s stale. Mix C only |
| 6 | Three regions | `us-east-1`, `us-west-2`, `eu-west-1`, one node per zone and one replica per region. The client uses the 3 nodes in its own region |

The sidecars add 500 µs one-way delay between zones and 30 ms between regions.
YCSB runs with 8 concurrent connections.

## Running experiments

Start Docker Desktop, then run from the repository root:

```powershell
python run/run.py smoke                                  # short check: config 2, mix A
python run/run.py single 2 A                             # one full run
python run/run.py single 3 B --repeat 2
python run/run.py matrix                                 # configs 1-6 x mixes A, B, C x 3 repeats
python run/run.py matrix --configs 2 4 --mixes A --repeats 1
```

`smoke`, `single` and `matrix` also accept `--warmup`, `--duration` and `--idle`
(seconds; defaults 300, 300 and 60 for full runs), and `--keep` to leave the
cluster running afterwards. A full matrix takes several hours.

Each run:

1. Starts a fresh cluster. Long-running clusters got steadily slower, so every run
   gets a new one (details in `NOTES.md`).
2. Loads the data.
3. Runs a 5-minute warm-up, which is thrown away. A new cluster does about 4
   minutes of startup work that would otherwise inflate cross-zone traffic.
4. Measures for 5 minutes.
5. Measures 60 seconds with no workload. This is the cluster's background
   traffic, which the analysis subtracts.

Results are written to `results/raw/<run_id>/` (for example
`results/raw/cfg2_A_r1/`) and the cost totals are printed at the end of each run.
`results/raw/` is a working folder: move a finished set of runs into a dated
folder such as `results/11-25 results/` before committing it.

Any run replaces the local `crosszone` Docker cluster and its data. Don't start
a second run while one is in progress.

To recalculate the cost of a saved run:

```powershell
python cost_calc.py "results/11-25 results/cfg2_A_r1_20261125-025310/traffic.csv"
```

## TPC-C

YCSB is the default. Add `--workload tpcc` to run TPC-C instead:

```powershell
python run/run.py smoke --workload tpcc
python run/run.py single 2 --workload tpcc
python run/run.py single 4 --workload tpcc --warehouses 10
python run/run.py matrix --workload tpcc --configs 1 2 3 4 6
```

TPC-C has no A/B/C mix, so leave the mix (and `--mixes`) out. Run ids and the
`mix` column in summary.csv say `tpcc` instead (for example `cfg2_tpcc_r1`), and
the `warehouses` column records the data size. The output files are the same as
for YCSB.

- `--warehouses` sets how much data is loaded (default 5, about 500 MB, about 3
  minutes to load; 10 takes about 6). Data is loaded with `--data-loader=INSERT`
  because the default IMPORT runs out of memory on these small nodes.
- The workload runs 8 workers with `--wait=false`, meaning no think or keying
  time. Like YCSB, it is a closed loop running as fast as it can, so the tpmC
  printed in workload.log is not a valid TPC-C result.
- One operation in `ops_total` is one TPC-C transaction of any type. Transactions
  contain many statements, so compare savings percentages with YCSB, not dollar
  amounts.
- Configs 4 and 6 apply their lease preferences to the whole `tpcc` database.
  Config 5 is skipped because follower reads only work for read-only
  transactions.

## Zone-failure benchmark

```powershell
python run/zone_failure.py                                 # all configs, mixes A-C, 3 repeats, 10-minute outages
python run/zone_failure.py --configs 2 3 --mixes C --repeats 1
python run/zone_failure.py --outage 60                     # 1-minute outages
python run/zone_failure.py --zone us-east-1a               # fail the client's own zone
```

Each case starts a fresh cluster, runs a healthy period, kills every database
container in one zone, waits for the outage (`--outage`, default 600 seconds),
restarts the containers and measures recovery. By default each outage also gets
a no-outage control run on its own fresh cluster (`--no-control` skips it).
Config 5 only runs mix C.

By default the runner fails another zone in the client's region:

- Config 1 loses all nine nodes, because they are all in one zone.
- Configs 2-5 lose the three nodes in `us-east-1b`.
- Config 6 loses one node in `us-east-1b`, since it has one node per zone.

A 10-minute outage is longer than CockroachDB's 5-minute
`server.time_until_store_dead`, so these runs show re-replication. The 1-minute
runs do not.

Each batch goes to `results/zone_failure/<timestamp>/`. To replace a batch, pass
its name: `python run/zone_failure.py --overwrite 20261127-052148`. The
replacement contains only the runs requested. Finished batches were then sorted
by hand: the 1-minute outage runs are in the timestamp folders at the top of
`results/zone_failure/`, and `results/zone_failure/config <n>/` holds that
config's 10-minute outage runs and its 1-minute no-outage controls. The
10-minute outages were run without controls.

Each case folder contains:

- `events.csv`: Docker command start and end times and the failed zone.
- `intervals.csv`: YCSB's one-second throughput, errors and p50/p95/p99 per
  operation type. `boundary` marks samples that straddle a phase.
- `phases.csv`, with a `traffic.csv` and `cost.csv` for each phase (healthy,
  kill, outage, start, recovery).
- `availability.csv`, `phase_metrics.csv` and related files from
  `run/zone_failure_metrics.py`: a SQL read probe about once a second (1.5 s timeout), recovery times
  and range snapshot (re-replication) bytes.
- `workload.log` and `workload-errors.log`: raw client output.

Phase boundaries come from reading the agents one after another, so they are
approximate. Cost per million operations is blank for phases where no operation
succeeded.

To summarize every batch into two tables in `results/analysis/`:

```powershell
python analysis/zone_failure_table.py
```

`zone_failure_10min.csv` has downtime, recovery time and re-replication MB for
the 10-minute outages. `zone_failure_1min.csv` has throughput during the outage
and recovery time for the 1-minute outages, compared against their controls.
Both give the mean, min and max over repeats. When a case was run in more than
one batch, the newest batch is used.

## AWS validation

`aws/` runs configs 2 and 3 with YCSB on four EC2 instances: three database hosts
in three real availability zones and one client. Setup, security notes and
commands are in [aws/README_AWS.md](aws/README_AWS.md). Results are in
`results/aws/`, and `analysis/analysis.py` compares them with the laptop runs.

## Analysis and figures

Run these from the repository root after the results are in place:

```powershell
python analysis/analysis.py           # YCSB and AWS tables -> results/analysis/
python analysis/tpcc_table.py         # TPC-C tables -> results/analysis/tpcc/
python analysis/zone_failure_table.py # zone-failure tables -> results/analysis/
python analysis/charts.py             # cost per million operations
python analysis/charts2.py            # p99 latency
python analysis/charts3.py            # cost and latency together
python analysis/savings_chart.py      # savings vs. config 2, by mix
python analysis/tpcc_chart.py         # TPC-C savings vs. config 2 -> results/figures/tpcc/
python zone_failure_plots.py          # 1-minute zone-failure charts
```

`analysis.py` removes background traffic as follows: the idle window gives a
cost per second, that rate times the measured window's length is subtracted from
the run's cost, and the rest is divided by the number of operations. Run
`analysis.py` before `charts.py`, `charts3.py` and `savings_chart.py`, which
read its `summary.csv` and `savings.csv`.

The charts in `results/figures/zone_failure/10_min_outages/` and
`results/figures/aws/` were generated outside these scripts. No script in the
repository regenerates them yet.

## Results folders

| Folder | Contents |
| --- | --- |
| `results/11-25 results/` | Main YCSB dataset: configs 1-6, 3 repeats |
| `results/12-13 tpcc results/` | TPC-C: configs 1-4 and 6, 3 repeats, 5 warehouses |
| `results/zone_failure/` | Zone-failure batches (see above) |
| `results/aws/` | EC2 runs of configs 2 and 3 |
| `results/analysis/` | Tables produced by the analysis scripts |
| `results/figures/` | Charts. The four PNGs at the top level are current |
| `results/10-30 results (old)/` | Superseded. These runs reused one cluster and drifted slower over time |
| `results/figures/all_six_configs/`, `first_three_configs/` | Older charts. They include background cost or older data |

## How cost is measured

Every cluster member (9 nodes and the client) shares its network with a netagent
container. Netagent counts bytes sent to each other member with iptables, split
by traffic class:

- `sql`: client to database.
- `rpc`: database to database.

Only the sender's counters are used, so no byte is counted twice. `cost_calc.py`
prices the traffic at AWS rates:

| Traffic | Price |
| --- | --- |
| Same zone | Free |
| Cross-zone | $0.02 per GB: $0.01 for sending and $0.01 for receiving |
| Cross-region (between the regions used here) | $0.02 per GB |

1 GB is 1,073,741,824 bytes. The cost covers data transfer only, not compute or
storage.

CockroachDB's own counters (`attribution.csv`) split traffic into Raft,
forwarding and snapshots. They count bytes before compression, about 2.7 times
what the wire carries, so they are used for shares, not dollars.

Limitations:

- Everything except `aws/` runs on one machine, so delays are simulated and
  throughput is limited by the laptop.
- There is a single client in one zone.
- Background removal assumes the idle minute after a run matches the background
  during it.

## Output files

Each run folder contains `traffic.csv`, `attribution.csv`, `summary.csv`,
`cost.csv`, `workload.log` and an `idle/` folder.

### traffic.csv

One row per sender, receiver and traffic class. Bytes are counted at the sender
only, so summing rows never double-counts.

| Column | Meaning |
| --- | --- |
| `run_id` | Which run |
| `from_node`, `from_zone`, `from_region` | Member that sent the bytes |
| `to_node`, `to_zone`, `to_region` | Member that received them |
| `class` | `sql` = client to and from database, `rpc` = database to and from database, `other` = anything else |
| `bytes` | Bytes sent during the measured part of the run |
| `cross_zone` | `1` if sender and receiver are in different zones, else `0` |
| `cross_region` | `1` if they are in different regions, else `0` |

### attribution.csv

CockroachDB's own byte counters, split by cause. One row per node per counter,
sending side only.

| Column | Meaning |
| --- | --- |
| `run_id` | Which run |
| `node`, `zone`, `region` | Node that counted the bytes |
| `mechanism` | `raft` = replicating writes, `forwarding` = gateway to and from leaseholder, `snapshot` = copying a whole range |
| `scope` | `cross_zone` or `cross_region` |
| `metric` | CockroachDB's name for the counter |
| `bytes` | Bytes counted during the measured part of the run |

### summary.csv

One row per run.

| Column | Meaning |
| --- | --- |
| `run_id`, `config`, `preset`, `mix`, `repeat` | Which experiment (`mix` is `tpcc` for TPC-C) |
| `started` | Start date and time |
| `warmup_s`, `duration_s` | Seconds of warm-up (thrown away) and of measurement |
| `metered_s` | Seconds the byte counters actually ran: the measurement plus the time spent reading them |
| `concurrency` | YCSB connections or TPC-C workers |
| `warehouses` | TPC-C warehouses. Blank for YCSB |
| `targets` | Number of nodes the client connected to |
| `lease_zones_start`, `lease_zones_end` | Zone of each range's leaseholder just before and just after measuring. Leases can move during a run |
| `follower_reads` | Reads served by a replica that isn't the leaseholder. Tens to a few hundred in most runs; hundreds of thousands in config 5 |
| `elapsed_s`, `errors`, `ops_total`, `ops_per_sec` | Workload totals |
| `avg_ms`, `p50_ms`, `p95_ms`, `p99_ms`, `pmax_ms` | Latency in milliseconds |

### cost.csv

One row per destination category and traffic class. Written by `cost_calc.py`.

| Column | Meaning |
| --- | --- |
| `category` | `same_zone`, `cross_zone`, `cross_region` or `total` |
| `class` | `sql`, `rpc`, `other` or `all` |
| `traffic_bytes`, `traffic_gb` | Bytes sent |
| `estimated_cost_usd` | AWS data-transfer cost for those bytes |
| `operations` | Operations in the measured run (from summary.csv) |
| `cost_per_million_ops_usd` | `estimated_cost_usd` / `operations` × 1,000,000 |

The row with `category` = `total` and `class` = `all` is the whole run's cost.
It includes background traffic. Use `analysis/analysis.py` for the
workload-only figure.

### idle/

The same counters, measured for 60 seconds after the workload stops. This is
traffic the cluster sends on its own, such as liveness heartbeats and internal
monitoring. It costs money per second, not per operation.

| File | Meaning |
| --- | --- |
| `idle/traffic.csv`, `idle/attribution.csv` | Same columns as above, for the idle period |
| `idle/summary.csv` | `run_id`, `phase` (`idle`), `started`, `duration_s` |
| `idle/cost.csv` | Same columns as cost.csv. `operations` and `cost_per_million_ops_usd` are blank |

## Tests

```powershell
python -m unittest test_cost_calc test_workflow aws/test_aws_runner.py
```

The tests fake Docker, so they don't need a running cluster. `test_cost_calc.py`
checks the pricing and the cost report. `test_workflow.py` checks that a run and
a matrix write the expected files and costs. `aws/test_aws_runner.py` covers the
AWS harness.

## Known issues

- `run/zone_failure_metrics.py` reads range placement from
  `ycsb.public.usertable`, so the zone-failure runner only supports YCSB.
