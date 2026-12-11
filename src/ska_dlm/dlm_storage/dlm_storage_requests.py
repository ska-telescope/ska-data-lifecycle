"""DLM Storage API module."""

import json
import logging
import os
from _thread import LockType
from contextlib import asynccontextmanager
from threading import Lock

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

import ska_dlm
from ska_dlm.common_types import (
    ConfigType,
    ItemState,
    LocationCountry,
    LocationType,
    PhaseType,
    StorageInterface,
    StorageType,
)
from ska_dlm.dlm_db.db_access import DB
from ska_dlm.dlm_request.dlm_request_requests import query_exists
from ska_dlm.embedded_rclone import Rclone, RcloneException, rclone_config_for_process
from ska_dlm.exception_handling_typer import ExceptionHandlingTyper
from ska_dlm.fastapi_utils import fastapi_auto_annotate
from ska_dlm.typer_types import JsonObjectArg, JsonObjectOption

from .. import CONFIG
from ..data_item import set_state
from ..dlm_request import query_expired, query_item_storage
from ..exceptions import (
    DatabaseOperationError,
    InvalidQueryParameters,
    UnmetPreconditionForOperation,
    ValueAlreadyInDB,
)

logger = logging.getLogger(__name__)
_rclone_lock = Lock()
_rclone_config_lock = Lock()
_rclone_backend_locks_guard = Lock()
_rclone_backend_locks: dict[str, LockType] = {}
_rclone: Rclone | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Startup function."""
    location_config_path = os.getenv("LOCATION_CONFIG", None)
    logger.info("Location config path: %s", location_config_path)
    if location_config_path:
        with open(location_config_path, "r", encoding="utf-8") as json_file:
            location_json_config = json.loads(json_file.read())

        logger.info("Setting up location from config: %s", location_json_config)

        for location in location_json_config:
            _setup_location(location)

    storage_config_path = os.getenv("STORAGE_CONFIG", None)
    logger.info("Storage config path: %s", storage_config_path)
    if storage_config_path:
        with open(storage_config_path, "r", encoding="utf-8") as json_file:
            storage_json_config = json.loads(json_file.read())

        logger.info("Setting up storage from config: %s", storage_json_config)

        for storage in storage_json_config:
            _setup_storage(storage)

    yield  # Application runs here


cli = ExceptionHandlingTyper()
rest = fastapi_auto_annotate(
    FastAPI(
        title="SKA-DLM: Storage Manager REST API",
        description="REST interface of the SKA-DLM Storage Manager",
        version=ska_dlm.__version__,
        license_info={"name": "BSD-3-Clause", "identifier": "BSD-3-Clause"},
        lifespan=lifespan,
    )
)


class StorageEndpoint(BaseModel):
    """Storage endpoint fields exposed by the storage API."""

    storage_id: str
    storage_name: str


# pylint: disable=unused-argument
@rest.exception_handler(ValueAlreadyInDB)
def valuealreadyindb_exception_handler(request: Request, exc: ValueAlreadyInDB):
    """Catch ValueAlreadyInDB and send a JSONResponse."""
    return JSONResponse(
        status_code=422,
        content={"exec": "ValueAlreadyInDB", "message": f"{str(exc)}"},
    )


# pylint: disable=unused-argument
@rest.exception_handler(UnmetPreconditionForOperation)
def unmetprecondition_exception_handler(request: Request, exc: UnmetPreconditionForOperation):
    """Catch UnmetPreconditionForOperation and send a JSONResponse."""
    return JSONResponse(
        status_code=422,
        content={"exec": "UnmetPreconditionForOperation", "message": f"{str(exc)}"},
    )


# pylint: disable=unused-argument
@rest.exception_handler(InvalidQueryParameters)
def invalidquery_exception_handler(request: Request, exc: InvalidQueryParameters):
    """Catch InvalidQueryParameters and send a JSONResponse."""
    return JSONResponse(
        status_code=422,
        content={"exec": "InvalidQueryParameters", "message": f"{str(exc)}"},
    )


# pylint: disable=unused-argument
@rest.exception_handler(DatabaseOperationError)
def database_error_handler(request: Request, exc: DatabaseOperationError):
    """Catch DatabaseOperationError and send a JSONResponse."""
    return JSONResponse(
        status_code=409,  # status code for DB constraint violations
        content={"exec": "DatabaseOperationError", "message": str(exc)},
    )


@rest.get("/storage/query_location_facility", response_model=list[str])
def query_location_facility() -> list[str]:
    """Query the location_facility table for valid facilities."""
    params = {"select": "id"}
    rows = DB.select("location_facility", params=params)
    return [row["id"] for row in rows]


@cli.command()
@rest.get("/storage/get_storage_endpoints", response_model=list[StorageEndpoint])
def get_storage_endpoints() -> list[StorageEndpoint]:
    """Return all storage entries as typed endpoint models."""
    rows = DB.select(CONFIG.DLM.storage_table, params={"select": "storage_id,storage_name"})
    return [
        StorageEndpoint(storage_id=row["storage_id"], storage_name=row["storage_name"])
        for row in rows
    ]


def _setup_location(location: dict):
    """# noqa
    Setup a location.

    Parameters
    ----------
    location:
        json object containing location configuration.
            Example:
                [{
                    "name": "test_location",
                    "type": "low-integration",
                    "country": "AU",
                    "city": "Perth",
                    "facility": "local"
                },{
                    "name": "test_location2",
                    "type": "local-dev",
                    "country": "UK",
                    "city": "Manchester",
                    "facility": "local"
                }]
    """
    location_query = query_location(location_name=location["name"])
    if not location_query:
        init_location(
            location_name=location["name"],
            location_type=location["type"],
            location_country=location["country"],
            location_city=location["city"],
            location_facility=location["facility"],
        )

        logging.info("Location %s created.", {location["name"]})


def _setup_storage(storage: dict):
    """# noqa
    Setup a storage endpoint.

    Parameters
    ----------
    storage:
        json object containing storage configuration.
            Example:
                [{
                    "name": "test_source",
                    "location": "test_location",
                    "storage_type": "filesystem",
                    "interface": "posix",
                    "root_directory": "/",
                    "storage_phase": "GAS",
                    "config": {
                        "name": "test_source",
                        "type": "alias",
                        "parameters":{"remote":"/"}
                    }
                },{
                    "name": "s3_destination",
                    "location": "test_location",
                    "storage_type": "objectstore",
                    "interface": "s3",
                    "storage_phase": "SOLID",
                    "root_directory": "/",
                        "config": {
                        "name": "s3",
                        "type": "s3",
                        "parameters":{"access_key_id": "",
                                      "provider": "Ceph",
                                      "secret_access_key": "",
                                      "endpoint": ""}
                    }
                }]

    Raises:
        ValueError: If the storage location is not defined.
    """
    store = query_storage(storage["name"])
    if not store:
        location_query = query_location(location_name=storage["location"])
        if not location_query:
            raise ValueError(f"Location {storage['location']} not defined")

        store = init_storage(
            storage_name=storage["name"],
            location_id=location_query[0]["location_id"],
            storage_interface=storage["interface"],
            root_directory=storage["root_directory"],
            storage_type=storage["storage_type"],
            storage_phase=PhaseType(storage.get("storage_phase", PhaseType.SOLID).upper()),
        )
        logging.info("Storage %s created.", {storage["name"]})
    else:
        store = store[0]["storage_id"]

    store_config = get_storage_config(storage_id=store)
    if not store_config:
        create_storage_config(storage_id=store, config=storage["config"])
        logging.info("Storage configuration for %s created.", {storage["name"]})


# @cli.command() TODO: This CLI call only works on the storage container.
@rest.get("/storage/get_ssh_public_key", response_model=str)
def get_ssh_public_key() -> str:
    """
    Get the sftp ssh public key.

    Returns
    -------
    str
    """
    ssh_key_path = os.getenv("SSH_PUBLIC_KEY_PATH", None)
    if ssh_key_path is None:
        logging.warning("SSH_PUBLIC_KEY_PATH is not set")
        raise ValueError("SSH key not defined")

    try:
        with open(ssh_key_path, "r", encoding="utf-8") as f:
            return PlainTextResponse(f.read().strip())
    except Exception as e:
        logging.exception(e)
        # pylint: disable=raise-missing-from
        raise UnmetPreconditionForOperation("Unable to open SSH key")


@cli.command()
@rest.get("/storage/query_location", response_model=list[dict])
def query_location(location_name: str = "", location_id: str = "") -> list[dict]:
    """
    Query a location.

    Parameters
    ----------
    location_name
        could be empty, in which case the first 1000 items are returned
    location_id
        Return locations referred to by the location_id provided.

    Returns
    -------
    list[dict]
    """
    params = {"limit": 1000}
    if location_name or location_id:
        if location_name:
            params["location_name"] = f"eq.{location_name}"
        elif location_id:
            params["location_id"] = f"eq.{location_id}"
    return DB.select(CONFIG.DLM.location_table, params=params)


@cli.command()
@rest.post("/storage/init_storage", response_model=str)
# pylint: disable=too-many-arguments,too-many-positional-arguments
def init_storage(
    storage_name: str,
    storage_type: StorageType,
    root_directory: str,
    storage_interface: StorageInterface,
    location_id: str | None = None,
    location_name: str | None = None,
    storage_capacity: int = -1,
    storage_phase: PhaseType = PhaseType.GAS,
    storage_config: JsonObjectOption = None,
) -> str:
    """
    Initialise a new storage. Either location_id or location_name is required.

    Parameters
    ----------
    storage_name
        An organisation or owner name for the storage.
    storage_type
        High level type of the storage, from enum StorageType
    storage_interface
        Storage interface for rclone access, from enum StorageInterface
    root_directory
        Data directory as an absolute path on the remote storage endpoint
    location_id
        A dlm registered location id
    location_name
        A dlm registered location name
    storage_capacity
        Reserved storage capacity in bytes
    storage_phase
        From the enum PhaseType. One of "GAS", "LIQUID", "SOLID"
    storage_config
        Alternative way to initialize a storage volume by providing JSON

    Returns
    -------
    str
        Either a storage_id or an empty string

    Raises
    ------
    InvalidQueryParameters
        if a mandatory argument is missing
    ValueError
        if storage_type is not a valid enum value from StorageType
        if storage_interface is not a valid enum value from StorageInterface
        if storage_phase is not a valid enum value from PhaseType
    """
    provided_args = dict(locals())
    mandatory_keys = [
        "storage_name",
        "storage_type",
        "storage_interface",
        "location_id",
        "storage_capacity",
        "storage_phase",
        "root_directory",
    ]
    # TODO remove keys none values

    if storage_config:
        for k in mandatory_keys:
            if k not in storage_config:
                logger.error("Parameter %s is required in json_data!", k)
                return ""
        post_data = storage_config
    else:
        post_data = {}
        if location_name and not location_id:
            result = query_location(location_name)
            if result:
                provided_args["location_id"] = result[0]["location_id"]
        for k in mandatory_keys:
            if k in provided_args:
                post_data.update({k: provided_args[k]})
            else:
                raise InvalidQueryParameters(f"Argument {k} is mandatory!")

    try:
        StorageType(storage_type)  # Check that the input is a valid enum
    except ValueError as exc:
        raise ValueError(
            f"Invalid storage type {storage_type}. Must be one of {[e.value for e in StorageType]}"
        ) from exc

    try:
        StorageInterface(storage_interface)  # Check that the input is a valid enum
    except ValueError as exc:
        raise ValueError(
            f"Invalid storage interface {storage_interface}. "
            f"Must be one of {[e.value for e in StorageInterface]}"
        ) from exc

    try:
        PhaseType(storage_phase)  # Check that the input is a valid enum
    except ValueError as exc:
        raise ValueError(
            f"Invalid storage phase {storage_phase}. Must be one of {[e.value for e in PhaseType]}"
        ) from exc

    return DB.insert(CONFIG.DLM.storage_table, json=post_data)[0]["storage_id"]


def set_storage_availability(storage_name: str, available: bool):
    """
    Set if storage is available.

    Parameters
    ----------
    storage_name
        name of the storage.
    available
        set storage availability.

    Returns
    -------
    dict
        the updated data item entry
    """
    params = {"storage_name": f"eq.{storage_name}"}
    json_data = {"storage_available": available}
    return DB.update(CONFIG.DLM.storage_table, params=params, json=json_data)[0]


@cli.command()
@rest.post("/storage/create_storage_config", response_model=str)
def create_storage_config(
    config: JsonObjectArg,
    storage_id: str = "",
    storage_name: str = "",
    config_type: ConfigType = ConfigType.RCLONE,
) -> str:
    """Create a new record in the storage_config table for a given storage_id.

    Parameters
    ----------
    config
        the configuration entry. For rclone this is a JSON formatted string
    storage_id
        the storage_id for which to create the entry.
    storage_name
        the name of the storage for which the config is provided.
    config_type
        default is 'rclone'. Alternative enums from ConfigType.

    Returns
    -------
    str
        the ID of the configuration entry.

    Raises
    ------
    UnmetPreconditionForOperation
        Neither storage_id nor storage_name is specified.
    ValueError
        if config_type is not a valid enum value from ConfigType
    """
    if not storage_name and not storage_id:
        raise UnmetPreconditionForOperation("Neither storage_id nor storage_name is specified.")
    if storage_name:
        storage_id = query_storage(storage_name=storage_name)[0]["storage_id"]
    try:
        ConfigType(config_type)  # Check that the input is a valid enum
    except ValueError as exc:
        raise ValueError(
            f"Invalid config type {config_type}. Must be one of {[e.value for e in ConfigType]}"
        ) from exc

    post_data = {
        "storage_id": storage_id,
        "config": config,
        "config_type": config_type,
    }
    return DB.insert(CONFIG.DLM.storage_config_table, json=post_data)[0]["config_id"]


@cli.command()
@rest.get("/storage/get_storage_config", response_model=list[dict])
def get_storage_config(
    storage_id: str = "", storage_name: str = "", config_type: ConfigType = ConfigType.RCLONE
) -> list[dict]:
    """Get the storage configuration entry for a particular storage backend.

    Parameters
    ----------
    storage_id
        the storage id, by default ""
    storage_name
        the name of the storage volume, by default ""
    config_type
        query only the specified config_type, by default "rclone"

    Returns
    -------
    list[dict]
        list of configs as json

    Raises
    ------
    UnmetPreconditionForOperation
        storage_name does not exist in database
    ValueError
        if config_type is not a valid enum value from ConfigType
    """
    try:
        config_type = ConfigType(config_type)
    except ValueError as exc:
        raise ValueError(
            f"Invalid config type {config_type}. Must be one of {[e.value for e in ConfigType]}"
        ) from exc

    params = {}
    if not storage_name and not storage_id:
        params = {"limit": 1000, "config_type": f"eq.{config_type.value}"}
    elif storage_name:
        storage = query_storage(storage_name=storage_name)
        if storage:
            storage_id = storage[0]["storage_id"]
        else:
            raise UnmetPreconditionForOperation(f"Can't get storage_id for {storage_name}")

    if not params:
        params = {
            "limit": 1000,
            "storage_id": f"eq.{storage_id}",
            "config_type": f"eq.{config_type.value}",
        }
    result = DB.select(CONFIG.DLM.storage_config_table, params=params)
    return [entry["config"] for entry in result] if result else []


@cli.command()
@rest.get("/storage/check_storage_access", response_model=bool)
def check_storage_access(
    storage_name: str = "", storage_id: str = "", remote_file_path: str = ""
) -> bool:
    """Check whether storage is accessible.

    Parameters
    ----------
    storage_name
        The name of the storage volume (either name or ID are required)
    storage_id
        The ID of the storage volume.
    remote_file_path
        Remote file.

    Returns
    -------
    bool
        True is accessible
    """
    storages = query_storage(storage_name=storage_name, storage_id=storage_id)
    if not storages:
        logger.error("The requested storage is unknown: %s [%s]", storage_name, storage_id)
        return False
    storage_id = storages[0]["storage_id"]
    storage_name = storages[0]["storage_name"]
    config = get_storage_config(storage_id=storage_id)
    if not config:
        raise UnmetPreconditionForOperation(
            "No valid configuration for storage found!", storage_name
        )
    volume_name = f"{config[0]['name']}:{config[0].get('root_path', '/')}"
    has_access, _ = _rclone_access(volume_name, remote_file_path, backend_config=config[0])
    return has_access


def _rclone_config_for_volume(volume: str) -> dict:
    """Load the backend configuration matching a Rclone volume from the database."""
    backend_name = volume.partition(":")[0]
    rows = DB.select(
        CONFIG.DLM.storage_config_table,
        params={
            "limit": 2,
            "config_type": f"eq.{ConfigType.RCLONE.value}",
            "config->>name": f"eq.{backend_name}",
        },
    )
    matches = [row["config"] for row in rows]
    if len(matches) != 1:
        raise UnmetPreconditionForOperation(
            f"Expected one Rclone configuration for backend {backend_name!r}, found {len(matches)}"
        )
    return rclone_config_for_process(matches[0])


def _rclone_rpc(
    volume: str, method: str, *, backend_config: dict | None = None, **parameters
) -> dict:
    """Load the backend from the database and invoke one embedded Rclone operation."""
    global _rclone  # pylint: disable=global-statement
    config = (
        rclone_config_for_process(backend_config)
        if backend_config is not None
        else _rclone_config_for_volume(volume)
    )
    with _rclone_lock:
        if _rclone is None:
            _rclone = Rclone()
        rclone = _rclone

    backend_name = config.get("name") or volume.partition(":")[0]
    with _rclone_backend_locks_guard:
        backend_lock = _rclone_backend_locks.setdefault(backend_name, Lock())
    with backend_lock:
        with _rclone_config_lock:
            rclone.rpc("config/create", **config)
        return rclone.rpc(method, **parameters)


@rest.get("/storage/rclone_access", response_model=tuple[bool, dict | None])
def rclone_access(
    volume: str, remote_file_path: str = "", timeout=1  # pylint: disable=unused-argument
) -> tuple[bool, dict | None]:
    """Check configured backend or explicit filepath is accessible and return its file stats.

    Parameters
    ----------
    volume
        Volume name
    remote_file_path
        Remote file path, by default ""
    timeout
        Retained for API compatibility; embedded calls use backend-configured timeouts.

    Returns
    -------
    tuple[bool, dict | None]
        True if accessable, and the rclone file stats as json.
    """
    return _rclone_access(volume, remote_file_path)


def _rclone_access(
    volume: str, remote_file_path: str = "", *, backend_config: dict | None = None
) -> tuple[bool, dict | None]:
    """Check access using an optional previously selected backend config."""
    try:
        response = _rclone_rpc(
            volume,
            "operations/stat",
            backend_config=backend_config,
            fs=volume,
            remote=remote_file_path,
            **{"s3-no-check-bucket": True},
        )
    except (RcloneException, UnmetPreconditionForOperation):
        logger.warning("Rclone cannot access %s:%s", volume, remote_file_path, exc_info=True)
        return False, None

    item = response.get("item")
    if not item:
        logger.warning("Rclone cannot access %s:%s: %s", volume, remote_file_path, response)
        return False, None
    return True, item


@rest.get("/storage/rclone_about", response_model=dict)
def rclone_about(volume: str) -> dict:
    """
    Return usage and capacity information for an rclone backend.

    Parameters
    ----------
    volume
        The configured rclone volume to query.

    Returns
    -------
    dict
        The Rclone usage and capacity response, or ``{"total": -1}`` when Rclone reports an
        error or the backend configuration cannot be resolved.
    """
    return _rclone_about(volume)


def _rclone_about(volume: str, *, backend_config: dict | None = None) -> dict:
    """Retrieve usage using an optional previously selected backend config."""
    try:
        return _rclone_rpc(volume, "operations/about", backend_config=backend_config, fs=volume)
    except (RcloneException, UnmetPreconditionForOperation):
        logger.warning("Rclone about request failed for %s", volume, exc_info=True)
        return {"total": -1}


def rclone_delete(volume: str, fpath: str, item_type: str = "file") -> bool:
    """Delete a file or whole directory tree, referred to by fpath from a volume using rclone.

    Parameters
    ----------
    volume
        the configured volume name hosting <fpath>.
    fpath
        the file path.
    item_type
        the type of the data_item [file|container]

    Returns
    -------
    bool
        True if successful
    """
    return _rclone_delete(volume, fpath, item_type)


def _rclone_delete(
    volume: str, fpath: str, item_type: str, *, backend_config: dict | None = None
) -> bool:
    """Delete a payload using an optional previously selected backend config."""
    has_access, _ = _rclone_access(volume, fpath, backend_config=backend_config)
    if not has_access:
        logger.error("Can't access %s on %s!", fpath, volume)
        return False
    method = "operations/purge" if item_type.lower() == "container" else "operations/deletefile"
    try:
        _rclone_rpc(volume, method, backend_config=backend_config, fs=volume, remote=fpath)
    except (RcloneException, UnmetPreconditionForOperation):
        logger.warning("Rclone failed to delete %s from %s", fpath, volume, exc_info=True)
        return False
    return True


@cli.command()
@rest.post("/storage/init_location", response_model=str)
def init_location(
    location_name: str,
    location_type: LocationType,
    location_country: LocationCountry | None = None,
    location_city: str = "",
    location_facility: str = "",
) -> str:
    """Initialise a new location for a storage by specifying the location_name and location_type.

    Parameters
    ----------
    location_name
        the orgization or owner's name managing the storage location.
    location_type
        the location type, from the enum LocationType
    location_country
        the location country, from the enum LocationCountry
    location_city
        the location city name
    location_facility
        the location facility name, from table location_facility

    Returns
    -------
    str
        created location_id

    Raises
    ------
    InvalidQueryParameters
        either location_name or location_type is empty
    ValueAlreadyInDB
        location_name aleady exists in database
    ValueError
        if location_country is not a valid enum value from LocationCountry
    """
    if not (location_name and location_type):
        raise InvalidQueryParameters("location_name and location_type cannot be empty")
    if query_location(location_name):
        raise ValueAlreadyInDB(f"A location with this name exists already: {location_name}")
    post_data = {"location_name": location_name, "location_type": location_type}

    if location_country:
        try:
            LocationCountry(location_country)  # Check that the input is a valid enum
        except ValueError as exc:
            raise ValueError(
                f"Invalid location country {location_country}. "
                f"Must be one of {[e.value for e in LocationCountry]}"
            ) from exc
        post_data["location_country"] = location_country
    if location_city:
        post_data["location_city"] = location_city
    if location_facility:
        post_data["location_facility"] = location_facility

    return DB.insert(CONFIG.DLM.location_table, json=post_data)[0]["location_id"]


@cli.command()
@rest.get("/storage/query_storage", response_model=list[dict])
def query_storage(storage_name: str = "", storage_id: str = "") -> list[dict]:
    """
    Query storage locations.

    Parameters
    ----------
    storage_name
        Name of the storage to query. If not provided, the first 1000 locations are returned.
    storage_id
        ID of the storage to query. Ignored if storage_name is provided.

    Returns
    -------
    list[dict]
        A list of storage locations matching the query criteria.
    """
    params = {"limit": 1000, "select": "*,storage_config(config)"}
    if storage_name:
        params["storage_name"] = f"eq.{storage_name}"
    elif storage_id:
        params["storage_id"] = f"eq.{storage_id}"
    result = DB.select(CONFIG.DLM.storage_table, params=params)
    return result


def check_item_on_storage(
    item_name: str = "",
    oid: str = "",
    uid: str = "",
    storage_name: str = "",
    storage_id: str = "",
) -> list:
    """Check whether item is on storage.

    Parameters
    ----------
    item_name
        could be empty, in which case the first 1000 items are returned
    oid
        Return data_items referred to by the OID provided.
    uid
        Return data_item referred to by the UID provided.
    storage_name
        the name of the storage device
    storage_id
        the storage_id of a destination storage

    Returns
    -------
    list
    """
    storages = query_item_storage(item_name, oid, uid)
    if not storages:
        if not uid:
            logger.error("Unable to identify a storage volume holding this data_item!")
        else:
            if not query_exists(uid=uid, ready=False):
                logger.error("UID does not seem to exist anywhere: %s", uid)
        return []
    # additional check if a storage_name or id is provided
    if storage_name or storage_id:
        for storage in storages:
            if (storage_name and storage["storage_name"] == storage_name) or (
                storage_id and storage["storage_id"] == storage_id
            ):
                logger.debug(
                    "data_item '%s' '%s' exists on destination storage: %s",
                    storage["item_name"],
                    storage["uid"],
                    storage_id,
                )
                return [storage]
    return storages


def delete_data_item_payload(uid: str, item_type: str = "file", item_name: str = "") -> bool:
    """Delete the payload of a data_item referred to by the provided UID.

    Parameters
    ----------
    uid
        The UID of the data_item whose payload should be deleted.
    item_type
        The type of the item [file/container]
    item_name
        The name of the data_item (optional, only used for logging)

    Returns
    -------
    bool
        True if successful
    """
    storages = query_item_storage(uid=uid)
    logger.info("Storage for this uid: %s", storages)
    if not storages:
        logger.error(
            "No storage found keeping a READY version of UID: %s, %s. Marking as deleted!",
            uid,
            item_name,
        )
        set_state(uid, ItemState.DELETED)
        return False
    if len(storages) > 1:
        # This is a really bad place to be in!
        logger.error("More than one storage volume keeping UID: %s, %s", uid, item_name)
    storage = storages[0]
    config = get_storage_config(storage["storage_id"])[0]
    volume_name = f"{config['name']}:{config.get('root_path', '/')}"

    has_access, _ = _rclone_access(volume_name, backend_config=config)
    if not has_access:
        return False
    source_storage = query_storage(storage_id=storage["storage_id"])
    if not source_storage:
        raise UnmetPreconditionForOperation(
            f"Unable to get source storage: {storage['storage_id']}."
        )
    delete_path = f"{source_storage[0]['root_directory']}/{storage['uri']}".replace("//", "/")
    if not _rclone_delete(volume_name, delete_path, item_type, backend_config=config):
        logger.warning(
            "rclone unable to delete data item payload: %s %s of type %s",
            item_name,
            uid,
            item_type,
        )
        return False
    set_state(uid, ItemState.DELETED)
    logger.info("Deleted %s %s from %s", item_name, uid, volume_name)
    return True


def delete_uids():
    """Check for expired data items and trigger deletion."""
    expired_data_items = query_expired()

    if len(expired_data_items) > 0:
        logger.info("Found %s expired data items", len(expired_data_items))

    for data_item in expired_data_items:
        uid = data_item["uid"]
        item_type = data_item.get("item_type", "file")

        success = delete_data_item_payload(uid, item_type)

        if not success:
            logger.warning("Unable to delete data item payload: %s", uid)


def check_storage_capacity():
    """Check remaining capacity of all storage items."""
    storage_items = query_storage()

    for storage_item in storage_items:
        if (
            storage_item["storage_use_pct"]
            >= CONFIG.DLM.storage_manager.storage_warning_percentage
        ):
            logger.warning(
                "storage_item %s nearing full capacity (%s)",
                storage_item["storage_name"],
                storage_item["storage_use_pct"],
            )


def perform_phase_transitions():
    """Check for OIDs with insufficient phase, and trigger a phase transition."""
    required_phase_transitions = []  # dlm_storage.query_phase_transitions()

    for oid in required_phase_transitions:
        logger.warning("Incomplete implementation: phase transition required for oid: %s", oid)
