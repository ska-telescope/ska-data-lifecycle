1) DB Changes

Change OID in the migration table to UID. Use the UID instead of OID (dont use a FK).
Keep the nullable `job_id` column and store the Rclone asynchronous job ID in it.
Add execution_id (UUID) and host_id (string) to the migration table.
Do not add a data-item `MIGRATING` state or the unused `source_item_state` migration column.
The 2.5 release schema provides the other required migration columns.


2) I want to refactor _copy_data_item.

Replace all the old postgrest calls to use the new SQLAlchemy i.e. query_data_item, check_item_on_storage, check_item_on_storage, query_storage (source, dest) should be replaced by one query (dont remove the old funtions create new ones), if not possible then more.
Create the migration under a locked data-item row. Prevent a second copy while an incomplete migration exists for the same source item; do not change the source item's state.


3) I want the Rclone services to be a container that tracks and handles migration of data items.

The Rclone service must use librclone with Python bindings.

This new Rclone service gets the migration record (on a poll timer), looks up the source data item using the UID updates and sets the execution_id, host_id of the rclone instance which is dealing with the copy/move.
The services would then lookup the rclone configuration from the storage config table then use the config in the Rclone API copy. Submit copies asynchronously, persist the returned Rclone job ID, and poll job status. After copy of a container, it should recreate the data_item tree (children) on the destination side within the database.
Make sure you do a forupdate in logical transaction blocks for updating data_item so everything is consistent i.e submitting to rclone, recrating data_item tree on destination

Should be able to have multiple copies of Rclone service via helm config or docker compose.


This means that the migration service no longer needs to _update_migration_statuses.
