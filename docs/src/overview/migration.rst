.. _migration-flow:

Rclone migration flow
=====================

The Migration Manager queues requests; a separate worker owns an embedded Rclone
instance and performs the transfers. A migration is a **copy**, not a deletion of
the source. The source remains READY and its payload is retained.

Sequence diagram
----------------

.. image:: ../_static/img/migration_sequence.svg
   :alt: UML sequence diagram of request, staged copy, publication, completion, and failure.
   :width: 100%

Each ``COMMIT`` below is a durability boundary. Rclone copy and move submissions
are made **after** the corresponding database claim commits, outside the
transaction holding the migration row lock.

#. **Reserve:** ``copy_data_item`` locks a non-deleted READY source, rejects an
   active migration of that source and overlapping active destination paths,
   and resolves both storage configurations. It creates a CONSTRUCTING
   destination item and a queued migration in one transaction.
#. **Claim:** the worker holds PostgreSQL advisory locks for its configured
   worker name and a unique process generation. It selects up to 50 eligible
   migrations, uses ``FOR UPDATE SKIP LOCKED`` to avoid competing claims, and
   rotates batches to avoid starvation. It snapshots the registered source
   tree (UIDs, URIs, types, storage IDs and child edges), validates paths, and
   checks that no unowned stage already exists.
#. **Copy:** the worker commits a fresh execution ID, its owner generation and
   an attempt-isolated sibling stage
   ``<destination>.dlm-staging-<destination UID without hyphens>-<execution ID without hyphens>``.
   Legacy reservations retain support for their earlier reservation-only stage.
   The claim
   initially marks the submission outcome uncertain. It configures Rclone
   remotes and submits asynchronous ``operations/copyfile`` or ``sync/copy``.
   A second transaction records the job ID and clears that uncertainty.
#. **Poll:** the owning process polls ``job/status`` and, on completion, reads
   grouped ``core/stats``. A successful copy commits ``publication_pending``
   before any publication validation or move.
#. **Publish:** the worker revalidates the source snapshot, checks the stage's
   registered paths and types, and requires an absent final destination. It
   records a publication receipt (execution, source and destination identities,
   paths and, for explicitly local files, filesystem identity). The receipt
   and a fresh publication submission claim commit together. Only then does
   Rclone asynchronously move the stage using ``operations/movefile`` or
   ``sync/move``. The publication job ID is saved in another transaction.
#. **Complete:** after publication succeeds, the worker verifies the final
   registered tree, absence of the stage, and any local ownership proof.
   It updates the reserved root to READY, creates destination children with new
   UIDs, remaps their relationships and inserts child edges. These changes,
   ``complete=True``, the completion date, snapshot removal and a
   ``dlm.migration.update`` outbox event commit atomically.

Container copies include unregistered payload contents, such as measurement-set
tables. Verification checks registered paths and types and permits additional
contents; it does **not** read payloads or recompute checksums. Snapshot validation
detects metadata/tree changes, not arbitrary in-place changes to file contents.
The destination retains the source's stored checksum metadata.

Failure handling
----------------

``complete=True`` alone does not mean success: terminal copy failures also
complete. Inspect ``job_status.success``. A migration requiring manual
reconciliation remains incomplete, retaining its reservation and snapshot, and
is excluded from normal dispatch.

.. list-table::
   :header-rows: 1
   :widths: 25 45 30

   * - Failure
     - Worker action
     - Result / recovery
   * - Invalid request, missing READY source/configuration, or destination overlap
     - The API rejects the request and rolls back its transaction.
     - No new migration or reservation is committed.
   * - Queued-source/configuration/path/snapshot preparation failure
     - Records a terminal failure before submitting a copy. A missing source
       with an already prepared stage instead requires reconciliation.
     - The destination becomes IRRECONCILABLE, not DELETED. The source is not modified.
   * - Copy submission raises or its response has no valid integer job ID
     - Retains the uncertain committed execution claim; the RPC might have
       started despite the error.
     - A fenced copy claim can recover into an isolated new attempt. Unsafe
       ownership or publication evidence instead requires reconciliation.
   * - Transient polling error or malformed status
     - Logs the error and keeps the active job for a later poll.
     - No success or failure is inferred from an unavailable response.
   * - Rclone no longer knows the copy job
     - Recovers the interrupted execution when reservation, snapshot, stage
       ownership and execution fencing are valid.
     - A different process never polls the old process-local job ID.
   * - Retryable S3/SFTP copy failure
     - Uses grouped statistics: ``fatalError=True`` is terminal;
       ``retryError=True`` is retryable. Observed connection-refused errors
       are also retryable even when ``retryError=False``.
     - At most five copy attempts, including the first. Each retry revalidates
       the snapshot, uses a fresh execution ID and an isolated new stage;
       it does not resume a previous multipart upload.
   * - Retry delay or classification
     - Persists an aware UTC ``retry_after`` with exponential backoff:
       ``min(300, 10 * 2**retry_count)`` seconds multiplied by jitter in
       ``[0.5, 1.0]``. Missing retry statistics or an invalid deadline require
       reconciliation.
     - No retry before the saved deadline. A permanent failure or exhausted
       attempts finishes unsuccessfully.
   * - Terminal copy failure
     - Completes unsuccessfully, marks the destination IRRECONCILABLE with
       ``deleted=False`` and a null UID deletion date, and emits an update.
     - Retains source, final payload, snapshot and all abandoned stages.
       ``staging_cleanup_required``, ``staging_cleanup_paths`` and
       ``staging_cleanup_error`` describe evidence needing explicit cleanup.
   * - Changed source tree, existing destination, invalid receipt, or failed
       publication/verification
     - Marks the destination IRRECONCILABLE, retains the reservation and snapshot
       and requires reconciliation.
       Publication is not automatically retried.
     - The final destination may have been partially changed; retain and inspect
       both stage and destination.
   * - Publication submission error or unknown publication job
     - Attempts verification using the persisted receipt. Without a recorded
       successful publication job, only a valid local-file ownership proof
       permits completion.
     - S3/SFTP and container outcomes without successful job evidence require
       manual reconciliation.
   * - Temporary network/transport outage during publication verification
     - Saves the verification error and retries verification on later polls.
     - Remains CONSTRUCTING; never repeats an uncertain move merely because
       verification could not reach the backend.
   * - Database/outbox error
     - The database transaction rolls back; the worker logs the error and
       processes other migrations / retries its loop.
     - Remote effects cannot be rolled back. Persisted claims and receipts
       prevent silently adopting an uncertain result.
   * - Lease loss, process crash, or worker restart
     - Lease loss stops dispatch and closes the embedded Rclone instance.
       A new generation leaves live foreign owners alone. With a dead owner,
       it validates and fences the saved execution before recovery.
     - Do not poll another process's job IDs. A duplicate active worker name
       fails startup. Interrupted copies count against the five-attempt budget
       and retry after persisted backoff into a fresh stage. Recorded copy
       success resumes publication; uncertain publication requires proof or
       manual reconciliation.

Destination states and rollout
------------------------------

CONSTRUCTING starts with reservation and lasts through copy, retry, publication
and recoverable verification outages. READY is set only by successful atomic
finalization. IRRECONCILABLE preserves a destination that cannot safely become
READY: permanent/exhausted failures complete unsuccessfully, whereas ambiguous
outcomes remain incomplete and continue blocking overlapping requests.

Neither new state counts as a usable replica or is eligible for automatic
lifecycle deletion. Retained data still counts toward storage usage. Ordinary
ingestion continues to use INITIALISED; the migration source remains unchanged.
Destination child metadata is created only when the root becomes READY.

Apply the Liquibase changesets in ``2.6_release.sql`` before starting updated services. Stop
old workers during rollout: their failure behavior is not compatible with these
states. The enum changes commit before the backfill uses the new labels.
Active INITIALISED destination reservations become CONSTRUCTING, or
IRRECONCILABLE when already quarantined. Historical DELETED rows are preserved.
PostgreSQL enum labels cannot simply be removed on rollback; keep the schema
addition and reconcile new-state records before reverting application code.

Manual reconciliation
---------------------

Stop the owning worker and confirm that no previous process can still write.
Inspect ``job_status.error`` and ``job_status._dlm_worker`` for the stage,
execution IDs, receipt and publication status; also inspect cleanup flags.
Compare source, stage and final destination with the saved snapshot and any
local-file identity evidence. Preserve unrelated destination data.

Do not merely clear ``reconciliation_required`` or reuse a job ID: Rclone jobs
belong to one embedded process, and an RPC may have succeeded before its database
result was saved. Decide whether the payload can be adopted or whether the owned
stage/reservation must be cleaned up before arranging a new request. There is no
automatic operator reconciliation API in this flow.

Do not mark IRRECONCILABLE items DELETED merely to hide a migration failure.
Cleanup and any metadata repair are explicit operator decisions after all old
writers have been stopped. Abandoned stages may contain late writes from a
previous process and are never automatically published or purged.
