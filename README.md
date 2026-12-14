Run an experiment from the project directory with Docker Desktop running:

```powershell
python3 run/run.py smoke
python3 run/run.py single 2 A
python3 run/run.py matrix
```

Use `smoke` for a short check, `single` for one experiment, or `matrix` for all
configured experiments. After each measured run, `run.py` automatically prints
the cost totals and saves `cost.csv` alongside that run's `traffic.csv`,
`attribution.csv`, `summary.csv`, and `workload.log` under `results/raw/<run_id>/`.

Every run starts a fresh cluster due to a weird issue where it seems like clusters
slow down the longer they are up. Each run then goes: load data, warm-up (5 min, thrown away. New clusters are busy with
startup work for the first 4-ish mins),
measured run, and an idle period with no workload, saved in `results/raw/<run_id>/idle/`.

The cost report contains traffic in GB, estimated AWS data-transfer cost in USD,
and cost per million measured workload operations. Latency remains in the same
run's `summary.csv`. Missing or zero operation counts leave the cost-per-million
field blank. No separate command is needed to calculate costs for new runs.

To recalculate an existing saved run, use
`python3 cost_calc.py results/raw/cfg2_A_r1/traffic.csv`.

## TPC-C

YCSB is the default. Add `--workload tpcc` to any command to run TPC-C instead:

```powershell
python3 run/run.py smoke --workload tpcc
python3 run/run.py single 2 --workload tpcc
python3 run/run.py single 4 --workload tpcc --warehouses 10
python3 run/run.py matrix --workload tpcc --configs 2 3 4 --repeats 1
```

TPC-C has no A/B/C mix, so leave out the mix (and `--mixes`). In its place, run
ids and summary.csv's `mix` column say `tpcc`, e.g. `results/raw/cfg2_tpcc_r1/`,
and summary.csv's `warehouses` column gives the data size (blank for YCSB). The
output files are the same as for YCSB.

- `--warehouses` sets how much data is loaded and used (default 5, about 500 MB,
  about 3 minutes to load. 10 takes about 6 minutes). Data is loaded with
  `--data-loader=INSERT`, since the default IMPORT runs out of memory on these small nodes.
- The workload runs 8 workers (same as YCSB's concurrency) with `--wait=false`,
  i.e. no TPC-C think/keying time, so it is a closed loop like YCSB rather than
  spec-paced. tpmC in workload.log is therefore not a valid TPC-C result.
- One operation in `ops_total` and cost per million operations is one TPC-C
  transaction of any type (newOrder, payment, orderStatus, delivery, stockLevel).
  These are multi-statement transactions, so per-op costs are not directly
  comparable to YCSB's single-row operations.
- Configs 4 and 6 pin leases for the whole `tpcc` database rather than
  `ycsb.usertable`. Config 5 is skipped: follower reads make every transaction
  read-only, and TPC-C writes.

The full TPC-C matrix (configs 1–4 and 6, 3 repeats) is in `results/12-13 tpcc results/`.
`python3 analysis/tpcc_table.py` turns it into the same cost, savings and latency
tables as the YCSB analysis (background removed), in `results/analysis/tpcc/`.

## Zone-failure benchmark

```powershell
python run/zone_failure.py
python run/zone_failure.py --mixes C --repeats 1
python run/zone_failure.py --configs 2 3 4 5 6 --zone us-east-1a
```

The first command runs workloads A, B, and C with three repeats for each of the
six configurations, with a fresh cluster for both the outage and its no-outage
control. Config 5 always skips A and B. As with the regular runner, this replaces the local `crosszone` Docker
cluster and its data. The workload client and network agents remain running while
the database containers in the selected zone are killed and restarted.

By default the runner selects another zone in the client's region when available.
Config 1 loses all nine database nodes in its only zone. Configs 2–5 lose three nodes in
`us-east-1b`. Config 6 loses one node in `us-east-1b`, since it has one node per
zone. Pass `--zone us-east-1a` to test the loss of the client's SQL endpoints.
The workload client remains available to observe the outage in that scenario.

Results go to `results/zone_failure/<timestamp>/`. To replace an existing batch,
pass its folder name to `--overwrite`:

```powershell
python run/zone_failure.py --overwrite 20261127-052148
```

This replaces the entire named batch after all requested runs succeed. If you
select only some configurations, the replacement will contain only those runs.

Each case includes:

- `events.csv` with Docker command start and end times and the selected zone.
- `intervals.csv` with YCSB's per-operation one-second throughput, reported errors,
  and p50/p95/p99. These are interval percentiles. `boundary` marks samples that
  straddle a phase window.
- `phases.csv` with traffic snapshot timings and estimated operations from complete
  workload intervals. Each phase also gets its own `traffic.csv` and `cost.csv`,
  including the transitions when containers are killed or restarted.
- `workload.log` and `workload-errors.log` with the raw client output.

Phase costs use outbound byte counter deltas. Snapshots read the agents in sequence,
so phase boundaries use approximate snapshot midpoints. Cost per million operations
uses the rounded one-second throughput samples and is blank when no operations
succeed. Compare the workload intervals against the event timestamps for recovery.

`python3 analysis/zone_failure_table.py` summarizes all batches (mean, min and max
over repeats; the newest batch wins when a case was run twice) into two tables in
`results/analysis/`: `zone_failure_10min.csv` (downtime, recovery time and
re-replication MB for the 10-minute outages) and `zone_failure_1min.csv` (outage
throughput and recovery time for the 1-minute outages, compared with their controls).

## traffic.csv
 
One row per sender -> receiver -> traffic type. Bytes are counted at the **sender only**, so summing rows never double-counts.
 
| Column | Meaning |
| --- | --- |
| `run_id` | Which run |
| `from_node`, `from_zone`, `from_region` | Machine that sent the bytes |
| `to_node`, `to_zone`, `to_region` | Machine that received them |
| `class` | `sql` = app to and from database, `rpc` = database to and from database, `other` = anything else |
| `bytes` | Bytes sent during the measured part of the run |
| `cross_zone` | `1` if sender and receiver are in different zones, else `0` |
| `cross_region` | `1` if they are in different regions, else `0` |

## attribution.csv

CockroachDB's own byte counters, split by cause. One row per node per counter, sending side only.

| Column | Meaning |
| --- | --- |
| `run_id` | Which run |
| `node`, `zone`, `region` | Node that counted the bytes |
| `mechanism` | `raft` = replicating writes, `forwarding` = gateway to and from leaseholder, `snapshot` = copying a whole range |
| `scope` | `cross_zone` or `cross_region` |
| `metric` | CockroachDB's name for the counter |
| `bytes` | Bytes counted during the measured part of the run |

Counts are before compression, so they add up to more than traffic.csv. Use them for shares, not dollars.
 
## summary.csv
 
One row per run
 
| Column | Meaning |
| --- | --- |
| `run_id`, `config`, `preset`, `mix`, `repeat` | Which experiment |
| `started` | start date/time |
| `warmup_s`, `duration_s` | Seconds of warm-up (thrown away) and measurement |
| `metered_s` | Seconds the byte meters actually ran: the measurement plus a few seconds spent reading the meters |
| `concurrency` | Connections the client used (TPC-C workers) |
| `warehouses` | TPC-C warehouses loaded and used. Blank for YCSB |
| `targets` | Number of nodes the client talked to |
| `lease_zones_start`, `lease_zones_end` | Zone of each table range's leaseholder just before and just after measuring, e.g. `us-east-1a us-east-1a us-east-1b`. Leases can move during a run |
| `follower_reads` | Reads answered by a copy that isn't the leaseholder during the measured run. Should be 0 except in config 5 |
| `elapsed_s`, `errors`, `ops_total`, `ops_per_sec` | Stuff done |
| `avg_ms`, `p50_ms`, `p95_ms`, `p99_ms`, `pmax_ms` | Latency in milliseconds |

## cost.csv

One row per where-the-bytes-went (`category`) and traffic type (`class`). Written by `cost_calc.py`.

| Column | Meaning |
| --- | --- |
| `category` | `same_zone`, `cross_zone`, `cross_region`, or `total` |
| `class` | `sql`, `rpc`, `other` (same meaning as in traffic.csv), or `all` |
| `traffic_bytes`, `traffic_gb` | Bytes sent |
| `estimated_cost_usd` | AWS data-transfer cost for those bytes |
| `operations` | Operations in the measured run (from summary.csv) |
| `cost_per_million_ops_usd` | `estimated_cost_usd` / `operations` × 1,000,000 |

The row with `category` = `total` and `class` = `all` is the whole run's cost.

## idle/

The same meters, measured after the workload stops, with no workload running.
This is the traffic the cluster sends on its own (liveness heartbeats, etc.). It costs money per second, not per operation.

| File | Meaning |
| --- | --- |
| `idle/traffic.csv`, `idle/attribution.csv` | Same columns as above, for the idle period |
| `idle/summary.csv` | `run_id`, `phase` (`idle`), `started`, `duration_s` (seconds the meters actually ran) |
| `idle/cost.csv` | Same columns as cost.csv. `operations` and `cost_per_million_ops_usd` are blank |
