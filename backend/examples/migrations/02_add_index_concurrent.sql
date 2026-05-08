-- Safe: takes longer but does not block reads or writes.
CREATE INDEX CONCURRENTLY orders_status_idx ON orders(status);
