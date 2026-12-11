--liquibase formatted sql

-- SQL script for release 2.6

--changeset dlm:2.6-migration

ALTER TABLE dlm.migration
    ADD COLUMN IF NOT EXISTS uid uuid,
    ADD COLUMN IF NOT EXISTS destination_uid uuid,
    ADD COLUMN IF NOT EXISTS destination_path varchar,
    ADD COLUMN IF NOT EXISTS execution_id uuid,
    ADD COLUMN IF NOT EXISTS host_id varchar;

UPDATE dlm.migration AS migration
SET uid = (
    SELECT data_item.uid
    FROM dlm.data_item AS data_item
    WHERE data_item.oid = migration.oid
      AND data_item.storage_id = migration.source_storage_id
    ORDER BY data_item.uid_creation, data_item.uid
    LIMIT 1
)
WHERE migration.uid IS NULL;

UPDATE dlm.migration AS migration
SET destination_uid = (
    SELECT data_item.uid
    FROM dlm.data_item AS data_item
    WHERE data_item.oid = migration.oid
      AND data_item.storage_id = migration.destination_storage_id
    ORDER BY data_item.uid_creation, data_item.uid
    LIMIT 1
)
WHERE migration.destination_uid IS NULL;

ALTER TABLE dlm.migration
    ALTER COLUMN job_id DROP NOT NULL,
    ALTER COLUMN url DROP NOT NULL,
    DROP COLUMN IF EXISTS oid;

--changeset dlm:2.6-migration-snapshots
CREATE TABLE IF NOT EXISTS dlm.migration_snapshot_item (
    migration_id bigint NOT NULL REFERENCES dlm.migration(migration_id) ON DELETE CASCADE,
    source_uid uuid NOT NULL,
    uri varchar NOT NULL,
    item_type varchar NOT NULL,
    storage_id uuid NOT NULL,
    PRIMARY KEY (migration_id, source_uid)
);

-- Keep edges as rows: data_item_children permits multiple parents per child,
-- so a single parent column on migration_snapshot_item would lose relationships.
-- Row storage also lets the worker compare large snapshots as sets instead of
-- rewriting and parsing one potentially large JSON value.
CREATE TABLE IF NOT EXISTS dlm.migration_snapshot_edge (
    migration_id bigint NOT NULL REFERENCES dlm.migration(migration_id) ON DELETE CASCADE,
    parent_uid uuid NOT NULL,
    child_uid uuid NOT NULL,
    PRIMARY KEY (migration_id, parent_uid, child_uid)
);

--changeset dlm:migration-item-state-enum
ALTER TYPE dlm.item_state ADD VALUE IF NOT EXISTS 'CONSTRUCTING';
ALTER TYPE dlm.item_state ADD VALUE IF NOT EXISTS 'IRRECONCILABLE';

--changeset dlm:migration-item-state-backfill
UPDATE dlm.data_item AS destination
SET item_state = CASE
        WHEN migration.job_status ->> 'reconciliation_required' = 'true'
            THEN 'IRRECONCILABLE'::dlm.item_state
        ELSE 'CONSTRUCTING'::dlm.item_state
    END,
    uid_deletion = NULL
FROM dlm.migration AS migration
WHERE destination.uid = migration.destination_uid
  AND destination.uid <> migration.uid
  AND destination.storage_id = migration.destination_storage_id
  AND destination.item_state = 'INITIALISED'
  AND destination.deleted = FALSE
  AND migration.complete = FALSE;
