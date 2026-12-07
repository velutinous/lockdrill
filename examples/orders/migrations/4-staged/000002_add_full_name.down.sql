DROP PROCEDURE IF EXISTS backfill_customer_full_name(integer);
DROP TRIGGER IF EXISTS customers_sync_full_name ON customers;
DROP FUNCTION IF EXISTS customers_sync_full_name();
ALTER TABLE customers DROP COLUMN IF EXISTS full_name;
