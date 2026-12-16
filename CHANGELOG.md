# Version History

## Development

* Added two new Tango attributes: `healthState` for overall DLM health and `healthInfo` for reporting individual services that are not in an OK state.

## 2.5.1

* Addressed more high vulnerabilities, by upgrading starlette and cryptography.

## 2.5.0

* Added Tango documentation.
* The Tango device reads all the storage endpoints in the database.
* Upgraded the base image and dependencies to address CVE's (SDR-1762).
* Enabled security scanning jobs on all CI branch pushes.
* The Tango device polls the number of migrations in progress.
* Added basic HTTP-based health checks to the DLM Tango device for Rclone, PostgREST, Storage, Migration, Ingest, Request, and RabbitMQ, and a simple PostgreSQL connectivity check.
* Removed changes made to create-tables.sql after introduction of Liquibase, as already-executed changesets cannot be modified (MD5 mismatch)
* Make postgres client OCI image configurable
* Add initial Tango monitoring infrastructure, including the DLMMetrics device with placeholder attributes.
* Add data-item parent/child relationships and retrieval of container children.
* Updated project build system to `poetry>=2`.
* Added `get_storage_endpoints` to storage service.
* Added joins to `query_migrations` to get more information about storage and data item.
* Fixed migration service `copy_data_item` HTTP endpoint to return meaningful status codes on error.

## 2.4.0

### Updated

* Re-factored heuristics code into several modules, instead of a single file.
* New HighWaterMarkHeuristic and UpdateStorageUsageHeuristic and both of them added to default loop
* Allow shared PVC and mount points to be specified and file locations to be set.
* OID expiration heuristic
* Heuristics loop is now running UID and OID expiration as well as UpdateStorage

### Added

* `origin` column to dlm.migration table
* `metadata` column to dlm.migration table
* New UpdateStorageHeuristic
* Added `securityContext` support for `rabbitmq`, `rclone`, and `storage` Deployments, and `archive` StatefulSet.

### Fixed

* Removed a duplicate `volumes:` key from the outbox Deployment template that some YAML parsers reject.

## 2.3.0

### Changed

* Removed `rclone_remote_check` and replaced with `rclone_access`
* Made `rclone_access` accessible via REST interface.
* Renamed the test stack from `dlm-test-services` to `tests`.

### Removed

* All references to previous DB name `ska_dlm_meta`.

### Updated

* README
* Fixed heuristics to avoid erroneously deleting source data_items if target is not accessible.

### Added

* Make targets `integration-test`, `all-tests-keep` and `all-services-up`.
* Appropriate Pod dependencies.
* Sizes to `register_data_item`.
* Transactional Outbox Pattern with RabbitMQ

## 2.2.0

### Updated

* Upgraded ska-db-migrations to 0.9.1

### Added

* A reverse proxy to the docker-compose deployment and changed default ports to 80
* Support to delete container tree hierarchies
* ODA trigger that inserts a dlm.data_item when an execution block is added.
* dlm-archive stfp endpoint.
* pg_sphere to local db build.
* default dlm-archive storage endpoint.

## 2.1.0

### Added

* Publish migrations image to Gitlab registery.
* Heuristic to enable raising the OID phase of a data_item to an expected target_phase.
* Publish migrations image to Gitlab registry.

## 2.0.0

### Added

* Support for Liquibase.
* Make uid expiration and oid expiration configurable.
* `s3-no-check-bucket` flag to rclone copy for files.
* Add `target_phase` to `data_item` table.
* Add `target_phase` to `register_data_item`.
* Make storage phase configurable.
* Added heuristic engine
* Storage config now uses secret instead of configmap
* Fixed rclone image to 1.73.3

### Changed

* Updated `values.yaml` so that the chart deploys out-of-the-box.
* Updated ReadTheDocs

## Removed

* Old custom database migration scripts.
* Out-dated configuration files in `resources` directory.

## 1.3.2

### Changed

* Only generate new rclone ssh key if it doesn't exist on the shared drive

## 1.3.1

### Changed

* Track the job stats while rclone copy is in progress not when it's finished.

### Fixed

* Fixed a bug where the destination FS was not set on a file copy.

### Added

* Capture the rclone command in the database.

## 1.3.0

### Changed

* Changed rclone mount path to /dlm

### Fixed

* Verify that the user has CREATE permission in the DB before attempting to create a schema
* Fixed the error 'bearer_token' referenced before assignment
* Correctly handle the state of a data item after a failed or successful transfer
* Ensure DLM schema is created and search_path is set before running SQL scripts

### Added

* Add ability to add storage endpoint configuration to storage manager on startup
* Add ability to distribute rclone public key via REST endpoint get_ssh_public_key()

## 1.2.0

### Removed

* Remove ALTER TABLE ownership statements.
* Remove hardcoded `public` schema references in SQL scripts

### Changed

* Changed data_item.metadata column type from json to jsonb.

### Added

* Created common_types.py file for centralised type management.
* List of location facilities, as a lookup table
* ENUM definitions for location_type, location_country, config_type, storage_type, storage_interface, phase_type, item_state, checksum_method and mime_type.
* Set up the Helm chart infrastructure to support database patch releases via versioned SQL files.
* Added a patch SQL script for v1.1.2

## 1.1.3

* Add optional `root_path` to rclone config and rc commands

## 1.1.2

### Deprecated

* Deprecates 1.1.1 which had a CI failure (digicert) during OCI image build.

## 1.1.1

### Changed

* Fixed the RCLONE url line in k8s configmap.

## 1.1.0

### Added

* Support for Vault Secret Operator
* Optional date and storage_id filters for migration query

### Removed

* Support for Vault Agent Injector

### Changed

* Removed use of .svc.cluster.local from service names for compatability with LOW cluster.

## 1.0.0

### Added

* Added request service `PATCH` endpoints for modifying data items.
* Added benchmark utility for DLM migration.
* PostgREST connection details can be now obtained from Vault.

### Removed

* Removed dependency on `casacore` and `ska-sdp-metadata-generator` module.
* Removed HTTP POST call to the Data Product Dashboard.

### Changed

* Updated the `requests.post` call in the client `register_data_item` function to send metadata as JSON in the request body.
* Updated `register_data_item` with option `do_storage_access_check` to provide the client the ability to tell DLM server to not do `rclone_access` check.

## 0.2.0

### Added

* Added CICD deployment jobs for 3 targets: `ci-dev`, `integration` and `staging`
* Added configurable shared PVC options for Helm chart services
* Added data product api connection strings to Helm chart

### Changed

* Changed helm chart pod names to contain instance name
* Changed `migration/copy_data_item` endpoint from `GET` to `POST`
* Changed `storage/init_storage` options from `json_data` params to request body.
* Changed from gateway session authentication to bearer tokens

## 0.1.0

### Added

* Added FastAPI and Typer paramater documentation
* Added FastAPI and Keycloak OAuth
* Set up k8s tests to run only on CI scheduled builds
* Set up docker-compose as the main test target for gitlab testing
* Add optional pgweb IDE deployment

### Changed

* Decoupled unit testing from Minikube

## 0.0.1

* Bootstrap repo with ska-cookiecutter-pypackage
* Add `ska-dlm` CLI tool with initial set of sub-commands.
* Add base exceptions
* Add DB access utility functions
* Add `ska-dlm` Helm chart
