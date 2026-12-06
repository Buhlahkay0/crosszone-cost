# Project notes (personal, not committed)

Things worth remembering about *why* the code is the way it is. The proposal
(`5144_Proposal.pdf`) is the source of truth for scope and schedule.

---

## 1. The drift problem (found Nov 9, in the Oct 30 results)

**What:** Every cluster got slower the longer it ran. The old `run.py` used one
cluster per config and ran repeat 1 (A, B, C), then repeat 2, then repeat 3 on it,
over about 55 minutes.

| Mix A, ops/sec | Repeat 1 | Repeat 2 | Repeat 3 |
|---|---|---|---|
| Config 1 | 1,647 | 621 | 405 |
| Config 2 | 934 | 933 | 406 |
| Config 3 | 1,397 | 626 | 481 |

p99 latency went the same way (config 1, mix A: 28 → 80 → 101 ms).

**Noise vs. drift:** Noise is random up and down, and averaging repeats cancels it.
Drift goes in one direction, so averaging doesn't help. Analogy: timing runners
on a track that gets muddier every lap.

**Why it matters:**
- Config 3's own repeats varied by $0.044 per million ops, but config 3 vs config 2
  differed by only about $0.011. Noise four times bigger than the effect.
- It inflates cost per operation: background traffic keeps flowing while
  operations slow down.
- It inflates p99 latency, one of the proposal's four metrics.

**Cause:** Unknown. But every *new* cluster started fast again, even two hours
into a back-to-back session. So it's most likely something building up inside a
running cluster (old row versions from updates, storage cleanup falling behind,
memory filling up), not the laptop overheating.

**Fix (Nov 9):** `run.py` starts a brand-new cluster for **every run**, so every
run happens on a young cluster. If repeats still vary a lot after this, dig into
the cause (watch `docker stats` across back-to-back runs).

---

## 2. Background traffic and the idle measurement

CockroachDB sends traffic even when nobody uses it:
- liveness heartbeats ("I'm alive" writes every few seconds),
- its own monitoring data (written into the database every 10 s),
- gossip between nodes.

That's a **per-second** cost, but cost per million ops divides everything by
operations. So a slower run looks more expensive per operation. Evidence: config 2,
mix A was 2,693 cross-zone bytes/op at 934 ops/s, but 4,357 bytes/op at 406 ops/s.

**Fix (Nov 9):** After every measured run, `run.py` measures 60 s with no workload
and saves it in `results/raw/<run_id>/idle/`. That lets us report:
- **fixed cost**: $/hour to keep the cluster running (idle), and
- **variable cost**: $/million ops from the workload (measured minus idle).

**Caveats:**
- An idle cluster sends slightly *less* background than a busy one, because idle
  ranges "quiesce" (stop their Raft heartbeats). So idle is a slight underestimate.
- Idle happens *after* the measured run on purpose. That keeps warm-up → measured
  run back-to-back, the same as in the Oct 30 runs.
- Matters most for config 6: 60 ms round trips mean low throughput, so lots of
  background per op.

---

## 3. Config 3 (locality-aware routing): what it saves and why

*(I first explained this wrong, then corrected it.)*

A request can cross zones in two places:
1. **client → gateway**: config 2 picks any of 9 nodes, so 2/3 of the time.
   Config 3 never crosses here.
2. **gateway → leaseholder**: in config 2, ~2/3 of requests. In config 3 it's a
   lottery per range: if a range's lease is in zone a, its requests never cross;
   if not, *every* request to it crosses. Routing doesn't decide where leases
   are. (Corrected Nov 24, see section 9. I used to say "~2/3 in both configs".)

So config 3 can only remove the `sql` slice of the bill. Oct 30 data, mean $ per
million ops:

| | Mix A | Mix B | Mix C | `sql` share (config 2) |
|---|---|---|---|---|
| Config 2 | 0.065 | 0.058 | 0.052 | 15–33% |
| Config 3 | 0.054 | 0.047 | 0.044 | 0% |

About 15–17% cheaper, but within the drift noise. **The `sql` share in config 2
is the ceiling on what any client-side routing trick can save.**

---

## 4. sql/rpc split in cost.csv (committed Nov 9)

- `cost.csv` went from 4 rows to 16 (category × class). Filter `class == "all"`
  to get the old 4 rows. **Tell Ryota.**
- Why: each config attacks a different hop. The split shows which hop got cheaper.

```
client ──sql──▶ gateway ──rpc──▶ leaseholder ──rpc (Raft)──▶ 2 other copies
   hop 1: config 3     hop 2: configs 4, 5        hop 3: nothing (except fewer copies)
```

---

## 5. Attribution: splitting `rpc` into causes (added Nov 9)

**Problem:** iptables sorts by IP and port. Raft and gateway forwarding both use
port 26357, so iptables can't tell them apart.

**Solution:** CockroachDB keeps its own byte counters per cause, with the
cross-zone part labeled separately. They're **missing from the public v25.2
metrics docs page**, but exist in the v25.2.4 source
(`docs/generated/metrics/metrics.html` and `pkg/kv/kvclient/kvcoord/dist_sender.go`).

| Cause | Counter (dots become underscores on `/_status/vars`) |
|---|---|
| Raft replication | `raft.sent.cross_zone.bytes` (also `.cross_region.`) |
| Gateway → leaseholder | `distsender.batch_requests.cross_zone.bytes` + `distsender.batch_responses.cross_zone.bytes` |
| Snapshots (copying whole ranges, e.g. after a zone dies) | `range.snapshots.cross-zone.sent-bytes` (hyphens!) |

- Needs `region` **and** `zone` in each node's `--locality`, set the same way on
  every node. `cluster.py` already does this.
- Only "sent" counters are used, like traffic.csv, so nothing is counted twice.
- They only ever go up and can't be zeroed, so `run.py` reads them before and
  after and subtracts.
- They're read with `wget` from inside each node's netagent over `localhost`, so
  reading them doesn't create cross-zone traffic that iptables would count.

**How it fits together:**
```
iptables rpc cross-zone bytes  (on the wire = what AWS bills)
  = raft + forwarding + snapshot   (CockroachDB counters)
  + leftover                       (packet headers, gossip, connection heartbeats, ...)
```
Leftover should be a bit above zero. If it's negative, a counter name or label is
wrong.

**Caveats:**
- CockroachDB counts message bytes, iptables counts packets. A 100-byte Raft
  message is roughly 160 bytes on the wire. AWS bills the headers, so leftover is
  a real cost.
- Background KV traffic (liveness, monitoring data) shows up inside raft and
  forwarding too. The idle measurement separates it.
- The two windows aren't identical. Reading the meters takes a few seconds (one
  `docker exec` per machine), and the CockroachDB reads happen *inside* the
  iptables window. So iptables sees a few extra seconds of background, and
  leftover is very slightly overstated.
- Rates must divide by how long the **meters** ran, not how long the workload or
  sleep ran. For a 60 s idle, the ~5 s of reading would otherwise overstate
  background by ~8%. `run.py` times this window and saves it as `metered_s`
  (summary.csv) and `duration_s` (idle/summary.csv). *(Caught by the offline
  test on Nov 9.)*
- Background to subtract from a measured run = idle bytes/s × the run's `metered_s`.

**"Read traffic" (proposal's 3rd category):** not a separate mechanism in
CockroachDB. Reads only produce forwarding (+ sql). Writes produce forwarding
**and** Raft. So read vs write comes from comparing mixes: in mix C (100% reads),
Raft should be near background level. → **Team should agree this is how we
report "read traffic".**

**Why it was worth doing:** It's the only direct test of the main hypothesis
("Raft is 70–78% of cross-zone bytes, and irreducible"). It's needed for the
Nov 16 re-replication bytes (snapshot counter). It shows *why* configs 4 and 5
save money. It turned out cheap because the counters already exist.

---

## 6. Smoke test findings (Nov 9, `results/raw/cfg2_A_r1_20261109-151310/`)

The plumbing works: every file was written, all 12 counters exist on v25.2.4 with
the names in `CRDB_COUNTERS`, and each appears on **exactly one line** per node,
so there's no double counting from labels. But two real problems showed up.

### Problem 1: compression. CockroachDB's counters exceed the wire bytes

The sanity check came out **negative**: CockroachDB counted 1.44× more cross-zone
bytes than iptables saw on the wire (leftover −24.5 MB).

**Cause (confirmed in the v25.2.4 source):** node-to-node messages are compressed
with **snappy** by default (`COCKROACH_ENABLE_RPC_COMPRESSION`, default `true`,
in `pkg/rpc/settings.go`; there's no cluster setting for it). The counters record
each message's size *before* compression (`req.Size()`, `ba.Size()`, `br.Size()`),
while iptables sees the compressed bytes actually sent.

- Snappy finds repeated byte sequences and replaces them with short references.
  It's fast but only saves a lot on repetitive data.
- Different traffic compresses differently:
  - measured run (mostly YCSB writes): counted/wire = **1.36×** on roach2, the node sending most Raft
  - idle cluster at ~4 min old (mostly CockroachDB's own data): **2.73×**
- So we **can't subtract** counters from wire bytes, and "leftover" is
  meaningless while compression is on.
- Also from the source: the Raft byte count is recorded *before* the message is
  queued, so a message dropped from a full send queue is still counted. That's a
  small extra overcount.

### Problem 2: a fresh cluster is busy for its first few minutes

Idle traffic (no workload) on the smoke test's cluster:

| Cluster age | rpc cross-zone on the wire |
|---|---|
| ~1.5 min (smoke's idle period) | 1,482 KB/s |
| ~4 min (extra 30 s reading) | 614 KB/s |

Still dropping. Raft traffic is concentrated on 1–2 nodes (roach2, roach4), which
are probably leaseholders for system ranges. Likely causes are startup work (system
upgrades, stats, span configs) plus steady background (CockroachDB's own monitoring
data, which compresses very well).

**Why it matters:** with a fresh cluster per run, a 60 s warm-up means measuring
starts only ~70 s after startup, inside that busy period. **The drift fix created
a startup-noise problem.** We need a settle period, and we need to measure how
long it should be.

**Settle test result (Nov 9, 15:32–15:46):** fresh three-zone cluster, YCSB data
loaded, no workload, meters read about once a minute for 13.5 min.

| Cluster age (min) | 1.0 | 2.1 | 3.1 | 4.0 | 5.0 | 5.9 | 6.8 | 7.8 | 8.7 | 9.6 | 10.5 | 11.5 | 12.4 | 13.5 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Wire rpc cross-zone (KB/s) | 920 | 982 | 999 | 647 | 664 | 606 | 662 | 729 | 605 | 644 | 606 | 711 | 633 | 623 |

- **Settles at about 3.5–4 minutes.** After that it's flat at ~650 KB/s, bumping
  up a little when CockroachDB moves a range (snapshot at 7.8 min).
- The ~614 KB/s reading at "4 min, still dropping" from the smoke cluster was
  actually already the settled level.
- **Decision: warm-up 300 s** (5 min) for real runs. It covers the settle time
  with a minute of margin, because workload during warm-up might slow the startup
  work. Total load per cluster is still ~10 min, well under the ~20 min where drift
  showed up.
- Raw numbers: `settle.csv` in the Claude scratchpad (not in the repo).

**The settled background is big.** ~650 KB/s across zones, around the clock, with
zero users. That's ~56 GB/day, roughly **$1/day (~$30/month)** for an idle 9-node
cluster. During the Oct 30 config 2 runs (2.5–4 MB/s across zones), it was
**~16–26% of the bill**, and more for the slow drifted runs. So the "variable cost"
of the workload must subtract it (idle rate × `metered_s`). It compresses well
(counters show ~2.5× more than the wire), consistent with it being mostly
CockroachDB's own monitoring data. *Unverified idea for the report:* if it's
mostly the built-in time-series monitoring, that can be turned off
(`timeseries.storage.enabled`) when using external monitoring, which would be a
fixed-cost saving knob. Check `timeseries.write.bytes` before claiming this.

**Why background traffic crosses zones at all:** CockroachDB stores its own
housekeeping data *inside itself*, in system ranges: liveness records, its
monitoring time series, job records, table statistics, settings. Those ranges are
replicated across zones like user data, for the same fault-tolerance reason. Some
critical system ranges keep 5 copies instead of 3. So every internal write goes
through Raft across zones. On top of that, nodes gossip and heartbeat each other
directly. iptables can't tell housekeeping from workload, and it shouldn't: AWS
bills all of it. That's the reason for the idle measurement, which splits the
bill into fixed cost (housekeeping) and variable cost (workload). Rough size: at
~4 min old, idle was 614 KB/s across zones, about **$1/day** just to keep a 9-node
cluster alive. That number may still include startup noise.

**Idea considered: one long-settled cluster for all runs (Nov 9).** It avoids
paying the settle time on every run. The catch is that it probably brings drift
back. In the Oct 30 runs the *youngest* run on each cluster was always the fastest,
which points to drift coming from accumulated workload (e.g., old row versions
from updates) rather than just age, and settling doesn't undo that. Testing it
properly would take ~45 min of back-to-back runs on one cluster. Cheaper
alternative: let the warm-up run *during* the settle period, so the extra time per
run is only (settle − 60 s).

## 7. Run timing (real numbers from the smoke test)

- Smoke test total: **1 min 19 s**. Cluster ready in **10 s** (no old cluster to
  tear down).
- Reading meters adds ~7–11 s per measured period.
- Full run estimate: ~10 s start + ~15 s teardown of the previous cluster + 60 s
  warm-up + ~311 s measured + ~67 s idle ≈ **7.7 min**, *before* adding any settle
  period.
- Configs 2–3 (18 runs): ~2.3 h. Configs 1–3 (27 runs): ~3.5 h. A settle period
  adds (settle time × number of runs).

---

## 8. Open items

- [x] Smoke test: counter names exist, one line each per node. Leftover is
      **negative** because of compression (see section 6).
- [x] Compression decision (Nov 9): **option A**. Keep compression on (the default,
      so the dollars are realistic). Report the split by cause as shares of
      *message* bytes (pre-compression), and say so in the report. Optional later:
      a few compression-off runs to show how much compression saves.
- [x] Settle time measured: ~4 min. Warm-up → 300 s for `single` and `matrix`
      (done Nov 9; `smoke` stays at 10 s).
- [x] Removed the "leftover" warning. On the smoke run, the cause shares were
      raft 57%, forwarding 42%, snapshot 0%, with compression ~1.44×.
- [x] Simplified `run.py` (Nov 9): `start_meters()` / `stop_meters()` instead of
      `measure()` with a lambda; plain `split()` instead of a regex; 8 counters
      (dropped the unused "all" ones); removed the breakdown and idle-share
      printouts. Compute shares and the idle share in the Nov 30 analysis instead.
- [ ] Before the rerun: delete the smoke folder
      `results/raw/cfg2_A_r1_20261109-151310/`, and consider moving the Oct 30
      results aside so the new runs don't get `_<timestamp>` folder names.
- [ ] Rerun configs 2 and 3 (and optionally 1) with the new `run.py`.
- [ ] Price attribution in `cost.csv` (raft / forwarding / snapshot / leftover),
      once real numbers look sane. Could also be done in the Nov 30 analysis.
- [ ] Tell Ryota: `cost.csv` is 16 rows now.
- [ ] Team: agree how "read traffic" is reported.
- [ ] TPC-C isn't wired into `run.py` (proposal says TPC-C and YCSB).
- [ ] Configs 4–6 (due week of Nov 9), then zone failure (Nov 16). Config 4 code
      written Nov 24 (section 9), smoke test passed. Config 5 code written Nov 24
      (section 10), needs a smoke test. Both need full runs.

---

## 9. Leases and config 4 (step 0 test, Nov 24)

**Words:** the table is cut into **ranges**. Each range has 3 copies (one per
zone). One copy holds the **lease**: the **leaseholder** answers reads and
coordinates writes. A gateway forwards each request to the range's leaseholder.

**What we found on a live three-zone cluster:**
- YCSB loads 10,000 rows (`--insert-count` default), ~16 MB, into **one range**.
  Under load CockroachDB split it into **3 ranges** on its own (load-based splitting).
- **Leases move on their own** during a run (normal rebalancing). One went
  zone a → b → a in a few minutes with no pinning.
- So **config 3 is a lease lottery**. Likely why config 3 mix A was so noisy on
  Oct 30 ($0.028 vs $0.064 vs $0.072).
- Pinning works on v25.2.4 with **no license**. Leases moved in < 30 s, and a new
  range from a split followed the setting (it's on the table, not a range).
- Gotcha: `lease_preferences` alone is rejected ("can not be set unless the
  constraints are explicitly set as well"). Working statement:
  `ALTER TABLE ycsb.usertable CONFIGURE ZONE USING constraints = '[]', lease_preferences = '[[+zone=us-east-1a]]'`
  (`constraints = '[]'` = put copies anywhere, same as the default).

**Mix A, client on zone a, ~90 s each, bytes per op, idle subtracted, before compression:**

| Where the leases were | Forwarding | Raft |
|---|---|---|
| All in zone b (far) | ~1,540 B/op | ~340 B/op |
| 2 of 3 in zone a (normal config 3) | ~360 B/op | ~330 B/op |
| All in zone a (config 4) | ~0 | ~240 B/op |

- When leases were far, the extra forwarding came from roach1–3 (the gateways).
  That's exactly the hop pinning removes. Raft doesn't care where the lease is.
- Idle background was big: forwarding 663 KB/s, Raft 1,493 KB/s (pre-compression).
  At ~770 ops/s that's more than the workload's own bytes per op.
- **Unexplained:** throughput fell to ~435 ops/s in the pinned-to-a phase (vs ~770).
  One 90 s sample on a ~25-min-old cluster, so maybe drift. Watch it in full runs.
- Node IDs don't match roach names (node 7 = roach8, node 8 = roach5). Use
  `crdb_internal.gossip_nodes` to map them.

**What changed in `run.py`:** config 4 = config 3 + `setup_sql` (the statement
above, run before warm-up). Every config now saves `lease_zones_start` /
`lease_zones_end` in summary.csv, so cheap or expensive config 2/3 runs can be
explained by where the leases were.

**Limitation for the report:** one client in zone a is pinning's best case. Users
in zones b and c would have every request forwarded to zone a.

---

## 10. Config 5: follower reads (code written Nov 24)

**Idea:** normally only the leaseholder answers reads. With **follower reads**, any
copy can answer if the read is OK with slightly old data. Every range has a copy
in every zone, so reads from zone a never cross zones, wherever the leases are.
Writes still go to the leaseholder.

**Config 5 = config 2 + follower reads** (client talks to all 9 nodes, no pinning).
Compare it with config 2: the only difference is follower reads.

**First try failed (smoke test, Nov 24):** I first built it as config 3 + follower
reads, switched on with `ALTER ROLE ALL SET default_transaction_use_follower_reads = on`.
Two problems:
1. **The setting never reached the workload.** It was saved
   (`system.database_role_settings`), but a new `root` session still showed `off`.
   `ALTER ROLE ALL` doesn't apply to root, and the workload connects as root.
   Only 8 follower reads were counted (CockroachDB's own).
2. **With config 3 routing, follower reads would have had nothing to do.** A
   follower read only counts when a copy that *isn't* the leaseholder answers.
   The client only talks to zone a, and the leases kept landing in zone a on
   their own, so the nearest copy *was* the leaseholder. Config 5 would have
   looked the same as config 3 ("follower reads do nothing", which is misleading).

**Fix:**
1. Put the setting in the client's connection URLs:
   `&options=-c%20default_transaction_use_follower_reads%3Don` (`url_options` in
   `CONFIGS`). It's URL-encoded: `%20` = space, `%3D` = `=`, so it really says
   `options=-c default_transaction_use_follower_reads=on`. Tested: a root session
   opened that way shows `on`.
2. Use config 2 routing (all 9 nodes). Gateways are in every zone, so ~2/3 of
   reads start in a zone without the leaseholder no matter where the leases
   are. No lottery, and the counter is real proof (mix A: ~1/3 of operations).
   Also closest to "readers in every zone", which is what follower reads are for.

**Second try failed too, differently:** with the setting really on, mix A crashed in
the warm-up: `cannot execute UPDATE in a read-only transaction`. The docs make it
sound like only read-only transactions are affected, but in practice every
transaction becomes "read the past", and you can't write to the past. A real app
would turn follower reads on only for its read queries; YCSB can't do that per query.
Also saw `relation "usertable" is offline: importing`: reading 4.2 s in the past,
right after loading, sees the table mid-load.

**Decision (Nov 24): config 5 runs mix C only** (`"mixes": ["C"]` in CONFIGS;
`matrix` skips A/B for it, `single 5 A` refuses). Mix C is the read-heavy case
the proposal's claim is about ("up to ~75% savings"). Rejected: two workloads at
once (reads with follower reads + updates without), more code and the ratio
wouldn't match YCSB's mixes. Plus `time.sleep(10)` at the end of `start_cluster`,
after loading data: follower reads look 4.2 s into the past, and right after loading
that past still shows the table mid-load. It runs for all configs (simpler, and
the 5 min warm-up dwarfs it).
Report: config 5 has no A/B numbers because follower reads can't share a
connection with writes in CockroachDB.

There's no cluster-wide version of the setting (checked `SHOW ALL CLUSTER SETTINGS`).
Measured staleness: `now() - follower_read_timestamp()` = **4.2 s**.

**Exact vs bounded staleness (differs from the proposal's wording):**
- The setting gives **exact staleness**: reads at a fixed point in the past
  (`follower_read_timestamp()`, at least ~4.2 s behind per the docs).
- CockroachDB's **bounded staleness** is a different feature: written into each
  query (`AS OF SYSTEM TIME with_max_staleness('10s')`), no setting turns it on.
  The built-in YCSB workload can't change its queries, so we use exact staleness
  and say so in the report.

**Proof it worked:** every run now saves `follower_reads` in summary.csv
(CockroachDB's `follower_reads_success_count`, after minus before, all nodes).
Should be 0 in configs 1–4.

**Skipped a step 0 test on purpose.** The smoke test caught the root problem
instead, which is the kind of thing step 0 was for. Licensing: docs don't say;
the smoke test with the fix settles it (a high count = works).

**Expected vs config 2 (mix C):** gateway → leaseholder disappears (~2/3 of reads
should be counted as follower reads). Still there: client → gateway (crosses 2/3
of the time, same as config 2). Proof of a working run: `follower_reads` ≈ 2/3 of `ops_total`.

**Smoke test passed (Nov 24, `cfg5_C_r1`, 60 s warm-up / 30 s measured):**
110,071 follower reads out of 138,511 ops (79%, a bit above my 2/3 guess, not
explained yet), 0 errors, p99 10 ms. **So follower reads work with no license.**
Workload forwarding ≈ 30 B/op (measured 535 KB/s vs 389 KB/s idle). With reads
local, the `sql` hop (client → gateway) is now most of the bill: sql $0.0102 vs
rpc $0.0031 per million ops. Young cluster, so don't use these as real numbers.

---

## 11. Config 6: three regions (code written Nov 24)

**Setup:** `three-region` preset (Nipun's): roach1–3 in us-east-1 (zones a/b/c),
roach4–6 in us-west-2, roach7–9 in eu-west-1. 30 ms one-way delay between regions
(~60 ms round trip), 500 µs between zones. client1 is in us-east-1a.

**Config 6 = three-region + client talks to its own region** (roach1–3, one per
zone). New `targets: "region"` option in `target_nodes`. Like a real app server:
it connects to the database in its own region, not across an ocean.

**What changes:** with 3 copies, CockroachDB puts one in each region, so the
cluster survives losing a whole region. But every write's Raft now crosses
regions (2 copies far away), and a write waits ~60 ms for one far copy to answer.

**Price:** cross-region is $0.02/GB (sender pays out, inbound free), cross-zone is
$0.01 + $0.01. **Same price per byte.** So config 6 should cost about the same per
byte as three-zone; the price of surviving a region is mostly **latency** (and
lower throughput), not dollars. That's the point to make in the report.

**Leases pinned to us-east-1 (decided Nov 24):** the first smoke test (unpinned) had a
lease move from us-east-1a to **eu-west-1c mid-measurement**, so every request to
that range crossed the ocean. Fix: `setup_sql` = config 4's statement with
`'[[+region=us-east-1]]'`. Copies still go one per region, so it still survives
losing a region. Real multi-region setups do the same ("primary region").
Also makes config 4 vs config 6 a clean comparison: both pin leases near the
client; the only difference is zones vs regions.

**Smoke tests (mix A, 60 s warm-up / 30 s measured, young clusters):**

| | Config 4 (zones) | Config 6, unpinned | Config 6, pinned |
|---|---|---|---|
| Throughput | ~1,017 ops/s | 61 ops/s | 215 ops/s |
| p50 / p99 | 5 / 61 ms | 193 / 252 ms | 55 / 117 ms |
| $ per million ops | 0.041 | 0.48 | 0.16 |
| Leases (end) | zone a | one in eu-west-1c | us-east-1 |

- Slower because every write waits ~60 ms for a copy in another region, and
  YCSB's popular rows make requests queue behind those slow writes.
- Idle background (unpinned run): ~1,130 KB/s, ~$1.82/day. At low throughput that's
  most of the per-op cost, so subtracting idle matters even more here.

**Full runs (Nov 25): background is most of the cross-region cost.** The workload is
so slow that the background traffic makes up most of each operation's cost. So
config 6's raw $ per million ops look worse than they really are. Subtracting the
idle traffic, which is the Nov 30 analysis step, will change config 6's numbers more
than any other config's.

| Run | Cross-region while running | With no workload (share) |
|---|---|---|
| cfg6_A_r2 | 865 KB/s | 800 KB/s (92%) |
| cfg6_B_r2 | 775 KB/s | 679 KB/s (88%) |
| cfg6_C_r2 | 661 KB/s | 653 KB/s (99%) |

---

## 12. Overnight batch (Nov 25)

`matrix --configs 1 2 3 4 5 6` finished configs 1–4 (36 runs, 0 errors), then crashed
on the config 5 warm-up. New run folders got a date in the name
(`cfg1_A_r1_20261125-010549`) because the old Oct 30 folders were still there.

**$ per million ops (range over 3 repeats):**

| Config | A | B | C |
|---|---|---|---|
| 1 | 0 | 0 | 0 |
| 2 | 0.041–0.057 | 0.038–0.042 | 0.037–0.039 |
| 3 | 0.040–0.057 | 0.012–0.041 | 0.017–0.023 |
| 4 | 0.021–0.023 | 0.009–0.011 | 0.0055–0.0069 |

- Config 3's wide range is the lease lottery. Config 4's leases stayed in zone a every run.
- Config 4 is cheapest but slower on B and C: p99 24–40 ms vs 15–24 ms in config 3,
  because the 3 zone-a nodes hold every lease and do all the work.
- Throughput is noisy between repeats (config 1 B: 3,824–5,220 ops/s). Cost per op is steadier.
- `follower_reads` is 17–107 per run in configs 1–4, not 0. Probably CockroachDB's own
  background reads; tiny next to config 5's ~100k.

**The config 5 crash:** `cannot execute UPDATE in a read-only transaction`, 3.6 min into
warm-up. YCSB (`pkg/workload/ycsb/ycsb.go`, `chooseOp`) rolls a number in [0, 1) and
does an update if it's `<= updateFreq`. Mix C's updateFreq is 0, so a roll of exactly 0
(1 in 2^24 ≈ 16.8M with Go's `math/rand/v2` Float32) still picks an update. Harmless in
configs 1–4 (the update just runs); fatal in config 5. A config 5 run is ~1.4M ops, so
~8% chance per run. The smoke test was shorter, so it never hit it.

**Fix:** config 5 gets `"workload_flags": ["--tolerate-errors"]`, so the workload keeps
going and counts the error in `errors`. Other configs still stop on any error.
Rejected: rerunning and hoping (~23% chance of crashing again over 3 runs), retrying
in run.py (more code, wastes a warm-up), a custom mix (same bug for any 0 share, and it
changes the column-families default so it isn't the same mix C).

**Check after:** config 5's `errors` should be 0 or 1 per run. More means something real
broke, since `--tolerate-errors` hides every error, not just this one.

---

## 13. Analysis: workload cost and background reported separately (Dec 6)

**Decision:** headline numbers use **workload-only cost** ($/M ops with background
removed). Background is reported on its own as **$/hour**. This is the fixed vs. variable
split planned in section 2. Raw cost stays in `results/analysis/runs.csv` and
`summary.csv` for reference, but not in the tables or charts.

**Why:** background costs a fixed amount per second, so its share of each operation's
cost depends on how fast the machine ran, not on the config. Config 6 A's raw cost was
$0.127/M ops, ~66% background, because the laptop only did ~200 ops/s. Workload-only it's
$0.043, about the same as config 2 A ($0.039). Raw cost per op mostly measures laptop speed.

**Background is about the same for every config:** ~$0.05/hour for configs 2–5, $0.058 for
config 6 (~$36/month for 9 nodes). No setting changes it, so the configs only differ in
workload cost.

**Applied to:**
- `cost_table.csv`: workload $/M ops + background $/hour (raw and background % dropped)
- `savings_vs_mix.png`: workload-only savings, one panel (raw panel dropped)
- Main cost chart (`analysis/charts.py`): switching to workload-only too, reading
  `summary.csv`, so every figure and table agrees. Run `analysis/analysis.py` before the charts.

**Caveats for the paper:**
- Assumes background during a run = the 60 s idle measured right after it. Idle is a bit
  higher after write-heavy mix A (config 2: $0.058/h after A vs $0.047 after C), probably
  leftover database work, and a bit low in general because idle ranges quiesce (section 2).
  One run (config 4 C r2) came out slightly negative and was clamped to 0.
- Workload-only isn't fully machine-independent. Faster repeats were still a bit cheaper per
  op after subtracting (config 2 A: $0.044 at 1,297 ops/s vs $0.031 at 1,605), probably
  because a busier database packs more ops into each message. A cloud run would test this.

---

# Measurement Update, Nov 9

Nov 9, 2026 · @Blake Gabriel

Our Oct 30 results for configs 1–3 aren't reliable, so we changed how runs are measured and are rerunning configs 1–3 overnight before building configs 4–6. The same changes give us the Raft vs. forwarding split our hypothesis needs.

## What changed

Six changes, all in `run.py` except the last. Column formats for every file are in the README.

| Change | Why |
| --- | --- |
| A fresh cluster for every run | Clusters slowed down the longer they ran, so later repeats looked worse |
| Warm-up raised from 60 s to 300 s | A new cluster sends extra startup traffic for its first \~4 min |
| New `attribution.csv` per run | CockroachDB's own counters split database-to-database traffic into Raft, forwarding and snapshots. iptables can't, because all three use port 26357 |
| New `idle/` folder per run: 60 s with no workload | Measures background traffic, so we can separate fixed cost from per-operation cost |
| New `metered_s` column in `summary.csv` | How long the byte meters actually ran, including the few seconds spent reading them |
| `cost_calc.py`: `cost.csv` has 16 rows, location × traffic class | Shows which hop each config saves on. Filter `class = all` for the old 4 rows |

A run now takes \~12 min, so configs 1–3 (27 runs) take \~5.3 h.

## What we found

The biggest problem is that clusters slow down as they run, which made our Oct 30 comparisons unreliable. Fixing it surfaced the rest.

| Finding | The numbers | What we did |
| --- | --- | --- |
| **Clusters slow down as they run.** Every repeat on the same cluster was worse than the last | Config 1, mix A: 1,647 → 621 → 405 ops/s and p99 28 → 101 ms over 3 repeats. Config 3's own repeats varied 4× more than config 3 vs. config 2 | Fresh cluster per run. Configs 1–3 need a rerun |
| **New clusters are busy for \~4 min.** Startup work crosses zones even with no workload | \~920–1,000 KB/s across zones for the first 3.5 min, then flat at \~650 KB/s | 5-min warm-up |
| **Background traffic is a real fixed cost.** CockroachDB replicates its own housekeeping data (liveness, monitoring, stats) across zones like any other data | \~650 KB/s with zero users, about $1/day for 9 nodes. That was 16–26% of the Oct 30 config 2 bills | Measure 60 s of idle after each run and subtract it to get the per-operation cost |
| **Node-to-node traffic is compressed.** CockroachDB's counters measure messages before compression | The counters read 1.1–2.7× more bytes than iptables sees on the wire | Keep compression on, since it's the default. Use the counters only for each cause's *share*; dollars come from iptables |
| **Config 3 removes only one hop.** It stops client → gateway crossings, but gateway → leaseholder still crosses zones \~2/3 of the time | \~15–17% cheaper than config 2 on Oct 30 data, which is inside the noise above | Nothing to fix. It's the case for config 4, leaseholder pinning |
