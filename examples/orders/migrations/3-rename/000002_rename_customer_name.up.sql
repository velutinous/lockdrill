-- v2 of the app calls the column full_name. Renaming in one step breaks every
-- query that v1 (still running during the deploy) sends.
ALTER TABLE customers RENAME COLUMN name TO full_name;
