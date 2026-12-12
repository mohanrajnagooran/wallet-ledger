# Performance lab (Milestones 4 and 5)

Produced by `python scripts/perf_lab.py`, which builds its own database with
the seed script plus one very busy wallet, then runs `EXPLAIN (ANALYZE, BUFFERS)`.
Numbers are from a small 2-vCPU container with default Postgres settings; on a
laptop expect them to be faster. The full plans are in the collapsible blocks.

## Reading the results

**Reconciliation (all six queries, ~2.1 s in total for 1.3M entries).** Every
check reads the whole ledger: a global sum, a GROUP BY over every entry, an
anti-join for orphans. That is a full scan by nature, and for a nightly job
that is fine: about 2 seconds at 1.3M rows, so roughly linear growth puts 100M
entries in the minutes range, still acceptable once a night. What would *not*
be fine is running these in the request path. Notes per check:

- *Check 2 (per-transfer balance)* is the slowest: a merge join of entries and
  transfers over two full index scans, then a GroupAggregate. Fine nightly.
- *Checks 5a/5b (orphans)* use parallel hash anti-joins and spill a few MB to
  disk with the default 4 MB `work_mem`; raising `work_mem` for the job's
  session (`SET LOCAL work_mem = '64MB'`) would keep them in memory.
- At much larger scale the next step is **incremental reconciliation**: store
  a checkpoint (balance per account as of entry id N) and only check entries
  after N each night, with a full check weekly.

**Pagination.** `OFFSET 100000` took ~320 ms against under 1 ms for the first
page. Postgres cannot jump to row 100,000: it must produce and throw away
100,000 joined rows first, and here it even switched to a parallel hash join
and a sort that spilled to disk. Cost grows with page depth. The keyset cursor
on `(created_at, id)` uses the index condition
`ROW(created_at, id) < ROW(...)` on `ledger_entries_account_time_idx`, reads
exactly 50 index entries, and takes under 1 ms at any depth. The API supports
both: `?offset=` (as the brief asks) and `?cursor=` (returned as `next_cursor`).

**Fraud rules.** `velocity` and `new_payee_large` are index lookups
(< 0.1 ms). `amount_spike` averages a wallet's last 30 days of transfers: for a
normal wallet that is a handful of rows, but on the busy test wallet (51k
transfers in 30 days) it read 51k rows and took ~16 ms. For typical wallets the
rules add no measurable time to a transfer (the benchmark below is within
noise). For high-volume wallets the fix is to keep a running
`(count, sum)` per wallet per day in a small table updated inside the transfer,
so the average is a 30-row read.

---

Data: 1,300,000 ledger entries, 650,000 transfers, 2,003 accounts (built in 39s). PostgreSQL 16, 2 vCPU container, default settings.

## 1. Reconciliation checks

### Check 1: everything balances (global sums)

**Execution Time: 93.773 ms**

<details><summary>plan</summary>

```
Finalize Aggregate (actual time=92.859..93.751 rows=1 loops=1)
  Buffers: shared hit=2901 read=9249 written=96
  ->  Gather (actual time=92.845..93.738 rows=3 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=2901 read=9249 written=96
        ->  Partial Aggregate (actual time=87.887..87.888 rows=1 loops=3)
              Buffers: shared hit=2901 read=9249 written=96
              ->  Parallel Seq Scan on ledger_entries (actual time=0.016..44.429 rows=433333 loops=3)
                    Buffers: shared hit=2901 read=9249 written=96
Planning:
  Buffers: shared hit=23 read=4 written=4
Planning Time: 0.142 ms
Execution Time: 93.773 ms
```
</details>

### Check 2: every transfer balances (GROUP BY ... HAVING)

**Execution Time: 1024.079 ms**

<details><summary>plan</summary>

```
GroupAggregate (actual time=1007.956..1007.957 rows=0 loops=1)
  Group Key: e.transfer_id
  Filter: ((sum(CASE WHEN (e.direction = 'debit'::text) THEN e.amount ELSE '0'::bigint END) <> sum(CASE WHEN (e.direction = 'credit'::text) THEN e.amount ELSE '0'::bigint END)) OR (sum(CASE WHEN (e.direction = 'debit'::text) THEN e.amount ELSE '0'::bigint END) <> (max(t.amount))::numeric))
  Rows Removed by Filter: 650000
  Buffers: shared hit=1289743 read=24483 written=12321
  ->  Merge Join (actual time=8.770..657.938 rows=1300000 loops=1)
        Merge Cond: (e.transfer_id = t.id)
        Buffers: shared hit=1289743 read=24483 written=12321
        ->  Index Scan using ledger_entries_transfer_idx on ledger_entries e (actual time=0.022..309.750 rows=1300000 loops=1)
              Buffers: shared hit=1289490 read=14064 written=7138
        ->  Index Scan using transfers_pkey on transfers t (actual time=0.021..106.920 rows=650000 loops=1)
              Buffers: shared hit=253 read=10419 written=5183
Planning:
  Buffers: shared hit=44 read=9
Planning Time: 0.318 ms
Execution Time: 1024.079 ms
```
</details>

### Checks 3+4: stored balances and overdrafts

**Execution Time: 173.402 ms**

<details><summary>plan</summary>

```
Hash Right Join (actual time=164.595..173.090 rows=1 loops=1)
  Hash Cond: (ledger_entries.account_id = a.id)
  Filter: (((a.balance)::numeric <> COALESCE((sum(CASE WHEN (ledger_entries.direction = 'credit'::text) THEN ledger_entries.amount ELSE (- ledger_entries.amount) END)), '0'::numeric)) OR (COALESCE((sum(CASE WHEN (ledger_entries.direction = 'credit'::text) THEN ledger_entries.amount ELSE (- ledger_entries.amount) END)), '0'::numeric) < '0'::numeric) OR (((COALESCE((sum(CASE WHEN (ledger_entries.direction = 'credit'::text) THEN ledger_entries.amount ELSE (- ledger_entries.amount) END)), '0'::numeric) - COALESCE(ba.net, '0'::numeric)) + COALESCE(be.net, '0'::numeric)) < '0'::numeric))
  Rows Removed by Filter: 2002
  Buffers: shared hit=12166 read=65
  CTE broken
    ->  ProjectSet (actual time=0.007..0.008 rows=0 loops=1)
          ->  Result (actual time=0.001..0.002 rows=1 loops=1)
  ->  Finalize GroupAggregate (actual time=163.383..170.988 rows=2002 loops=1)
        Group Key: ledger_entries.account_id
        Buffers: shared hit=12166
        ->  Gather Merge (actual time=163.368..169.523 rows=6005 loops=1)
              Workers Planned: 2
              Workers Launched: 2
              Buffers: shared hit=12166
              ->  Sort (actual time=146.945..147.089 rows=2002 loops=3)
                    Sort Key: ledger_entries.account_id
                    Sort Method: quicksort  Memory: 174kB
                    Buffers: shared hit=12166
                    Worker 0:  Sort Method: quicksort  Memory: 174kB
                    Worker 1:  Sort Method: quicksort  Memory: 174kB
                    ->  Partial HashAggregate (actual time=146.220..146.549 rows=2002 loops=3)
                          Group Key: ledger_entries.account_id
                          Batches: 1  Memory Usage: 625kB
                          Buffers: shared hit=12150
                          Worker 0:  Batches: 1  Memory Usage: 625kB
                          Worker 1:  Batches: 1  Memory Usage: 625kB
                          ->  Parallel Seq Scan on ledger_entries (actual time=0.007..39.884 rows=433333 loops=3)
                                Buffers: shared hit=12150
  ->  Hash (actual time=1.182..1.205 rows=2003 loops=1)
        Buckets: 2048  Batches: 1  Memory Usage: 142kB
        Buffers: shared read=65
        ->  Hash Left Join (actual time=0.090..0.854 rows=2003 loops=1)
              Hash Cond: (a.id = be.account_id)
              Buffers: shared read=65
              ->  Hash Left Join (actual time=0.067..0.643 rows=2003 loops=1)
                    Hash Cond: (a.id = ba.account_id)
                    Buffers: shared read=65
                    ->  Seq Scan on accounts a (actual time=0.023..0.375 rows=2003 loops=1)
                          Buffers: shared read=65
                    ->  Hash (actual time=0.024..0.031 rows=0 loops=1)
                          Buckets: 1024  Batches: 1  Memory Usage: 8kB
                          ->  Subquery Scan on ba (actual time=0.023..0.029 rows=0 loops=1)
                                ->  GroupAggregate (actual time=0.023..0.027 rows=0 loops=1)
                                      Group Key: e.account_id
                                      ->  Sort (actual time=0.022..0.026 rows=0 loops=1)
                                            Sort Key: e.account_id
                                            Sort Method: quicksort  Memory: 25kB
                                            ->  Nested Loop (actual time=0.011..0.014 rows=0 loops=1)
                                                  ->  HashAggregate (actual time=0.010..0.012 rows=0 loops=1)
                                                        Group Key: broken.transfer_id
                                                        Batches: 1  Memory Usage: 24kB
                                                        ->  CTE Scan on broken (actual time=0.008..0.009 rows=0 loops=1)
                                                  ->  Index Scan using ledger_entries_transfer_idx on ledger_entries e (never executed)
                                                        Index Cond: (transfer_id = broken.transfer_id)
              ->  Hash (actual time=0.009..0.020 rows=0 loops=1)
                    Buckets: 1024  Batches: 1  Memory Usage: 8kB
                    ->  Subquery Scan on be (actual time=0.009..0.019 rows=0 loops=1)
                          ->  GroupAggregate (actual time=0.009..0.018 rows=0 loops=1)
                                Group Key: t.to_account_id
                                ->  Sort (actual time=0.009..0.017 rows=0 loops=1)
                                      Sort Key: t.to_account_id
                                      Sort Method: quicksort  Memory: 25kB
                                      ->  Append (actual time=0.002..0.009 rows=0 loops=1)
                                            ->  Nested Loop (actual time=0.000..0.003 rows=0 loops=1)
                                                  ->  HashAggregate (actual time=0.000..0.002 rows=0 loops=1)
                                                        Group Key: broken_1.transfer_id
                                                        Batches: 1  Memory Usage: 24kB
                                                        ->  CTE Scan on broken broken_1 (actual time=0.000..0.001 rows=0 loops=1)
                                                  ->  Index Scan using transfers_pkey on transfers t (never executed)
                                                        Index Cond: (id = broken_1.transfer_id)
                                                        Filter: (status = ANY ('{completed,reversed}'::text[]))
                                            ->  Nested Loop (actual time=0.001..0.003 rows=0 loops=1)
                                                  ->  HashAggregate (actual time=0.001..0.002 rows=0 loops=1)
                                                        Group Key: broken_2.transfer_id
                                                        Batches: 1  Memory Usage: 24kB
                                                        ->  CTE Scan on broken broken_2 (actual time=0.000..0.001 rows=0 loops=1)
                                                  ->  Index Scan using transfers_pkey on transfers t_1 (never executed)
                                                        Index Cond: (id = broken_2.transfer_id)
                                                        Filter: (status = ANY ('{completed,reversed}'::text[]))
Planning:
  Buffers: shared hit=58 read=28
Planning Time: 0.831 ms
Execution Time: 173.402 ms
```
</details>

### Check 5a: money transfers with no entries

**Execution Time: 380.984 ms**

<details><summary>plan</summary>

```
Gather (actual time=366.232..380.947 rows=0 loops=1)
  Workers Planned: 2
  Workers Launched: 2
  Buffers: shared hit=14762 read=6087, temp read=7869 written=7992
  ->  Parallel Hash Anti Join (actual time=345.572..345.702 rows=0 loops=3)
        Hash Cond: (t.id = e.transfer_id)
        Buffers: shared hit=14762 read=6087, temp read=7869 written=7992
        ->  Parallel Seq Scan on transfers t (actual time=0.156..38.500 rows=216667 loops=3)
              Filter: (status = ANY ('{completed,reversed}'::text[]))
              Buffers: shared hit=2458 read=6087
        ->  Parallel Hash (actual time=163.132..163.133 rows=433333 loops=3)
              Buckets: 262144  Batches: 16  Memory Usage: 5280kB
              Buffers: shared hit=12150, temp written=4256
              ->  Parallel Seq Scan on ledger_entries e (actual time=0.010..76.965 rows=433333 loops=3)
                    Buffers: shared hit=12150
Planning:
  Buffers: shared hit=6 read=10
Planning Time: 0.451 ms
Execution Time: 380.984 ms
```
</details>

### Check 5b: entries with no transfer

**Execution Time: 383.430 ms**

<details><summary>plan</summary>

```
Gather (actual time=352.226..383.395 rows=0 loops=1)
  Workers Planned: 2
  Workers Launched: 2
  Buffers: shared hit=14858 read=5991, temp read=11488 written=11576
  ->  Parallel Hash Anti Join (actual time=333.415..333.429 rows=0 loops=3)
        Hash Cond: (e.transfer_id = t.id)
        Buffers: shared hit=14858 read=5991, temp read=11488 written=11576
        ->  Parallel Seq Scan on ledger_entries e (actual time=0.009..64.612 rows=433333 loops=3)
              Buffers: shared hit=12150
        ->  Parallel Hash (actual time=66.586..66.588 rows=216667 loops=3)
              Buckets: 262144  Batches: 8  Memory Usage: 5312kB
              Buffers: shared hit=2554 read=5991, temp written=2008
              ->  Parallel Seq Scan on transfers t (actual time=0.022..27.862 rows=216667 loops=3)
                    Buffers: shared hit=2554 read=5991
Planning:
  Buffers: shared hit=16
Planning Time: 0.235 ms
Execution Time: 383.430 ms
```
</details>

### Check 5c: held/rejected transfers with entries

**Execution Time: 47.703 ms**

<details><summary>plan</summary>

```
Unique (actual time=45.563..47.667 rows=0 loops=1)
  Buffers: shared hit=2653 read=5895
  ->  Sort (actual time=45.561..47.665 rows=0 loops=1)
        Sort Key: t.id, t.status
        Sort Method: quicksort  Memory: 25kB
        Buffers: shared hit=2653 read=5895
        ->  Nested Loop (actual time=45.545..47.649 rows=0 loops=1)
              Buffers: shared hit=2650 read=5895
              ->  Gather (actual time=45.543..47.644 rows=0 loops=1)
                    Workers Planned: 2
                    Workers Launched: 2
                    Buffers: shared hit=2650 read=5895
                    ->  Parallel Seq Scan on transfers t (actual time=20.853..20.854 rows=0 loops=3)
                          Filter: (status = ANY ('{held,rejected}'::text[]))
                          Rows Removed by Filter: 216667
                          Buffers: shared hit=2650 read=5895
              ->  Index Only Scan using ledger_entries_transfer_idx on ledger_entries e (never executed)
                    Index Cond: (transfer_id = t.id)
                    Heap Fetches: 0
Planning:
  Buffers: shared hit=21
Planning Time: 0.251 ms
Execution Time: 47.703 ms
```
</details>

| check | execution time |
|---|---|
| Check 1: everything balances (global sums) | 93.773 ms |
| Check 2: every transfer balances (GROUP BY ... HAVING) | 1024.079 ms |
| Checks 3+4: stored balances and overdrafts | 173.402 ms |
| Check 5a: money transfers with no entries | 380.984 ms |
| Check 5b: entries with no transfer | 383.430 ms |
| Check 5c: held/rejected transfers with entries | 47.703 ms |

## 2. Statement pagination (wallet 4, 150,000 entries)

### First page (OFFSET 0)

**Execution Time: 0.884 ms**

<details><summary>plan</summary>

```
Limit (actual time=0.079..0.819 rows=50 loops=1)
  Buffers: shared hit=498 read=50
  ->  Nested Loop Left Join (actual time=0.077..0.812 rows=50 loops=1)
        Buffers: shared hit=498 read=50
        ->  Nested Loop (actual time=0.060..0.630 rows=50 loops=1)
              Buffers: shared hit=368 read=36
              ->  Nested Loop (actual time=0.037..0.455 rows=50 loops=1)
                    Buffers: shared hit=230 read=24
                    ->  Index Scan using ledger_entries_account_time_idx on ledger_entries e (actual time=0.013..0.089 rows=50 loops=1)
                          Index Cond: (account_id = '4'::smallint)
                          Buffers: shared hit=54
                    ->  Index Scan using transfers_pkey on transfers t (actual time=0.007..0.007 rows=1 loops=50)
                          Index Cond: (id = e.transfer_id)
                          Buffers: shared hit=176 read=24
              ->  Index Scan using accounts_pkey on accounts cp (actual time=0.003..0.003 rows=1 loops=50)
                    Index Cond: (id = CASE WHEN (e.direction = 'debit'::text) THEN t.to_account_id ELSE t.from_account_id END)
                    Buffers: shared hit=138 read=12
        ->  Memoize (actual time=0.003..0.003 rows=1 loops=50)
              Cache Key: cp.user_id
              Cache Mode: logical
              Hits: 2  Misses: 48  Evictions: 0  Overflows: 0  Memory Usage: 7kB
              Buffers: shared hit=130 read=14
              ->  Index Scan using users_pkey on users cu (actual time=0.002..0.003 rows=1 loops=48)
                    Index Cond: (id = cp.user_id)
                    Buffers: shared hit=130 read=14
Planning:
  Buffers: shared hit=73 read=11 dirtied=1
Planning Time: 1.000 ms
Execution Time: 0.884 ms
```
</details>

### OFFSET 100000

**Execution Time: 318.003 ms**

<details><summary>plan</summary>

```
Limit (actual time=309.727..317.260 rows=50 loops=1)
  Buffers: shared hit=5617 read=6126, temp read=1851 written=2009
  ->  Gather Merge (actual time=281.594..314.091 rows=100050 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=5617 read=6126, temp read=1851 written=2009
        ->  Sort (actual time=254.589..258.350 rows=33665 loops=3)
              Sort Key: e.created_at DESC, e.id DESC
              Sort Method: external merge  Disk: 5728kB
              Buffers: shared hit=5617 read=6126, temp read=1851 written=2009
              Worker 0:  Sort Method: external merge  Disk: 4496kB
              Worker 1:  Sort Method: external merge  Disk: 5808kB
              ->  Hash Left Join (actual time=40.427..214.172 rows=50160 loops=3)
                    Hash Cond: (cp.user_id = cu.id)
                    Buffers: shared hit=5587 read=6126
                    ->  Hash Join (actual time=40.090..201.061 rows=50160 loops=3)
                          Hash Cond: (CASE WHEN (e.direction = 'debit'::text) THEN t.to_account_id ELSE t.from_account_id END = cp.id)
                          Buffers: shared hit=5546 read=6125
                          ->  Parallel Hash Join (actual time=39.302..181.089 rows=50160 loops=3)
                                Hash Cond: (t.id = e.transfer_id)
                                Buffers: shared hit=5255 read=6125
                                ->  Parallel Seq Scan on transfers t (actual time=0.035..26.722 rows=216667 loops=3)
                                      Buffers: shared hit=2746 read=5799
                                ->  Parallel Hash (actual time=36.693..36.696 rows=50160 loops=3)
                                      Buckets: 262144  Batches: 1  Memory Usage: 12704kB
                                      Buffers: shared hit=2509 read=326
                                      ->  Parallel Bitmap Heap Scan on ledger_entries e (actual time=3.993..17.216 rows=50160 loops=3)
                                            Recheck Cond: (account_id = '4'::smallint)
                                            Heap Blocks: exact=1375
                                            Buffers: shared hit=2509 read=326
                                            ->  Bitmap Index Scan on ledger_entries_account_time_idx (actual time=10.588..10.589 rows=150481 loops=1)
                                                  Index Cond: (account_id = '4'::smallint)
                                                  Buffers: shared hit=652 read=310
                          ->  Hash (actual time=0.701..0.702 rows=2003 loops=3)
                                Buckets: 2048  Batches: 1  Memory Usage: 157kB
                                Buffers: shared hit=195
                                ->  Seq Scan on accounts cp (actual time=0.011..0.343 rows=2003 loops=3)
                                      Buffers: shared hit=195
                    ->  Hash (actual time=0.292..0.302 rows=1000 loops=3)
                          Buckets: 1024  Batches: 1  Memory Usage: 65kB
                          Buffers: shared hit=41 read=1
                          ->  Seq Scan on users cu (actual time=0.024..0.145 rows=1000 loops=3)
                                Buffers: shared hit=41 read=1
Planning:
  Buffers: shared hit=22
Planning Time: 0.546 ms
Execution Time: 318.003 ms
```
</details>

### Keyset cursor at the same position

**Execution Time: 0.676 ms**

<details><summary>plan</summary>

```
Limit (actual time=0.055..0.614 rows=50 loops=1)
  Buffers: shared hit=521 read=29
  ->  Nested Loop Left Join (actual time=0.054..0.610 rows=50 loops=1)
        Buffers: shared hit=521 read=29
        ->  Nested Loop (actual time=0.045..0.506 rows=50 loops=1)
              Buffers: shared hit=374 read=29
              ->  Nested Loop (actual time=0.036..0.396 rows=50 loops=1)
                    Buffers: shared hit=224 read=29
                    ->  Index Scan using ledger_entries_account_time_idx on ledger_entries e (actual time=0.024..0.090 rows=50 loops=1)
                          Index Cond: ((account_id = '4'::smallint) AND (ROW(created_at, id) < ROW('2026-10-14 09:31:14.625527+05:30'::timestamp with time zone, 1002417)))
                          Buffers: shared hit=52 read=1
                    ->  Index Scan using transfers_pkey on transfers t (actual time=0.006..0.006 rows=1 loops=50)
                          Index Cond: (id = e.transfer_id)
                          Buffers: shared hit=172 read=28
              ->  Index Scan using accounts_pkey on accounts cp (actual time=0.002..0.002 rows=1 loops=50)
                    Index Cond: (id = CASE WHEN (e.direction = 'debit'::text) THEN t.to_account_id ELSE t.from_account_id END)
                    Buffers: shared hit=150
        ->  Memoize (actual time=0.002..0.002 rows=1 loops=50)
              Cache Key: cp.user_id
              Cache Mode: logical
              Hits: 1  Misses: 49  Evictions: 0  Overflows: 0  Memory Usage: 7kB
              Buffers: shared hit=147
              ->  Index Scan using users_pkey on users cu (actual time=0.001..0.001 rows=1 loops=49)
                    Index Cond: (id = cp.user_id)
                    Buffers: shared hit=147
Planning:
  Buffers: shared hit=22
Planning Time: 0.454 ms
Execution Time: 0.676 ms
```
</details>

| page | time |
|---|---|
| OFFSET 0 | 0.884 ms |
| OFFSET 100000 | 318.003 ms |
| cursor, same page | 0.676 ms |

## 3. Fraud rules

### velocity

**Execution Time: 0.058 ms**

<details><summary>plan</summary>

```
Aggregate (actual time=0.045..0.045 rows=1 loops=1)
  Buffers: shared hit=15 read=3
  ->  Index Scan using transfers_from_time_idx on transfers (actual time=0.020..0.041 rows=15 loops=1)
        Index Cond: ((from_account_id = '4'::smallint) AND (created_at > (now() - '00:10:00'::interval)))
        Filter: ((type = 'p2p'::text) AND (status = ANY ('{completed,held,reversed}'::text[])))
        Buffers: shared hit=15 read=3
Planning:
  Buffers: shared hit=3
Planning Time: 0.092 ms
Execution Time: 0.058 ms
```
</details>

### amount_spike

**Execution Time: 15.685 ms**

<details><summary>plan</summary>

```
Aggregate (actual time=15.660..15.661 rows=1 loops=1)
  Buffers: shared hit=1981 read=322
  ->  Bitmap Heap Scan on transfers (actual time=2.550..12.863 rows=51252 loops=1)
        Recheck Cond: ((from_account_id = '4'::smallint) AND (created_at > (now() - '30 days'::interval)))
        Filter: ((status = ANY ('{completed,reversed}'::text[])) AND (type = 'p2p'::text))
        Rows Removed by Filter: 12
        Heap Blocks: exact=2062
        Buffers: shared hit=1981 read=322
        ->  Bitmap Index Scan on transfers_from_time_idx (actual time=2.343..2.344 rows=51264 loops=1)
              Index Cond: ((from_account_id = '4'::smallint) AND (created_at > (now() - '30 days'::interval)))
              Buffers: shared hit=2 read=239
Planning:
  Buffers: shared hit=4 read=2
Planning Time: 0.086 ms
Execution Time: 15.685 ms
```
</details>

### new_payee_large

**Execution Time: 0.047 ms**

<details><summary>plan</summary>

```
Result (actual time=0.036..0.036 rows=1 loops=1)
  Buffers: shared hit=1 read=3
  InitPlan 1 (returns $0)
    ->  Index Scan using transfers_from_to_idx on transfers (actual time=0.035..0.035 rows=1 loops=1)
          Index Cond: ((from_account_id = '4'::smallint) AND (to_account_id = '79'::smallint))
          Filter: ((status = ANY ('{completed,reversed}'::text[])) AND (type = 'p2p'::text))
          Buffers: shared hit=1 read=3
Planning Time: 0.102 ms
Execution Time: 0.047 ms
```
</details>

Whole `ledger.p2p` transaction (locks, checks, inserts), 400 runs each, rolled back:

| rules | median | p95 |
|---|---|---|
| off | 2.16 ms | 2.77 ms |
| on | 2.15 ms | 2.91 ms |

The three rules add about **-0.01 ms** at the median.


