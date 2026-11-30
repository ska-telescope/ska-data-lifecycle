--changeset dlm:2.6-migration-snapshots
CREATE TABLE IF NOT EXISTS dlm.migration_snapshot_item (
    migration_id bigint NOT NULL REFERENCES dlm.migration(migration_id) ON DELETE CASCADE,
    source_uid uuid NOT NULL,
    uri varchar NOT NULL,
    item_type varchar NOT NULL,
    storage_id uuid NOT NULL,
    PRIMARY KEY (migration_id, source_uid)
);

CREATE TABLE IF NOT EXISTS dlm.migration_snapshot_edge (
    migration_id bigint NOT NULL REFERENCES dlm.migration(migration_id) ON DELETE CASCADE,
    parent_uid uuid NOT NULL,
    child_uid uuid NOT NULL,
    PRIMARY KEY (migration_id, parent_uid, child_uid)
);
