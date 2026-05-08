-- Critical: rewrites every row in orders under ACCESS EXCLUSIVE.
ALTER TABLE orders ADD COLUMN region text NOT NULL;
