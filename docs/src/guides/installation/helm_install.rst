Helm Install
=============

For help on installing ska-dlm *client*, please refer to the `dlm-client documentation <https://developer.skatelescope.org/projects/ska-dlm-client/en/latest/>`_.

To install the DLM server services on a Kubernetes cluster, e.g., the DP cluster, start by cloning the repository (if not already present):

.. code-block:: bash

    git clone --recurse-submodules https://gitlab.com/ska-telescope/ska-data-lifecycle.git

Retrieve the available release tags and check out the desired release:

.. code-block:: bash

    cd ska-data-lifecycle
    git fetch --tags
    git tag --list
    git checkout <release-tag>

Configure the Helm chart
-------------------------

Configure the ``values.yaml`` file to match your environment and deployment requirements.

**The main configuration options are:**

* ``global.ingress.enabled``: If set to false, no Ingress resources will be created, meaning external access to services like pgweb and PostgREST will be unavailable. Set to true to expose these services outside the cluster.
* ``postgresql.enabled``: If true, a local PostgreSQL instance will be deployed. Otherwise, an external PostgreSQL service is assumed, and auth details must be given through a secret (via ``ska-db-migrations.dbCredentialsSecretName``).
* ``postgresql.primary.persistence.enabled``: If enabled, PostgreSQL will persist data between executions; otherwise it will start from scratch each time.
* ``ska-db-migrations.runMigrations``: True by default. When enabled, a Liquibase job is run to apply database migrations during deployment.

Authentication
---------------

Database authentication details for PostgREST are provided via a Kubernetes ``Secret``.

- ``postgrest.db_auth_secret.create``: Whether to create the Secret.

  * If ``true`` (default for ``postgresql.enabled=true``), the Secret is created automatically
    using the credentials defined under ``postgresql.auth``:

    - ``postgresql.auth.username``
    - ``postgresql.auth.password``
    - ``postgresql.auth.database``

  * If ``false``, an existing Secret must be provided via
    ``ska-db-migrations.dbCredentialsSecretName``.

- In all cases, the Secret must contain the following keys:
  ``PGHOST``, ``PGUSER``, ``PGPASSWORD`` and ``PGDATABASE``.

Shared volume
--------------

In order for data to be shared between pods, ensure that the PVC ``global.sharedpvc`` is instantiated.
A pre-install/pre-upgrade Job creates an RSA SSH key pair in a Kubernetes Secret if the configured Secret does not already exist. Storage, ingest, heuristics, the migration worker, and the archive mount the Secret; the Storage API exposes the public key through ``get_ssh_public_key``. The pair is no longer stored on ``global.sharedpvc``. Existing PVC keys are not imported, so external SFTP endpoints must authorize the newly generated public key.

* ``sshKey.secretName``: Optional Secret name. Defaults to ``<fullname>-rclone-ssh-key``.
* ``sshKey.mountPath``: Read-only mount path for ``id_rsa`` and ``id_rsa.pub``.
* ``sshKey.bootstrap.kubectl`` and ``sshKey.bootstrap.sshKeygen``: Images and versions for the bootstrap Job. The first must contain ``kubectl`` and a shell; the second must contain ``ssh-keygen`` and a shell.
* ``global.sharedpvc.mountPath``: Mount path for the shared DLM data PVC (defaults to ``/dlm``).

The Secret is mounted read-only with mode ``0440``. The key-consuming workloads default to ``fsGroup: 1000``; configure their pod-level security contexts if your runtime uses different IDs:

* ``storage.securityContext``
* ``ingest.securityContext``
* ``heuristics.securityContext``
* ``rcloneWorker.securityContext``
* ``archive.securityContext``

Key rotation is a coordinated manual operation, not an automatic process. On Kubernetes, delete the configured Secret and run a Helm upgrade to generate a replacement. In Docker Compose, stop the services and remove the project-scoped ``rclone-ssh-keys`` volume. In either case, update remote SFTP ``authorized_keys`` with the replacement public key and restart the archive and DLM workloads before relying on the new key.

Pgweb
------

Web IDE access to Postgres can be enabled by deploying pgweb in the cluster by setting ``pgweb.enabled`` : ``true``. Once deployed, the pgweb interface can be accessed by port-forwarding the pgweb service or pod. For example, when using k9s, select the ``pgweb`` pod and press ``Shift+F`` to forward the default port (``8081``). Then open a browser and navigate to ``http://localhost:8081/``.
Log in using the appropriate database credentials. If you deployed a local Postgres instance, these correspond to the values defined under ``postgresql.auth`` in your ``values.yaml`` file.


.. _database-migrations:

Database Migrations
---------------------

Database migrations are executed by Kubernetes Job resources as part of the Helm deployment process.
These Jobs run Liquibase to apply schema changes defined in the migration scripts.

Migrations are managed by the ``ska-db-migrations`` subchart and are enabled by default.
When enabled, a short-lived Job is created during deployment to run the Liquibase changelog
against the configured PostgreSQL database.

The behaviour of the migration process can be controlled using Helm values, such as:

* ``ska-db-migrations.runMigrations``: Set to ``true`` (default) to run migrations on deploy.

   * If migrations are disabled (not recommended), the database must be pre-initialised and already conform to the latest schema version before deployment.

* ``ska-db-migrations.liquibase.contextFilter``: Controls which changesets are applied.

   * Set to ``create-roles,create-db,create-schema`` to run all changesets, including role creation, database creation and schema creation (if the role has permission).
   * Set to ``default`` to run only standard application schema changes, skipping steps that require database-level privileges (like creating the roles/database/schema themselves). This is intended for use with sandboxed roles.


Storage Manager
----------------

There is an option to create multiple locations when the storage manager starts by adding:

``locations``:

  - ``name``: name of the location (free text – no enum or lookup constraints)
  - ``type``: type of storage (``local-dev``, ``low-integration``, ``mid-integration``, ``low-operations``, ``mid-operations``)
  - ``country``: country where storage is located (``AU``, ``AZ``, ``UK``)
  - ``city``: city where the storage is located
  - ``facility``: specific location (``SRC``, ``STFC``, ``AWS``, ``Google``, ``Pawsey Centre``, ``external``, ``local``)

  - ``name``: ...
  - ``type``: ...

There is also an option to create multiple **storage** endpoints when the storage manager starts by adding the following list of named values:


``endpoints``:

  - ``name``: storage name (free text – no enum or lookup constraints)
  - ``location``: name of existing location endpoint
  - ``storage_type``: type of storage endpoint (``filesystem``, ``objectstore``, ``tape``)
  - ``interface``: storage interface (``posix``, ``s3``, ``sftp``, ``https``)
  - ``root_directory``: root directory of mount point.
  - ``storage_phase``: storage phase (``GAS``, ``LIQUID``, ``SOLID``)
  - ``config``:

      - ``name``: rclone storage name
      - ``type``: rclone storage type i.e. (``s3``, ``alias``, ...)
      - ``parameters``: rclone parameters as a json dictionary

  - ``name``: ...
  - ``location``: ...


* Set ``storage.endpointSecretName`` to the name of the predefined k8 secret. The secret can contain the rclone secrets for a named storage endpoint. The ``config.parameters`` value for an endpoint will be replaced by the secret value if the secret key matches the name of the storage endpoint.

If ``storage.endpointSecretName`` is empty, then the ``config.parameters`` will remained unchanged.

Storage Endpoint Examples
------------------------------

**SFTP Endpoint example:**

.. code-block:: shell

  endpoints:
    - name: SFTEndpoint
      location: DP
      storage_type: filesystem
      interface: posix
      root_directory: /
      storage_phase: GAS
      config:
        name: SFTEndpoint
        type: sftp
        parameters: {"host":"myhost.com.au",
                    "user": "myuser",
                    "pass": "",
                    "key-pem": -----BEGIN RSA PRIVATE KEY-----\nMaMbaIXtE\n0gAMbMbaSsd\nMbaass\n-----END RSA PRIVATE KEY-----}

``key-pem`` can be generated by running the command: ``awk '{printf "%s\\n", $0}' < ~/.ssh/id_rsa``

Alternatively, one can specifiy the location of the key file by using ``key_file``.

Note that the public key must be put in the ``authorized_keys`` on the end point.


**S3 Endpoint example**

.. code-block:: shell

  endpoints:
    - name: dlm-archive
      location: AWS
      storage_type: objectstore
      interface: s3
      root_directory: /dlm-archive
      storage_phase: SOLID
      config:
        name: dlm-archive
        type: s3
        parameters: {"access_key_id": "access key",
                    "provider": "AWS",
                    "secret_access_key": "secret key",
                    "region": "ap-southeast-2",
                    "location_constraint": "ap-southeast-2"}


.. _tango-helm-configuration:

Tango Device Configuration
--------------------------

DLM provides a Tango device (``DLMMetrics``) for monitoring the DLM subsystem, including service health, storage endpoints, and migrations in progress. The Tango device is deployed using the ``ska-tango-devices`` Helm subchart (which in turn depends on the `ska-tango-util
<https://gitlab.com/ska-telescope/ska-tango-charts/-/tree/main/charts/ska-tango-util>`_ Helm library chart).

**Configurations in the parent chart (**\ ``ska-dlm``\ **):**

The configurations for deploying the Tango device ``DLMMetrics`` are listed below, in logical order rather than in order of appearance in ``values.yaml``:

  * Set ``tango.enabled``: ``true`` to enable deployment of the ``DLMMetrics`` Tango device.
  * ``global.operator``: Whether to use the SKA Tango Operator to manage the deployment of the Tango device. The ``ska-tango-devices`` chart supports both operator and operator-less deployments.

    - If ``true``, the Helm chart generates a ``DeviceServer`` custom resource, and the Tango Operator manages the deployment of the device server. This requires the Tango Operator to be available in the Kubernetes cluster.
    - If ``false``, the Helm chart generates the Kubernetes resources required to deploy the device server directly, without relying on the Tango Operator.

  * ``tango.database.enabled``: Whether DLM should deploy its own Tango database or connect to an existing one.
  * ``global.tango_host``: Address of the Tango database to connect to. This must be configured whenever the Tango device is enabled.

    - If ``tango.database.enabled`` is ``true``, set this to ``tango-databaseds:10000``.
    - If ``tango.database.enabled`` is ``false``, specify the address of an existing Tango database (``<service_name>.<namespace>:<port>``).

**Configuration in the** ``ska-tango-devices`` **subchart**

The following settings, configured under ``ska-tango-devices`` in the ska-dlm values file, are those that a DLM deployer is most likely to need to configure or override. For a full list of available configuration options, refer to the `ska-tango-devices README <https://gitlab.com/ska-telescope/ska-tango-devices/-/blob/main/README.md>`_.

* ``devices``: Defines the configuration properties of individual Tango devices, grouped by Tango device class.

  - ``DLMMetrics``: Tango device class, containing the configuration of each device of this class, keyed by device name.

    - ``dlm/metrics/0``: Tango device name, following the naming convention ``domain/family/member``. The following properties are configured for this device:

      - ``polling_interval``: Interval between DLM metrics updates, in milliseconds. Defaults to ``10000`` (10 seconds).
      - ``LoggingLevelDefault``: Default Tango logging level (e.g. ``4`` for INFO or ``5`` for DEBUG).

* ``deviceServerTypes``: Defines how each type of device server is deployed (image, environment variables, resources, etc.).

  - ``DLMMetrics``: The device server type.

    - ``image``: Container image used to deploy the Tango device server.
    - ``device_classes``: ``- 'ska_dlm.dlm_tango.dlm_metrics_device.DLMMetrics'``
    - ``env``: Environment variables, including the DLM service URLs used for health monitoring:

      - ``DLM_IMAGE``: DLM container image reported by the Tango device. E.g., artefact.skao.int/ska-data-lifecycle:2.5.0

      The following service URLs must correspond to the Kubernetes service names and ports of the deployed DLM instance. Check these carefully because the defaults will likely need to be overridden. Embedded Rclone worker health is checked through its PostgreSQL connection.

      - ``DLM_POSTGREST_URL``: PostgREST service URL.
      - ``DLM_HEURISTICS_URL``: Heuristics service URL (not yet implemented in release 2.5.0).
      - ``DLM_STORAGE_URL``: DLM storage service URL.
      - ``DLM_MIGRATION_URL``: DLM migration service URL.
      - ``DLM_INGEST_URL``: DLM ingest service URL.
      - ``DLM_REQUEST_URL``: DLM request service URL.
      - ``DLM_RABBITMQ_URL``: RabbitMQ management HTTP endpoint (port ``15672``).

  - ``secrets``: [WIP, `MR !39 <https://gitlab.com/ska-telescope/ska-tango-devices/-/merge_requests/39>`_]. Kubernetes secret containing the PostgreSQL connection details required to connect to the dlm database. The PostgreSQL credentials are injected as environment variables. The following environment variables must be populated from the secret:

    - ``PGHOST``: PostgreSQL hostname.
    - ``PGPORT``: PostgreSQL port.
    - ``PGUSER``: PostgreSQL username.
    - ``PGPASSWORD``: PostgreSQL password.
    - ``PGDATABASE``: PostgreSQL database name.

  - ``resources``: CPU and memory requests and limits for the Tango device.
  - ``livenessProbe`` and ``readinessProbe``: Configuration of the Tango device's Kubernetes health probes.

* ``deviceServers``: Defines the device server instances to deploy and the Tango devices hosted by each instance. Keep the default configuration given in the values file:


.. code-block:: shell

  deviceServers:
    DLMMetrics: # References the device server type defined under deviceServerTypes.DLMMetrics.
      metrics-device: # Name of the device server instance.
        expose: true # Expose the device server through a Kubernetes Service.
        devices: # Specifies the Tango devices hosted by this device server, grouped by Tango device class.
          DLMMetrics: # Tango device class, containing a list of device names to instantiate for this class.
            - dlm/metrics/0 # Tango device name. This must match the device name configured under ``devices.DLMMetrics``.


If ``global.operator`` is ``true``, the subchart generates a ``DeviceServer`` custom resource for the Tango Operator to manage.
Otherwise, the subchart generates the Kubernetes deployment resources directly.


API Gateway
----------------

To install the OAuth API gateway:

  * Set ``gateway.enabled`` : ``true``
  * Set ``gateway.image`` to the registry path of the container image.
  * Set ``gateway.version`` to the container image version.
  * Set ``gateway.secret.name`` to the name of the k8 secret (see below).

Create a k8 secret with the following Entra configuration items obtained by SKAO IT:

  * ``PROVIDER`` : ``ENTRA``
  * ``TENANT_ID`` : ``<Tenant ID>``
  * ``CLIENT_ID`` : ``<Client ID>``
  * ``CLIENT_CRED`` : ``<Client credential>``

Both ``gateway.enabled`` must be set ``true`` and ``gateway.secret.name`` has to be supplied for the gateway pod to be deployed.

Benchmark
-----------

To run the benchmarking pod:

  * Set ``benchmark.enabled`` : ``true``
  * Set ``benchmark.name`` : ``register`` or ``migrate``
  * Set ``benchmark.config.host`` : hostname of the DLM gateway
  * Set ``benchmark.config.token`` : auth token
  * If ``benchmark.name`` : ``migrate``:

    * ``benchmark.config.sourceFile`` : name of the migration yaml config file (must be created in the directory ``charts/ska-dlm/benchmark``)
    * ``benchmark.config.mountPath`` : location in the pod the migration yaml config file will be copied

1) Setup port forwarding on the benchmark pod to port: ``8089``
2) In a browser, navigate to ``http://localhost:8089``.  Now you should see a Locust GUI.
3) Click START

For details on the benchmark configuration, see `benchmark utilities <https://gitlab.com/ska-telescope/ska-data-lifecycle/-/tree/main/scripts#benchmark-utilities>`_ in the scripts readme.


Deploy DLM server
------------------

Finally, install the chart:

.. code-block:: bash

    helm upgrade --install ska-dlm [-n <namespace>] charts/ska-dlm

To uninstall the chart:

.. code-block:: bash

    helm uninstall [-n <namespace>] ska-dlm


