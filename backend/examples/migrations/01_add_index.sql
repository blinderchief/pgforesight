-- Risky: blocks all writes to orders for the duration of the index build.
CREATE INDEX orders_status_idx ON orders(status);
