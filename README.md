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