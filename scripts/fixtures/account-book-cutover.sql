-- Provision a fixture node and observe committed writes only in the disposable schema.
CREATE TABLE trading_review_snowflake_nodes (
    node_id smallint PRIMARY KEY CHECK (node_id BETWEEN 0 AND 1023),
    last_millisecond bigint NOT NULL CHECK (last_millisecond BETWEEN -1 AND 2199023255551),
    sequence integer NOT NULL CHECK (sequence BETWEEN 0 AND 4095),
    CHECK (last_millisecond >= 0 OR sequence = 0)
);

CREATE TABLE cutover_writes (
    writer text NOT NULL,
    relation_name text NOT NULL,
    operation text NOT NULL,
    backend_pid integer NOT NULL DEFAULT pg_backend_pid()
);

CREATE FUNCTION capture_cutover_write() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO cutover_writes (writer, relation_name, operation)
        VALUES (current_setting('application_name'), TG_TABLE_NAME, TG_OP);
    RETURN NULL;
END;
$$;

CREATE TRIGGER cutover_audit AFTER INSERT OR UPDATE OR DELETE ON trading_accounts
    FOR EACH ROW EXECUTE FUNCTION capture_cutover_write();
CREATE TRIGGER cutover_audit AFTER INSERT OR UPDATE OR DELETE ON trading_books
    FOR EACH ROW EXECUTE FUNCTION capture_cutover_write();
CREATE TRIGGER cutover_audit AFTER INSERT OR UPDATE OR DELETE ON trading_idempotency
    FOR EACH ROW EXECUTE FUNCTION capture_cutover_write();
