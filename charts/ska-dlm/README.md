# SKA Data Lifecycle Management Chart

This chart installs the DLM services, including PostgREST and, optionally, a local PostgreSQL instance for development purposes.

The main configuration options are:

 * `global.ingress.enabled`: If set to false, no Ingress resources will be created, meaning external access to services like pgweb and PostgREST will be unavailable. Set to true to expose these services outside the cluster.
 * `postgresql.enabled`: If true, a local PostgreSQL instance will be deployed. Otherwise, an external PostgreSQL service is assumed.
 * `postgresql.primary.persistence.enabled`: If enabled, PostgreSQL will persist data between executions, otherwise it will start from scratch each time.
 * `ska-db-migrations.runMigrations`: True by default. When enabled, a Liquibase job is run to apply database migrations during deployment.

## RabbitMQ and Outbox

The chart can deploy a RabbitMQ broker and an outbox relay that publishes database outbox events to RabbitMQ.

* `rabbitmq.enabled`: Set to `true` to deploy a local RabbitMQ service. The default is `true`.
* `rabbitmq.auth.username` and `rabbitmq.auth.password`: Credentials for the RabbitMQ broker. The defaults are `guest` / `guest`.
* `rabbitmq.port` and `rabbitmq.management.port`: AMQP and management interface ports. The defaults are `5672` and `15672`.
* `rabbitmq.securityContext`: Pod-level security context configuration for the RabbitMQ pod.
* `outbox.enabled`: Set to `true` to deploy the outbox relay. The default is `true`.
* `outbox.rabbitmq.url`: Optional custom RabbitMQ connection URL. If left empty, the outbox relay uses the in-cluster RabbitMQ service URL.
* `outbox.rabbitmq.exchange`: RabbitMQ exchange used by the outbox relay. The default is `dlm.outbox`.
* `outbox.rabbitmq.pollInterval`: How often the outbox relay checks for pending messages, in seconds. The default is `10`.
* `outbox.rabbitmq.batchSize`: Number of outbox events to process per poll. The default is `50`.

## Authentication

Database authentication details for PostgREST are provided via a Kubernetes 'Secret'.

* `postgrest.db_auth_secret.create`: Whether to create the Secret.

  * If `true` (default for `postgresql.enabled=true`), the Secret is created automatically using the credentials defined under `postgresql.auth`:

    - `postgresql.auth.username`
    - `postgresql.auth.password`
    - `postgresql.auth.database`

  * If `false`, an existing Secret must be provided via
    `ska-db-migrations.dbCredentialsSecretName`.

* In all cases, the Secret must contain the following keys:
  `PGHOST`, `PGUSER`, `PGPASSWORD` and `PGDATABASE`.

## Shared volume

In order for data to be shared between pods, it's important to ensure that the PVC `global.sharedpvc` is instantiated.

A Helm pre-install/pre-upgrade Job creates an RSA SSH key pair in a Kubernetes Secret if the configured Secret does not already exist. Storage, ingest, heuristics, the migration worker, and the archive mount that Secret; the storage service exposes its public key through `get_ssh_public_key`. The pair is no longer stored on `global.sharedpvc`. Existing PVC keys are not imported, so external SFTP endpoints must authorize the newly generated public key.

* `sshKey.secretName`: Optional Secret name. Defaults to `<fullname>-rclone-ssh-key`.
* `sshKey.mountPath`: Read-only mount path for `id_rsa` and `id_rsa.pub`.
* `sshKey.bootstrap.kubectl` and `sshKey.bootstrap.sshKeygen`: Images and versions for the bootstrap Job. The first must contain `kubectl` and a shell; the second must contain `ssh-keygen` and a shell.
* `global.sharedpvc.mountPath`: Mount path for the shared DLM data PVC; defaults to `/dlm`.

The Secret is mounted read-only with mode `0440`. The key-consuming workloads default to `fsGroup: 1000`; configure their pod-level security contexts if your runtime uses different IDs:

* `storage.securityContext`
* `ingest.securityContext`
* `heuristics.securityContext`
* `rcloneWorker.securityContext`
* `archive.securityContext`

Key rotation is a coordinated manual operation, not an automatic process. On Kubernetes, delete the configured Secret and run a Helm upgrade to generate a replacement. In Docker Compose, stop the services and remove the project-scoped `rclone-ssh-keys` volume. In either case, update remote SFTP `authorized_keys` with the replacement public key and restart the archive and DLM workloads before relying on the new key.

## Rclone Migration Worker

The storage service and `rcloneWorker` StatefulSet embed Rclone through its `librclone` C API and Python `ctypes` binding. They load backend configuration from the database and execute operations locally; no remote Rclone RC config-push endpoint is required. The worker submits copies asynchronously, polls their job status, then finalizes the destination data-item records. Each StatefulSet replica has a stable worker ID across Pod replacement. On startup, unfinished migrations assigned to that worker are marked for manual reconciliation because the previous worker may still be operating. Set `rcloneWorker.image` and `rcloneWorker.version` to configure the worker image independently of the migration service; `rcloneWorker.imagePullPolicy` controls image pulls. Set `rcloneWorker.replicas` to run multiple workers; database row locking lets workers share the queue. `rcloneWorker.pollInterval` controls the interval between queue scans. Storage and worker pods mount the shared data PVC at `global.sharedpvc.mountPath` and mount the SSH key Secret separately for SSH endpoints.

Publication checks that the destination is absent, but the check and Rclone move are not atomic. An external writer racing publication may have its data overwritten. Coordinate writers to the destination and staging paths, and keep the source immutable throughout the migration.

The default worker image tag is older than these worker changes. Build and publish the intended image, then set `rcloneWorker.version` to its actual tag before deploying; the default tag does not include these safeguards.

For Docker Compose, scale the worker service with `docker compose -f tests/dlm.docker-compose.yaml up --scale dlm_rclone_worker=2`. The worker uses `restart: unless-stopped`, which restarts a failed container with its existing worker identity; removing and recreating a scaled container gives it a new identity and does not recover its prior migrations.

Before upgrading an existing Helm release from the Deployment-based worker to the StatefulSet, allow its in-flight migrations to finish. The old Deployment Pod names differ from the new stable StatefulSet replica IDs.

## Database Migrations

Database migrations are managed by the `ska-db-migrations` subchart using Liquibase. Migrations are automatically executed by a Kubernetes Job as part of the Helm deployment process.

To configure migrations:

* `ska-db-migrations.runMigrations`: Set to `true` (default) to run migrations on deploy.
* `ska-db-migrations.liquibase.contextFilter`:
    * Controls only changesets explicitly tagged for optional setup operations such as role, database, schema, or external-trigger creation.
    * Ordinary schema migrations in the master `changelog.yaml` do not need a release context; Liquibase applies each changeset once and records it in `DATABASECHANGELOG`.

SQL migration scripts are located in `initdb-scripts/` and organized by the master `changelog.yaml` file. Add new migrations there without a context to have them considered on each Liquibase update; Liquibase skips changesets it has already recorded. Use Liquibase's `runAlways` attribute only when a changeset must execute on every update.


## Storage Manager

There is an option to create multiple locations when the storage manager starts by adding the following list of named values:
```
locations:
    - name: name of the location (free text – no enum or lookup constraints)
      type: type of storage ("local-dev", "low-integration", "mid-integration", "low-operations", "mid-operations")
      country: country where storage is located ("AU", "AZ", "UK")
      city: city where the storage is located
      facility: specific location ("SRC", "STFC", "AWS", "Google", "Pawsey Centre", "external", "local")

    - name: ...
      type: ...
```

There is an option to create multiple storage endpoints when the storage manager starts by adding the following list of named values:

```
endpoints:
  - name: storage name (free text – no enum or lookup constraints)
  - location: name of existing location endpoint
  - storage_type: type of storage endpoint ("filesystem", "objectstore", "tape")
  - interface: storage interface ("posix", "s3", "sftp", "https")
  - root_directory: root directory of mount point.
  - storage_phase: resilience level of the storage ("GAS", "LIQUID", "SOLID")
  - config:
      - name: rclone storage name
      - type: rclone storage type i.e. ("s3", "alias", ...)
      - parameters: rclone parameters as a json dictionary

  - name: ...
  - location: ...
```

* Set `storage.endpointSecretName` to the name of predefined Kubernetes Secret containing rclone configuration parameters for one or more storage endpoints.
The Secret name itself does not need to match any endpoint name. However, each key inside the Secret must match the corresponding `storage.endpoints[].name` value in `values.yaml`.
During Helm rendering, the `config.parameters` value for an endpoint will be replaced by the JSON content stored in the matching Secret key.
If `storage.endpointSecretName` is empty, then the `config.parameters` will remain unchanged.

### Storage Endpoint Examples

#### S3 Endpoint

```
endpoints:
  - name: dlm-storage
    location: AWS
    storage_type: objectstore
    interface: s3
    root_directory: /dlm-storage
    storage_phase: SOLID
    config:
      name: dlm-storage
      type: s3
      parameters: {"access_key_id": "access key",
                    "provider": "AWS",
                    "secret_access_key": "secret key",
                    "region": ap-southeast-2,
                    "location_constraint": ap-southeast-2}
```
Alternatively, `config.parameters` values can be sourced from an existing Kubernetes Secret instead of being defined directly in `values.yaml`.
For example, given a Secret named `s3-example-secret` containing:
```
dlm-storage: {
  "access_key_id": "access key",
  "provider": "AWS",
  "secret_access_key": "secret key",
  "region": "ap-southeast-2",
  "location_constraint": "ap-southeast-2"
  }
```
It is possible to reference the Secret in `values.yaml` as follows:
```
endpointSecretName: "s3-example-secret"
endpoints:
  - name: dlm-storage
    ...
    config:
      name: dlm-storage
      type: s3
      parameters: {}
```

#### SFTP Endpoint
```
  endpoints:
    - name: SFTEndpoint
      location: DP
      storage_type: filesystem
      interface: posix
      storage_phase: GAS
      root_directory: /
      config:
        name: SFTEndpoint
        type: sftp
        parameters: {"host":"myhost.com.au",
                     "user": "myuser",
                     "pass": "",
                     "key-pem": -----BEGIN RSA PRIVATE KEY-----\nMaMbaIXtE\n0gAMbMbaSsd\nMbaass\n-----END RSA PRIVATE KEY-----}
```
`key-pem` can be generated by running the command: `awk '{printf "%s\\n", $0}' < ~/.ssh/id_rsa`

Alternatively, one can specifiy the location of the key file by using `key_file`.

Note that the public key must be put in the `authorized_keys` on the end point.


## Tango device

To deploy the Tango device DLMMetrics:

  * Set ``tango.enabled`` : ``true``

Then review the other Tango configurations described in [RTD](https://developer.skao.int/projects/ska-data-lifecycle/en/latest/guides/installation/helm_install.html#tango-device-configuration).


## API Gateway

To install the OAuth API gateway:

  * Set `gateway.enabled` = `true`
  * Set `image` to the registry path of the container image.
  * Set `version` to the container image version.
  * Set `gateway.secret.name` to the name of the k8 secret (see below).

Create a k8 secret with the following Entra configuration items obtained by SKAO IT:

  * `PROVIDER` = `ENTRA`
  * `TENANT_ID` = `<Tenant ID>`
  * `CLIENT_ID` = `<Client ID>`
  * `CLIENT_CRED` = `<Client credential>`

Both `gateway.enabled` must be set `true` and `gateway.secret.name` has to be supplied for the gateway pod to be deployed.

## Benchmark

To run the benchmarking pod:

  * Set `benchmark.enabled` = `true`
  * Set `benchmark.name` = `register` or `migrate`
  * Set `benchmark.config.host` = hostname of the DLM gateway
  * Set `benchmark.config.token` = auth token
  * If `benchmark.name` = `migrate`:
    * `benchmark.config.sourceFile` = name of the migration yaml config file (must be created in the directory `charts/ska-dlm/benchmark`)
    * `benchmark.config.mountPath` = location in the pod the migration yaml config file will be copied

1) Setup port forwarding on the benchmark pod to port: `8089`
2) In a browser, navigate to `http://localhost:8089`. Now you should see a Locust GUI.
3) Click START

For details on the benchmark configuration, see the [documentation](../../scripts/README.md).

Database migrations are now managed using [Liquibase](https://www.liquibase.com/). Future schema changes will be defined in the Liquibase changelog.

## Test Deployment

### Minikube Setup

* Start minikube (this is what was used during development but have confirmed other smaller values work)
  ```sh
  minikube start --disk-size 64g --cpus=6 --memory=16384
  ```

* If not already done, you will need to enable the ingress plugin:
  ```sh
  minikube addons enable ingress
  ```

* From the root directory of this repository, install Helm chart dependencies (as defined in `Chart.yaml` / `Chart.lock`):
  ```sh
  make k8s-dep-build
  ```

- Depending on you system you may also need to run `minikube tunnel` in a separate terminal (notably [M1 Macs](https://github.com/kubernetes/minikube/issues/13510)). In this case, you can access ingress services via `localhost` instead of `minikube ip`.


### pgweb (optional)

Web IDE access to Postgres can be enabled by deploying pgweb in the cluster by adding `--set pgweb.enabled=true` to `K8S_CHART_PARAMS` in the project `Makefile`, or by setting `pgweb.enabled=true` in `values.yaml`. Once deployed, the pgweb interface can be accessed by port-forwarding the pgweb service or pod. For example, when using k9s, select the ``pgweb`` pod and press ``Shift+F`` to forward the default port (``8081``). Then open a browser and navigate to ``http://localhost:8081/``.
Log in using the appropriate database credentials. If you deployed a local Postgres instance, these correspond to the values defined under ``postgresql.auth`` in your ``values.yaml`` file.

With public network access to the development k8s cluster:

* navigate a browser to `http://<minikube ip>/pgweb/` (or with minikube tunneling, `http://localhost/pgweb/`)
* Select the scheme option
* Enter the URL `postgres://ska_dlm_admin:password@<helm-release>-postgresql.<host>:<port>/ska_dlm_testing?sslmode=disable`.
Example of `<host>` on the DP cluster: *dp-shared.svc.cluster.local*

### Running Helm Chart Tests

#### k8s tests

Run the following to test against the running test deployment:
```sh
make k8s-install-chart
make k8s-test
```

Alternatively, installing, testing and uninstalling can be performed manually by running the following respective commands:

```sh
make k8s-install-chart
make k8s-do-test
make k8s-uninstall-chart
```

## Cluster Deployment

To deploy in a cluster k8s environment, DevOps can:

* Select the Kubernetes environment via `export KUBECONFIG="path to kubeconfig"`
* Modify the `resources/<location>-values.yaml` file to override helm values
* Install chart dependencies and build them:

```bash
make k8s-dep-build

KUBE_NAMESPACE=<prod-namespace> HELM_RELEASE=<prod-release-name> HELM_VALUES=resources/<values_file> K8S_SKIP_NAMESPACE=1 make k8s-install-chart
```

* Uninstall a previously deployed release using the following commands:

```bash
KUBE_NAMESPACE=<prod-namespace> HELM_RELEASE=<prod-release-name> HELM_VALUES=resources/<values_file> K8S_SKIP_NAMESPACE=1 make k8s-uninstall-chart
```
