-- Expand step 1: add the new column next to the old one and keep both in sync,
-- so v1 (writes name) and v2 (writes full_name) can run at the same time.
SET lock_timeout = '2s';

ALTER TABLE customers ADD COLUMN full_name text;

CREATE FUNCTION customers_sync_full_name() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT' THEN
    NEW.full_name := coalesce(NEW.full_name, NEW.name);
    NEW.name := coalesce(NEW.name, NEW.full_name);
  ELSIF NEW.name IS DISTINCT FROM OLD.name AND NEW.full_name IS NOT DISTINCT FROM OLD.full_name THEN
    NEW.full_name := NEW.name;
  ELSIF NEW.full_name IS DISTINCT FROM OLD.full_name AND NEW.name IS NOT DISTINCT FROM OLD.name THEN
    NEW.name := NEW.full_name;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER customers_sync_full_name
  BEFORE INSERT OR UPDATE ON customers
  FOR EACH ROW EXECUTE FUNCTION customers_sync_full_name();

-- Batched backfill: each batch commits on its own (run with CALL, outside a transaction).
CREATE PROCEDURE backfill_customer_full_name(batch_size integer) LANGUAGE plpgsql AS $$
DECLARE
  last_id bigint := 0;
  max_id  bigint;
BEGIN
  SELECT coalesce(max(id), 0) INTO max_id FROM customers;
  WHILE last_id < max_id LOOP
    UPDATE customers SET full_name = name
     WHERE id > last_id AND id <= last_id + batch_size AND full_name IS NULL;
    last_id := last_id + batch_size;
    COMMIT;
  END LOOP;
END $$;
