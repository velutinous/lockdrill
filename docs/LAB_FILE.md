# Lab file reference (`lockdrill.yaml`, version 1)

Relative paths resolve from the directory of the file you pass to
`lockdrill`. `extends: base.yaml` merges another lab file first: mappings
merge key by key, and lists and scalars replace. Unknown keys are errors.
Durations accept `250ms`, `2s`, `5m`, `1h` or a number of seconds.

```yaml
version: 1
name: my-service                 # shown in reports
extends: base.yaml               # optional

postgres:
  image: postgres:17             # match production's major version (15–19 supported)
  settings:                      # passed as `postgres -c key=value`; keys/values are validated
    shared_buffers: 256MB
  memory: 1g                     # container limits (Docker mode)
  cpus: "2"
  startup_timeout: 60s
  dsn_env: LOCKDRILL_DSN         # optional: use this disposable server instead of Docker

schema: schema.sql               # optional baseline DDL (what production has now)
migrations:
  framework: golang-migrate
  dir: migrations
  current: 1                     # versions <= current are the baseline; the rest are rehearsed
  target: 7                      # optional upper bound
  multi_statement: false         # golang-migrate x-multi-statement
  table: schema_migrations

dataset:                         # synthetic only
  seed: 42
  tables:                        # in load order; refs must point to earlier tables
    customers:
      rows: 50000
      columns:
        email: {gen: email}      # unique, always on example domains
    orders:
      rows: 600000
      columns:
        customer_id: {gen: ref, table: customers, column: id}
        status: {gen: choice, values: [new, paid], weights: [1, 3]}
        note: {gen: text, words: [2, 8], null_fraction: 0.3}

workload:
  clients: 6                     # concurrent connections running the weighted mix
  warmup: 2s                     # traffic before the migration starts
  cooldown: 2s                   # traffic after it ends
  statement_timeout: 8s
  think_time: 5ms
  seed: 7
  operations:
    - name: view-order
      kind: read                 # read | write (for reporting)
      weight: 5
      sql: SELECT * FROM orders WHERE id = %(id)s
      params: {id: {gen: ref, table: orders, column: id}}
    - name: nightly-report
      dedicated: true            # its own extra client, back to back
      hold: 3s                   # keeps its transaction open (simulates long readers)
      sql: SELECT count(*) FROM orders

apps:                            # application compatibility checks
  - name: v1
    role: previous               # the version running while the migration happens
    checks: checks/v1.sql        # "-- name: x" blocks; each runs in a rolled-back transaction
  - name: v2
    role: next
    command: ["{python}", "-m", "myapp.contract"]   # argv, no shell; DATABASE_URL is set
    timeout: 60s

invariants:
  - name: no orphans
    sql: SELECT count(*) FROM orders o LEFT JOIN customers c ON c.id = o.customer_id WHERE c.id IS NULL
    expect: 0
    when: both                   # before | after | both

recovery: [transaction, down, restore]   # any subset; [] to skip

limits:
  total_timeout: 10m             # hard bound for the whole run, cleanup included
  statement_timeout: 5m          # per migration statement
  lock_timeout: 2s               # optional: applied to the migration session
  max_lock_wait: 500ms           # a workload query slower than this during a blocking statement is a problem
  sample_interval: 50ms          # lock observer resolution (>= 10ms)

redaction:
  sql_literals: false            # replace string literals in SQL shown in reports
  patterns:                      # extra regexes, applied to everything Lockdrill writes
    - {pattern: "acme_\\w+", replacement: "tenant_x"}
```

## Generators

| gen | Options |
|---|---|
| `int` | `min`, `max` |
| `float` | `min`, `max`, `decimals` |
| `choice` | `values`, `weights` |
| `bool` | `p` |
| `text` | `words: [min, max]` |
| `name` | (none) |
| `email` | `domain` (must be an RFC 2606 example domain) |
| `uuid` | (none) |
| `timestamp`, `date` | `start`, `end` (ISO 8601) |
| `ref` | `table`, `column` (default `id`): a random existing key |
| `sequence` | `start` |
| `const` | `value` |
| `pattern` | `format` with `{n}` (random `min`..`max`) and `{row}` |

Every generator accepts `null_fraction`. In workload params the same
generators are used, and `ref` draws from up to 200,000 existing keys read
when the workload starts.
