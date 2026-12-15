Tango Monitoring
================

DLM provides a Tango device (``DLMMetrics``) for monitoring the health and operational status of the DLM subsystem.

The device exposes the following attributes:

* ``version``: DLM software version.
* ``image``: DLM container image.

* Individual service health states:

  - ``postgresHealthState``
  - ``postgrestHealthState``
  - ``rcloneHealthState``
  - ``heuristicsHealthState`` (TODO)
  - ``storageHealthState``
  - ``migrationHealthState``
  - ``ingestHealthState``
  - ``requestHealthState``
  - ``rabbitmqHealthState``

* ``healthState``: Overall health state of the DLM subsystem.
* ``healthInfo``: Information about the health of DLM services.

* ``storageEndPoints``: List of registered storage endpoints.
* ``migrationsInProgress``: Number of migrations currently in progress.

For deployment and configuration instructions, see
:ref:`tango-helm-configuration`.

.. note::

   As of DLM version 2.5.1, the Tango device is available for deployment
   but is not yet deployed in any production environment.

