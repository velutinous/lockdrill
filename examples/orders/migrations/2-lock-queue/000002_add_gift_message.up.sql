-- Adding a nullable column is instant... once it gets its ACCESS EXCLUSIVE lock.
-- While it waits behind a long-running report, every later query on orders
-- queues behind it. No lock_timeout, so it waits as long as it takes.
ALTER TABLE orders ADD COLUMN gift_message text;
