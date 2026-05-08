-- Seed data for the Foresight demo. A small e-commerce-ish schema with
-- enough rows that lock-duration estimates produce non-trivial numbers.

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE TABLE customers (
    id           bigserial PRIMARY KEY,
    email        text NOT NULL UNIQUE,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE orders (
    id           bigserial PRIMARY KEY,
    customer_id  bigint NOT NULL REFERENCES customers(id),
    status       text NOT NULL DEFAULT 'pending',
    total_cents  integer NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX orders_customer_id_idx ON orders(customer_id);

CREATE TABLE order_items (
    id           bigserial PRIMARY KEY,
    order_id     bigint NOT NULL REFERENCES orders(id),
    sku          text NOT NULL,
    quantity     integer NOT NULL,
    price_cents  integer NOT NULL
);

CREATE INDEX order_items_order_id_idx ON order_items(order_id);

-- Populate at a size where the predictor's "this scan will take a while"
-- warnings have something to chew on.
INSERT INTO customers (email)
SELECT 'user' || g || '@example.com'
  FROM generate_series(1, 5000) g;

INSERT INTO orders (customer_id, status, total_cents)
SELECT 1 + (random() * 4999)::int,
       (ARRAY['pending','shipped','delivered','cancelled'])[1 + (random() * 3)::int],
       (random() * 50000)::int
  FROM generate_series(1, 50000);

INSERT INTO order_items (order_id, sku, quantity, price_cents)
SELECT 1 + (random() * 49999)::int,
       'SKU-' || (random() * 10000)::int,
       1 + (random() * 5)::int,
       (random() * 10000)::int
  FROM generate_series(1, 200000);

ANALYZE;
