-- Synthetic allocator state for the disposable integration schema. Go owns production provisioning.
CREATE TABLE trading_review_snowflake_nodes (
    node_id smallint PRIMARY KEY CHECK (node_id BETWEEN 0 AND 1023),
    last_millisecond bigint NOT NULL CHECK (last_millisecond BETWEEN -1 AND 2199023255551),
    sequence integer NOT NULL CHECK (sequence BETWEEN 0 AND 4095),
    CHECK (last_millisecond >= 0 OR sequence = 0)
);
