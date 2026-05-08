-- Safe two-step: NOT VALID add (brief lock), then VALIDATE (no blocking lock).
ALTER TABLE order_items
    ADD CONSTRAINT order_items_order_id_fk
    FOREIGN KEY (order_id) REFERENCES orders(id)
    NOT VALID;

ALTER TABLE order_items VALIDATE CONSTRAINT order_items_order_id_fk;
