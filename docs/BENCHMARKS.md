# Benchmarks

Lockdrill measures **your migration**, not itself. "Benchmark" here means: run
the same rehearsal several times on the same machine with the same seed, and
look at the spread before trusting a single number.

## How to repeat

```bash
pip install lockdrill-0.1.0b1-py3-none-any.whl
git clone https://github.com/velutinous/lockdrill && cd lockdrill
lockdrill bench examples/orders/1-blocking.yaml --repeat 5 --json bench.json
```

Keep these fixed between runs you compare: the image tag, `postgres.settings`,
`postgres.cpus` and `postgres.memory`, `dataset.seed` and the row counts,
the workload definition, and the host (nothing else heavy running). The
dataset fingerprint in each report proves the data was identical.

## Measured result (one machine, 7 December 2026)

- Host: cloud VM, 4 vCPU Intel Xeon @ 2.30 GHz, 15 GB RAM, Linux 6.18, Docker 29.9.3
- Server: `postgres:17` (17.12), container limits 2 CPUs and 1 GB, `shared_buffers=128MB`,
  `maintenance_work_mem=64MB`, `max_parallel_maintenance_workers=0`
- Data: `examples/orders` seed 20261207, 50,000 customers and 600,000 orders (79 MB), fingerprint `c5ce2b4275d558f3`
- Workload: 6 clients, 5 ms think time
- Raw output: [bench-2026-12-07.json](bench-2026-12-07.json)

| Measure (5 runs) | Median | Min | Max |
|---|---|---|---|
| `CREATE INDEX orders_status_created_at_idx` duration | 0.708 s | 0.586 s | 0.836 s |
| Longest workload lock wait on the migration | 0.702 s | 0.601 s | 0.853 s |
| p95 `place-order` (write) during the migration | 699.8 ms | 573.1 ms | 834.2 ms |
| p95 `update-status` (write) during the migration | 706.5 ms | 573.0 ms | 835.3 ms |
| p95 `view-order` (read) during the migration | 1.66 ms | 0.70 ms | 2.15 ms |

All five runs reported the same single observed problem (writes blocked by
the index build). A separate run made for the README screenshots took
1.15 s for the same statement, which shows the spread to expect on shared
cloud hardware.

## Rehearsal overhead

End-to-end wall time for one scenario on this machine was 25–41 s:

| Phase | Typical time |
|---|---|
| Start the container | 5–7 s (image already pulled) |
| Generate and COPY 650,000 rows | 11–12 s |
| Warm-up + migration + cool-down | 4–6 s (scenario dependent) |
| Recovery: transaction / down / restore | 2–6 s each (data checksums dominate) |
| Teardown | under 1 s |

To shorten runs, reduce the row counts, or limit `recovery:` to the paths you need.

## Reading the numbers

These numbers describe this synthetic dataset on this machine. The shape
transfers to production: reads keep flowing, writes wait for the whole
build. The durations do not. Index build time grows with table size and
depends on `maintenance_work_mem`, parallel workers, disk and cache.
