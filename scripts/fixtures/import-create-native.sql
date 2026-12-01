-- Disposable integration schema after Core migrations. Production installation is owned by Go.
CREATE TABLE trading_review_snowflake_nodes (
    node_id smallint PRIMARY KEY CHECK (node_id BETWEEN 0 AND 1023),
    last_millisecond bigint NOT NULL CHECK (last_millisecond BETWEEN -1 AND 2199023255551),
    sequence integer NOT NULL CHECK (sequence BETWEEN 0 AND 4095),
    CHECK (last_millisecond >= 0 OR sequence = 0)
);

CREATE TABLE trading_import_pin_artifacts (
    content_sha256 text PRIMARY KEY CHECK (content_sha256 = encode(sha256(content_bytes), 'hex')),
    content_bytes bytea NOT NULL,
    byte_count bigint NOT NULL CHECK (byte_count = octet_length(content_bytes) AND byte_count BETWEEN 1 AND 262144)
);

CREATE TABLE trading_import_pin_origins (
    session_id bigint PRIMARY KEY,
    owner_member_id bigint NOT NULL,
    hash_rule_id text NOT NULL CHECK (hash_rule_id = 'TRADING_IMPORT_NORMALIZATION_PIN_HASH_V1'),
    manifest_sha256 text NOT NULL REFERENCES trading_import_pin_artifacts(content_sha256),
    profile_id varchar(100) NOT NULL,
    approval_evidence_sha256 text NOT NULL REFERENCES trading_import_pin_artifacts(content_sha256),
    terms_snapshot_id varchar(100) NOT NULL,
    terms_sha256 text NOT NULL REFERENCES trading_import_pin_artifacts(content_sha256),
    UNIQUE (session_id, owner_member_id),
    FOREIGN KEY (session_id, owner_member_id) REFERENCES trading_import_sessions(id, owner_member_id)
);

ALTER TABLE trading_import_sessions ADD COLUMN native_pin_origin_id bigint CHECK (native_pin_origin_id = id);
ALTER TABLE trading_import_sessions ADD CONSTRAINT native_pin_origin_fk
    FOREIGN KEY (native_pin_origin_id, owner_member_id) REFERENCES trading_import_pin_origins(session_id, owner_member_id)
    DEFERRABLE INITIALLY DEFERRED;
