-- In its own file: CREATE INDEX CONCURRENTLY cannot run inside a transaction.
CREATE INDEX CONCURRENTLY IF NOT EXISTS customers_full_name_idx ON customers (full_name);
