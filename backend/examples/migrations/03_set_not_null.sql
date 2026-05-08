-- Classic foot-gun: short SQL, ACCESS EXCLUSIVE for full table scan.
ALTER TABLE orders ALTER COLUMN status SET NOT NULL;
