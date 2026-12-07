-- Make external_ref unique. Built CONCURRENTLY so writes keep flowing, but the
-- data already holds duplicates: the build fails part-way and leaves an
-- INVALID index behind, and golang-migrate marks version 2 dirty.
CREATE UNIQUE INDEX CONCURRENTLY orders_external_ref_key ON orders (external_ref);
