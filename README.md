Run an experiment from the project directory with Docker Desktop running:

```powershell
python3 run/run.py smoke
python3 run/run.py single 2 A
python3 run/run.py matrix
```

Use `smoke` for a short check, `single` for one experiment, or `matrix` for all
configured experiments. After each measured run, `run.py` automatically prints
the cost totals and saves `cost.csv` alongside that run's `traffic.csv`,
`summary.csv`, and `workload.log` under `results/raw/<run_id>/`.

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
 
## summary.csv
 
One row per run
 
| Column | Meaning |
| --- | --- |
| `run_id`, `config`, `preset`, `mix`, `repeat` | Which experiment |
| `started` | start date/time |
| `warmup_s`, `duration_s` | Seconds of warm-up (thrown away) and measurement |
| `concurrency` | Connections the client used |
| `targets` | Number of nodes the client talked to |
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
