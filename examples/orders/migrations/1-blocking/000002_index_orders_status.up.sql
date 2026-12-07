-- Looks harmless, but a plain CREATE INDEX holds a SHARE lock on orders for the
-- whole build: reads continue, every INSERT/UPDATE/DELETE waits.
CREATE INDEX orders_status_created_at_idx ON orders (status, created_at);
