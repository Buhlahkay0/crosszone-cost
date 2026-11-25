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
| `concurrency` | Connections the client used |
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
