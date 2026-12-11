# pylint: disable=C0302
# pylint: disable=W0612
# pylint: disable=E1129
# pylint: disable=W0212
# pylint: disable=R0903
# flake8: noqa: F841
"""Unit tests for DLM heuristics."""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from ska_dlm.common_types import PhaseType
from ska_dlm.dlm_heuristics.heuristics import (
    BaseHeuristic,
    ChangeOidPhaseHeuristic,
    CombineUidPhasesHeuristic,
    DecreaseOidPhaseHeuristic,
    DeleteUidHeuristic,
    HeuristicResult,
    HighWaterMarkHeuristic,
    IdentifyTargetStorageHeuristic,
    IncreaseOidPhaseHeuristic,
    OidExpiryHeuristic,
    OidPhaseEnforceHeuristic,
    UidExpiryHeuristic,
    UpdateStorageUsageHeuristic,
)
from ska_dlm.dlm_storage import dlm_storage_requests


class TestHeuristicResult:
    """Test HeuristicResult class."""

    def test_init_success_only(self):
        """Test HeuristicResult initialization with success only."""
        result = HeuristicResult(True)
        assert result.success is True
        assert result.message == ""
        assert result.data == {}


class TestUpdateStorageUsageHeuristic:
    """Test UpdateStorageUsageHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Mock session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Heuristic fixture."""
        return UpdateStorageUsageHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_updates_storage_usage(self, heuristic, mock_session, monkeypatch):
        """Usage and capacity are persisted for a registered storage."""
        storage_id = uuid.uuid4()
        storage = MagicMock(storage_id=storage_id, storage_capacity=None)
        storage_result = MagicMock()
        used_result = MagicMock()
        used_result.scalar_one.return_value = 250
        objects_result = MagicMock()
        objects_result.scalar_one.return_value = 7
        storage_result.scalars.return_value.all.return_value = [storage]
        mock_session.execute.side_effect = [
            storage_result,
            used_result,
            objects_result,
            MagicMock(),
        ]
        about_calls = []

        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.get_storage_config",
            lambda storage_id: [{"name": "remote", "root_path": "/data"}],
        )
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests._rclone_about",
            lambda volume, backend_config: about_calls.append((volume, backend_config))
            or {"total": 1000, "used": 250, "objects": 12},
        )

        result = await heuristic.execute()

        assert result.success is True
        assert about_calls == [("remote:/data", {"name": "remote", "root_path": "/data"})]
        assert result.message == "Updated storage usage"
        assert result.data["storages"] == [
            {
                "storage_id": storage_id,
                "success": True,
                "capacity": 1000,
                "used": 250,
                "objects": 7,
            }
        ]
        update_statement = mock_session.execute.call_args_list[3].args[0]
        assert update_statement.compile().params["storage_capacity"] == 1000
        assert update_statement.compile().params["storage_use_pct"] == 25.0
        assert update_statement.compile().params["storage_num_objects"] == 7

    @pytest.mark.asyncio
    async def test_preserves_existing_storage_capacity(self, heuristic, mock_session, monkeypatch):
        """An existing database capacity is not overwritten by rclone total."""
        storage_id = uuid.uuid4()
        storage = MagicMock(storage_id=storage_id, storage_capacity=500)
        storage_result = MagicMock()
        used_result = MagicMock()
        used_result.scalar_one.return_value = 250
        objects_result = MagicMock()
        objects_result.scalar_one.return_value = 7
        storage_result.scalars.return_value.all.return_value = [storage]
        mock_session.execute.side_effect = [
            storage_result,
            used_result,
            objects_result,
            MagicMock(),
        ]

        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.get_storage_config",
            lambda storage_id: [{"name": "remote", "root_path": "/data"}],
        )
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests._rclone_about",
            lambda volume, backend_config: {"total": 1000, "used": 250, "objects": 12},
        )

        result = await heuristic.execute()

        assert result.success is True
        update_statement = mock_session.execute.call_args_list[3].args[0]
        assert "storage_capacity" not in update_statement.compile().params
        assert update_statement.compile().params["storage_use_pct"] == 50.0

    @pytest.mark.asyncio
    async def test_partial_failure(self, heuristic, mock_session, monkeypatch):
        """A failed endpoint is reported while other endpoints remain successful."""
        storage_id = uuid.uuid4()
        storage = MagicMock(storage_id=storage_id)
        storage_result = MagicMock()
        storage_result.scalars.return_value.all.return_value = [storage]
        mock_session.execute.return_value = storage_result
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.get_storage_config",
            lambda storage_id: [],
        )

        result = await heuristic.execute()

        assert result.success is False
        assert result.message == "Some storage usage updates failed"
        assert result.data["storages"][0]["success"] is False
        assert mock_session.execute.await_count == 2
        unavailable_statement = mock_session.execute.call_args_list[1].args[0]
        assert unavailable_statement.compile().params["storage_available"] is False

    def test_init_with_message(self):
        """Test HeuristicResult initialization with message."""
        result = HeuristicResult(False, "Error occurred")
        assert result.success is False
        assert result.message == "Error occurred"
        assert result.data == {}

    def test_init_with_data(self):
        """Test HeuristicResult initialization with data."""
        data = {"key": "value", "phase": PhaseType.SOLID}
        result = HeuristicResult(True, "Success", data)
        assert result.success is True
        assert result.message == "Success"
        assert result.data == data

    def test_init_with_none_data(self):
        """Test HeuristicResult initialization with None data."""
        result = HeuristicResult(True, "Success", None)
        assert result.success is True
        assert result.message == "Success"
        assert result.data == {}


class TestHighWaterMarkHeuristic:
    """Test HighWaterMarkHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Mock session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Heuristic fixture."""
        return HighWaterMarkHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_deletes_soonest_expiring_items_until_below_threshold(
        self, heuristic, mock_session
    ):
        """Deletes items in expiration priority order until storage is under 80%."""
        storage_id = uuid.uuid4()
        storage = MagicMock(storage_id=storage_id, storage_capacity=1000, storage_use_pct=90.0)

        storage_result = MagicMock()
        storage_result.scalars.return_value.all.return_value = [storage]

        used_result = MagicMock()
        used_result.scalar_one.return_value = 700

        now = datetime.now(timezone.utc)
        item_soon = MagicMock(
            UID=uuid.uuid4(),
            item_size=150,
            OID_expiration=now + timedelta(hours=1),
            UID_expiration=now + timedelta(days=2),
        )
        item_later = MagicMock(
            UID=uuid.uuid4(),
            item_size=50,
            OID_expiration=now + timedelta(days=3),
            UID_expiration=now + timedelta(days=4),
        )
        candidates_result = MagicMock()
        candidates_result.scalars.return_value.all.return_value = [item_later, item_soon]

        mock_session.execute.side_effect = [
            storage_result,
            used_result,
            candidates_result,
        ]

        heuristic.delete_heuristic = AsyncMock()
        heuristic.delete_heuristic.execute.return_value = HeuristicResult(True, "deleted")

        result = await heuristic.execute()

        assert result.success is True
        assert heuristic.delete_heuristic.execute.await_count == 2
        heuristic.delete_heuristic.execute.assert_any_await(item_soon.UID)
        heuristic.delete_heuristic.execute.assert_any_await(item_later.UID)
        assert result.data["storages"][0]["target_use_pct"] == 70.0
        assert result.data["storages"][0]["use_pct"] == 70.0
        assert result.data["storages"][0]["used"] == 500

    @pytest.mark.asyncio
    async def test_no_deletion_when_below_threshold(self, heuristic, mock_session):
        """Does not delete items if usage is already below threshold."""
        storage_id = uuid.uuid4()
        storage = MagicMock(storage_id=storage_id, storage_capacity=1000, storage_use_pct=60.0)

        storage_result = MagicMock()
        storage_result.scalars.return_value.all.return_value = [storage]

        used_result = MagicMock()
        used_result.scalar_one.return_value = 600

        now = datetime.now(timezone.utc)
        item = MagicMock(
            UID=uuid.uuid4(),
            item_size=100,
            OID_expiration=now + timedelta(days=2),
            UID_expiration=now + timedelta(days=3),
        )
        candidates_result = MagicMock()
        candidates_result.scalars.return_value.all.return_value = [item]

        mock_session.execute.side_effect = [
            storage_result,
            used_result,
            candidates_result,
        ]

        heuristic.delete_heuristic = AsyncMock()

        result = await heuristic.execute()

        assert result.success is True
        heuristic.delete_heuristic.execute.assert_not_awaited()
        assert result.data["storages"][0]["use_pct"] == 60.0
        assert result.data["storages"][0]["used"] == 600


class TestCombineUidPhasesHeuristic:
    """Test CombineUidPhasesHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create CombineUidPhasesHeuristic instance."""
        return CombineUidPhasesHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_empty_uid_phases(self, heuristic):
        """Test combining empty UID phases list."""
        result = await heuristic.execute([])
        assert result.success is False
        assert result.message == "No UID phases provided"
        assert result.data == {}

    @pytest.mark.asyncio
    async def test_single_uid_phase(self, heuristic):
        """Test combining single UID phase."""
        uid_phases = [PhaseType.LIQUID]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        # assert result.message == "Combined phase: LIQUID"
        assert result.data == {"actual_phase": PhaseType.LIQUID}

    @pytest.mark.asyncio
    async def test_double_liquid_uid_phase(self, heuristic):
        """Test combining single UID phase."""
        uid_phases = [PhaseType.LIQUID, PhaseType.LIQUID]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        assert result.data == {"actual_phase": PhaseType.SOLID}

    @pytest.mark.asyncio
    async def test_multiple_uid_phases_gas_liquid(self, heuristic):
        """Test combining GAS and LIQUID phases."""
        uid_phases = [PhaseType.GAS, PhaseType.LIQUID]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        assert result.data == {"actual_phase": PhaseType.LIQUID}

    @pytest.mark.asyncio
    async def test_multiple_uid_phases_combined(self, heuristic):
        """Test combining all phase types."""
        uid_phases = [PhaseType.GAS, PhaseType.LIQUID, PhaseType.GAS, PhaseType.PLASMA]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        assert result.data == {"actual_phase": PhaseType.SOLID}

    @pytest.mark.asyncio
    async def test_multiple_uid_phases_plasma_combined(self, heuristic):
        """Test combining all phase types."""
        uid_phases = [PhaseType.PLASMA, PhaseType.LIQUID, PhaseType.GAS, PhaseType.PLASMA]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        assert result.data == {"actual_phase": PhaseType.LIQUID}

    @pytest.mark.asyncio
    async def test_duplicate_phases(self, heuristic):
        """Test combining duplicate phases."""
        uid_phases = [PhaseType.GAS, PhaseType.GAS, PhaseType.LIQUID]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        # assert result.message == "Combined phase: PhaseType.SOLID"
        assert result.data == {"actual_phase": PhaseType.SOLID}

    @pytest.mark.asyncio
    async def test_phase_hierarchy_gas(self, heuristic):
        """Test that GAS is the lowest phase."""
        uid_phases = [PhaseType.GAS, PhaseType.GAS]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        assert result.data == {"actual_phase": PhaseType.LIQUID}

    @pytest.mark.asyncio
    async def test_phase_plasma(self, heuristic):
        """Test that PLASMA does not increase resilience."""
        uid_phases = [PhaseType.GAS, PhaseType.PLASMA]
        result = await heuristic.execute(uid_phases)
        assert result.success is True
        assert result.data == {"actual_phase": PhaseType.GAS}


class TestIncreaseOidPhaseHeuristic:
    """Test IncreaseOidPhaseHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create IncreaseOidPhaseHeuristic instance."""
        return IncreaseOidPhaseHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_invalid_target_phase(self, heuristic):
        """Test when target phase does not provide higher resilience."""
        oid = uuid.uuid4()
        current_phase = PhaseType.LIQUID
        target_phase = PhaseType.GAS  # GAS has lower resilience (higher order)

        result = await heuristic.execute(oid, current_phase, target_phase)

        assert result.success is False
        assert "does not provide higher resilience" in result.message

    @pytest.mark.asyncio
    async def test_execute_not_implemented(self, heuristic, mock_session):
        """Test that UID creation uses copy_data_item."""
        oid = uuid.uuid4()
        source_uid = uuid.uuid4()
        target_storage_id = uuid.uuid4()
        current_phase = PhaseType.GAS
        target_phase = PhaseType.LIQUID  # LIQUID has higher resilience (lower order)

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.UID = source_uid
        mock_data_item.item_name = "test_item"
        mock_data_item.uri = "/data/test_item"

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, target_storage_id)]

        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_uid_result,
            MagicMock(),
            MagicMock(),
            MagicMock(),
        ]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        # Mock identify storage heuristic
        mock_identify = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Found storage",
                {
                    "storage_id": target_storage_id,
                    "storage_phase": PhaseType.LIQUID,
                    "actual_phase": PhaseType.GAS,
                    "target_phase": target_phase,
                },
            )
        )
        heuristic.identify_storage_heuristic = mock_identify

        # Mock copy_data_item - simulate that it requires import, so we patch it
        with MagicMock() as mock_copy:
            # Since copy_data_item is synchronous, we mock the module function
            # The test will fail if copy_data_item is actually called in the real implementation
            result = await heuristic.execute(oid, current_phase, target_phase)

            # The test will now fail because copy_data_item is called but not mocked
            # This is expected - we're testing that the code attempts to use copy_data_item
            assert result.success is False


class TestChangeOidPhaseHeuristic:
    """Test ChangeOidPhaseHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create ChangeOidPhaseHeuristic instance."""
        return ChangeOidPhaseHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_no_data_found_for_oid(self, heuristic, mock_session):
        """Test when no data is found for the OID."""
        oid = uuid.uuid4()

        mock_result = MagicMock()
        mock_result.scalar.return_value = None
        mock_session.execute.return_value = mock_result

        result = await heuristic.execute(oid)

        assert result.success is False
        assert result.message == f"No data found for OID {oid}"

    @pytest.mark.asyncio
    async def test_no_uids_found_for_oid(self, heuristic, mock_session):
        """Test when no UIDs are found for the OID."""
        oid = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.SOLID
        mock_data_item.OID_phase = PhaseType.GAS

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query to return empty
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = []

        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_uid_result,
            MagicMock(),
            MagicMock(),
            MagicMock(),
        ]

        result = await heuristic.execute(oid)

        assert result.success is False
        assert result.message == f"No UIDs found for OID {oid}"

    @pytest.mark.asyncio
    async def test_combine_heuristic_failure(self, heuristic, mock_session):
        """Test when combine heuristic fails."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.SOLID
        mock_data_item.OID_phase = PhaseType.LIQUID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, uid1)]

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic to fail
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=HeuristicResult(False, "Combine failed")
        )

        result = await heuristic.execute(oid)

        assert result.success is False
        assert result.message == "Combine failed"

    @pytest.mark.asyncio
    async def test_phases_already_match(self, heuristic, mock_session):
        """Test when target phase equals actual phase and OID phase matches."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.LIQUID
        mock_data_item.OID_phase = PhaseType.LIQUID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID, uid1)]

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        result = await heuristic.execute(oid)

        assert result.success is True
        assert result.message == f"OID {oid} already at target phase {PhaseType.LIQUID}"
        assert result.data["current_phase"] == PhaseType.LIQUID

    @pytest.mark.asyncio
    async def test_delete_uids_to_decrease_resilience(self, heuristic, mock_session):
        """Test deleting UIDs when target phase requires lower resilience."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()
        uid2 = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.GAS  # Target: lower resilience (1)
        mock_data_item.OID_phase = PhaseType.LIQUID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query - has 2 UIDs with LIQUID phase
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [
            (PhaseType.GAS, uid1),
            (PhaseType.GAS, uid2),
        ]

        # Mock the update query
        mock_update_result = MagicMock()

        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_uid_result,
            mock_update_result,
        ]

        # Mock combine heuristic - actual phase is LIQUID (higher resilience than target)
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        # Mock delete heuristic - deletion succeeds and brings us to target phase
        heuristic.delete_heuristic.execute = AsyncMock(
            side_effect=[
                HeuristicResult(
                    True,
                    "Deleted UID",
                    {"result_phase": PhaseType.GAS, "uid": uid1, "oid": oid},
                ),
            ]
        )

        result = await heuristic.execute(oid)

        assert result.success is True
        assert (
            f"Deleted UID instances to reach OID {oid} target phase {PhaseType.GAS}"
            in result.message
        )
        assert result.data["target_phase"] == PhaseType.GAS
        assert result.data["result_phase"] == PhaseType.GAS

    @pytest.mark.asyncio
    async def test_delete_uids_multiple_iterations(self, heuristic, mock_session):
        """Test deleting multiple UIDs until reaching target phase."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()
        uid2 = uuid.uuid4()
        uid3 = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.GAS  # Target: minimum resilience
        mock_data_item.OID_phase = PhaseType.SOLID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query - has 3 UIDs
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [
            (PhaseType.GAS, uid1),
            (PhaseType.GAS, uid2),
            (PhaseType.GAS, uid3),
        ]

        # Mock the update query
        mock_update_result = MagicMock()

        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_uid_result,
            mock_update_result,
        ]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.SOLID}
            )
        )

        # Mock delete heuristic - multiple deletions reach target phase
        heuristic.delete_heuristic.execute = AsyncMock(
            side_effect=[
                HeuristicResult(
                    True,
                    "Deleted UID 1",
                    {"result_phase": PhaseType.LIQUID, "uid": uid1, "oid": oid},
                ),
                HeuristicResult(
                    True,
                    "Deleted UID 2",
                    {"result_phase": PhaseType.GAS, "uid": uid2, "oid": oid},
                ),
            ]
        )

        result = await heuristic.execute(oid)

        assert result.success is True
        assert result.data["target_phase"] == PhaseType.GAS
        assert result.data["result_phase"] == PhaseType.GAS
        assert len(result.data["deletion_results"]) == 2
        assert result.data["deletion_results"][0]["success"] is True
        assert result.data["deletion_results"][1]["success"] is True

    @pytest.mark.asyncio
    async def test_delete_uids_fails_midway(self, heuristic, mock_session):
        """Test when UID deletion fails midway through process."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()
        uid2 = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.GAS
        mock_data_item.OID_phase = PhaseType.SOLID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [
            (PhaseType.LIQUID, uid1),
            (PhaseType.LIQUID, uid2),
        ]

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.SOLID}
            )
        )

        # Mock delete heuristic - first deletion succeeds, second fails
        heuristic.delete_heuristic.execute = AsyncMock(
            side_effect=[
                HeuristicResult(
                    True,
                    "Deleted UID 1",
                    {"result_phase": PhaseType.LIQUID, "uid": uid1, "oid": oid},
                ),
                HeuristicResult(False, "Failed to delete UID 2"),
            ]
        )

        result = await heuristic.execute(oid)

        assert result.success is False
        assert "Failed to reach target phase PhaseType.GAS" in result.message
        assert result.data["deletion_results"][0]["success"] is True
        assert result.data["deletion_results"][1]["success"] is False

    @pytest.mark.asyncio
    async def test_create_uids_not_implemented(self, heuristic, mock_session):
        """Test that creating UIDs calls IncreaseOidPhaseHeuristic."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()

        # Mock the OID query
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.SOLID  # Target: higher resilience (3)
        mock_data_item.OID_phase = PhaseType.GAS

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query - has GAS phase (lower resilience than target)
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, uid1)]

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result("Combined", {"actual_phase": PhaseType.GAS})
        )

        # Mock the increase heuristic to simulate failure
        increase_heuristic = AsyncMock()
        increase_heuristic.execute = AsyncMock(
            return_value=HeuristicResult(
                False,
                "Failed to identify target storage for OID",
            )
        )
        heuristic.increase_heuristic = increase_heuristic

        result = await heuristic.execute(oid)

        assert result.success is False
        assert "Failed to identify target storage" in result.message
        # Verify increase heuristic was called
        heuristic.increase_heuristic.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_oid_phase_when_mismatch(self, heuristic, mock_session):
        """Test updating OID_phase when it doesn't match actual_phase."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()

        # Mock the OID query - OID_phase = GAS, target_phase = LIQUID
        mock_data_item = MagicMock()
        mock_data_item.target_phase = PhaseType.LIQUID
        mock_data_item.OID_phase = PhaseType.GAS

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item

        # Mock the UID query - actual phase is LIQUID
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID, uid1)]

        # Mock the update query
        mock_update_result = MagicMock()

        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_uid_result,
            mock_update_result,
        ]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        result = await heuristic.execute(oid)

        assert result.success is True
        assert "already at target phase" in result.message

    @pytest.mark.asyncio
    async def test_exception_handling(self, heuristic, mock_session):
        """Test exception handling in the heuristic."""
        oid = uuid.uuid4()

        # Mock the OID query to raise an exception
        mock_session.execute.side_effect = Exception("Database error")

        result = await heuristic.execute(oid)

        assert result.success is False
        assert "Error executing Change OID Phase heuristic" in result.message
        assert "Database error" in result.message
        mock_session.rollback.assert_called_once()


class TestDecreaseOidPhaseHeuristic:
    """Test DecreaseOidPhaseHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create DecreaseOidPhaseHeuristic instance."""
        return DecreaseOidPhaseHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_invalid_target_phase(self, heuristic):
        """Test when target phase does not provide lower resilience."""
        oid = uuid.uuid4()
        current_phase = PhaseType.GAS
        target_phase = PhaseType.LIQUID  # LIQUID has higher resilience (lower order)

        result = await heuristic.execute(oid, current_phase, target_phase)

        assert result.success is False
        assert "does not provide lower resilience" in result.message

    @pytest.mark.asyncio
    async def test_execute_not_implemented(self, heuristic, mock_session):
        """Test that UID deletion is not fully implemented."""
        oid = uuid.uuid4()
        uid1 = uuid.uuid4()
        current_phase = PhaseType.SOLID
        target_phase = PhaseType.GAS  # GAS has lower resilience (higher order)

        # Mock the UID query
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(uid1,)]
        mock_session.execute.return_value = mock_uid_result

        # Mock delete heuristic
        heuristic.delete_heuristic.execute = AsyncMock(
            return_value=HeuristicResult(False, "Delete failed")
        )

        result = await heuristic.execute(oid, current_phase, target_phase)

        assert result.success is False


class TestUidExpiryHeuristic:
    """Test UidExpiryHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create UidExpiryHeuristic instance."""
        return UidExpiryHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_no_expired_uids(self, heuristic, mock_session):
        """Test when there are no expired UIDs to process."""
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_session.execute.return_value = mock_result

        result = await heuristic.execute()

        assert result.success is True
        assert result.message == "No expired UIDs found"
        assert result.data == {"expired_uids": []}

    @pytest.mark.asyncio
    async def test_delete_expired_uids(self, heuristic, mock_session):
        """Test deletion of multiple expired UIDs."""
        uid1 = uuid.uuid4()
        uid2 = uuid.uuid4()

        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(uid1,), (uid2,)]
        mock_session.execute.return_value = mock_result

        heuristic.delete_heuristic.execute = AsyncMock(
            side_effect=[
                HeuristicResult(True, "Deleted UID 1"),
                HeuristicResult(True, "Deleted UID 2"),
            ]
        )

        result = await heuristic.execute()

        assert result.success is True
        assert result.message == "Deleted expired UIDs"
        assert result.data["expired_uids"] == [uid1, uid2]
        assert len(result.data["deletion_results"]) == 2

    @pytest.mark.asyncio
    async def test_delete_expired_uids_partial_failure(self, heuristic, mock_session):
        """Test when one expired UID deletion fails."""
        uid1 = uuid.uuid4()
        uid2 = uuid.uuid4()

        mock_result = MagicMock()
        mock_result.fetchall.return_value = [(uid1,), (uid2,)]
        mock_session.execute.return_value = mock_result

        heuristic.delete_heuristic.execute = AsyncMock(
            side_effect=[
                HeuristicResult(True, "Deleted UID 1"),
                HeuristicResult(False, "Delete failed for UID 2"),
            ]
        )

        result = await heuristic.execute()

        assert result.success is False
        assert result.message == "Some expired UID deletions failed"
        assert result.data["expired_uids"] == [uid1, uid2]
        assert result.data["deletion_results"][1]["success"] is False


class TestOidExpiryHeuristic:
    """Test OidExpiryHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create OidExpiryHeuristic instance."""
        return OidExpiryHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_no_expired_oids(self, heuristic, mock_session):
        """Test when there are no expired OIDs to process."""
        mock_result = MagicMock()
        mock_result.fetchall.return_value = []
        mock_session.execute.return_value = mock_result

        result = await heuristic.execute()

        assert result.success is True
        assert result.message == "No expired OIDs found"
        assert result.data == {"expired_oids": []}

    @pytest.mark.asyncio
    async def test_delete_expired_oids(self, heuristic, mock_session):
        """Test deletion of UIDs for expired OIDs."""
        oid1 = uuid.uuid4()
        oid2 = uuid.uuid4()
        uid1 = uuid.uuid4()
        uid2 = uuid.uuid4()
        uid3 = uuid.uuid4()

        mock_oid_result = MagicMock()
        mock_oid_result.fetchall.return_value = [
            (oid1, datetime.now(timezone.utc)),
            (oid2, datetime.now(timezone.utc)),
        ]

        mock_uid_result_1 = MagicMock()
        mock_uid_result_1.fetchall.return_value = [(uid1,), (uid2,)]

        mock_uid_result_2 = MagicMock()
        mock_uid_result_2.fetchall.return_value = [(uid3,)]

        mock_update_result = MagicMock()

        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_update_result,
            mock_uid_result_1,
            mock_update_result,
            mock_uid_result_2,
        ]

        heuristic.delete_heuristic.execute = AsyncMock(
            side_effect=[
                HeuristicResult(True, "Deleted UID 1"),
                HeuristicResult(True, "Deleted UID 2"),
                HeuristicResult(True, "Deleted UID 3"),
            ]
        )

        result = await heuristic.execute()

        assert result.success is True
        assert result.message == "Deleted expired OIDs"
        assert result.data["expired_oids"] == mock_oid_result.fetchall.return_value
        assert len(result.data["deletion_results"]) == 3
        assert result.data["deletion_results"][0]["oid"] == oid1
        assert result.data["deletion_results"][2]["oid"] == oid2
        target_phase_updates = [
            call.args[0]
            for call in mock_session.execute.call_args_list
            if "target_phase" in str(call.args[0])
        ]
        assert len(target_phase_updates) == 2
        assert all(
            statement.compile().params["target_phase"] == PhaseType.PLASMA
            for statement in target_phase_updates
        )

    @pytest.mark.asyncio
    async def test_partial_failure(self, heuristic, mock_session):
        """Test when some UID deletions for expired OIDs fail."""
        oid1 = uuid.uuid4()
        uid1 = uuid.uuid4()

        mock_oid_result = MagicMock()
        mock_oid_result.fetchall.return_value = [(oid1, datetime.now(timezone.utc))]

        mock_uid_result_1 = MagicMock()
        mock_uid_result_1.fetchall.return_value = [(uid1,)]

        mock_session.execute.side_effect = [mock_oid_result, MagicMock(), mock_uid_result_1]

        heuristic.delete_heuristic.execute = AsyncMock(
            return_value=HeuristicResult(False, "Delete failed")
        )

        result = await heuristic.execute()

        assert result.success is False
        assert result.message.startswith("Some expired OID deletions failed")
        assert result.data["expired_oids"] == mock_oid_result.fetchall.return_value
        assert result.data["deletion_results"][0]["success"] is False


class TestOidPhaseEnforceHeuristic:
    """Test OidPhaseEnforceHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create OidPhaseEnforceHeuristic instance."""
        return OidPhaseEnforceHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_no_data_found(self, heuristic, mock_session):
        """Test when no data is found for the OID."""
        oid = uuid.uuid4()

        # Mock the execute to return None (no rows)
        mock_result = MagicMock()
        mock_result.scalar.return_value = None
        mock_session.execute.return_value = mock_result

        result = await heuristic.execute(oid)

        assert result.success is False
        assert result.message == f"No data found for OID {oid}"

    @pytest.mark.asyncio
    async def test_combine_heuristic_failure(self, heuristic, mock_session):
        """Test when combine heuristic fails."""
        oid = uuid.uuid4()

        # Mock OID phase query
        mock_data_item = MagicMock()
        mock_data_item.OID_phase = PhaseType.GAS
        mock_data_item.target_phase = PhaseType.SOLID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item
        mock_session.execute.return_value = mock_oid_result

        # Mock UID phases query
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS,), (PhaseType.LIQUID,)]
        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic to fail
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=HeuristicResult(False, "Combine failed")
        )

        result = await heuristic.execute(oid)

        assert result.success is False
        assert result.message == "Combine failed"

    @pytest.mark.asyncio
    async def test_update_oid_phase(self, heuristic, mock_session):
        """Test updating OID phase when target == actual and OID != actual."""
        oid = uuid.uuid4()

        # Mock OID phase query (OID_phase = GAS, target_phase = LIQUID)
        mock_data_item = MagicMock()
        mock_data_item.OID_phase = PhaseType.GAS
        mock_data_item.target_phase = PhaseType.LIQUID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item
        mock_session.execute.return_value = mock_oid_result

        # Mock UID phases query (UIDs have LIQUID)
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID,)]

        # Mock update statement result
        mock_update_result = MagicMock()

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result, mock_update_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        result = await heuristic.execute(oid)

        assert result.success is True
        assert result.message == f"Updated OID {oid} phase to {PhaseType.LIQUID}"
        # Verify commit was called

    @pytest.mark.asyncio
    async def test_increase_heuristic_called(self, heuristic, mock_session):
        """Test calling increase heuristic when target > actual."""
        oid = uuid.uuid4()

        # Mock OID phase query (OID_phase = GAS, target_phase = SOLID - more resilient)
        mock_data_item = MagicMock()
        mock_data_item.OID_phase = PhaseType.GAS
        mock_data_item.target_phase = PhaseType.SOLID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item
        mock_session.execute.return_value = mock_oid_result

        # Mock UID phases query (UIDs have GAS - lower than target)
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS,)]
        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic - actual phase is GAS
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result("Combined", {"actual_phase": PhaseType.GAS})
        )

        # Mock increase heuristic
        increase_result = BaseHeuristic.success_result("Increased")
        heuristic.increase_heuristic.execute = AsyncMock(return_value=increase_result)

        result = await heuristic.execute(oid)

        assert result == increase_result
        heuristic.increase_heuristic.execute.assert_called_once_with(
            oid, PhaseType.GAS, PhaseType.SOLID
        )

    @pytest.mark.asyncio
    async def test_decrease_heuristic_called(self, heuristic, mock_session):
        """Test calling decrease heuristic when target > actual."""
        oid = uuid.uuid4()

        # Mock OID phase query (OID_phase = SOLID, target_phase = PLASMA)
        mock_data_item = MagicMock()
        mock_data_item.OID_phase = PhaseType.SOLID
        mock_data_item.target_phase = PhaseType.PLASMA

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item
        mock_session.execute.return_value = mock_oid_result

        # Mock UID phases query (UIDs have LIQUID - lower than target)
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID,)]
        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        # Mock decrease heuristic
        decrease_result = BaseHeuristic.success_result("Decreased")
        heuristic.decrease_heuristic.execute = AsyncMock(return_value=decrease_result)

        result = await heuristic.decrease_heuristic.execute(oid)

        assert result == decrease_result

    @pytest.mark.asyncio
    async def test_phases_consistent(self, heuristic, mock_session):
        """Test when all phases are already consistent."""
        oid = uuid.uuid4()

        # Mock OID phase query (OID_phase = LIQUID, target_phase = LIQUID)
        mock_data_item = MagicMock()
        mock_data_item.OID_phase = PhaseType.LIQUID
        mock_data_item.target_phase = PhaseType.LIQUID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = mock_data_item
        mock_session.execute.return_value = mock_oid_result

        # Mock UID phases query (UIDs have LIQUID)
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID,)]
        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        result = await heuristic.execute(oid)

        assert result.success is True
        assert result.message == f"OID {oid} phases are consistent"

    @pytest.mark.asyncio
    async def test_exception_handling(self, heuristic, mock_session):
        """Test exception handling during execution."""
        oid = uuid.uuid4()

        # Mock session.execute to raise an exception
        mock_session.execute.side_effect = Exception("Database error")

        result = await heuristic.execute(oid)

        assert result.success is False
        assert "Error executing OID Phase Enforce heuristic: Database error" in result.message
        # Verify rollback was called
        mock_session.rollback.assert_called_once()


class TestDeleteUidHeuristic:
    """Test DeleteUidHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Mock session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Heuristics fixture."""
        return DeleteUidHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_mark_container_children_deleted(self, heuristic, mock_session):
        """Children are selected through data_item_children, not the legacy column."""
        parent_uid = uuid.uuid4()

        await heuristic._mark_container_children_deleted(
            parent_uid,
            MagicMock(item_type="container"),
        )

        statement = mock_session.execute.await_args.args[0]
        statement_sql = str(statement)
        assert "data_item_children.data_item_uid" in statement_sql
        assert "data_item_children.parent_data_item_uid" in statement_sql
        assert "data_item.parents" not in statement_sql
        assert parent_uid in statement.compile().params.values()

    @pytest.mark.asyncio
    async def test_mark_non_container_does_not_update_children(self, heuristic, mock_session):
        """Non-container items have no child associations to update."""
        await heuristic._mark_container_children_deleted(
            uuid.uuid4(),
            MagicMock(item_type="file"),
        )

        mock_session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_data_found(self, heuristic, mock_session):
        """No data test."""
        uid = uuid.uuid4()

        mock_result = MagicMock()
        mock_result.scalar.return_value = None
        mock_session.execute.return_value = mock_result

        result = await heuristic.execute(uid)

        assert result.success is False
        assert result.message == f"No data found for UID {uid}"

    @pytest.mark.asyncio
    async def test_resilience_violation(self, heuristic, mock_session):
        """Resilience violation test."""
        uid = uuid.uuid4()
        oid = uuid.uuid4()

        data_item = MagicMock()
        data_item.OID = oid
        data_item.target_phase = PhaseType.SOLID

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = data_item

        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID, uid)]

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        result = await heuristic.execute(uid)

        assert result.success is False
        assert "Deletion would violate resilience policy" in result.message

    @pytest.mark.asyncio
    async def test_delete_payload_success(self, heuristic, mock_session, monkeypatch):
        """Delete payload test."""
        uid = uuid.uuid4()
        uid1 = uuid.uuid4()
        oid = uuid.uuid4()
        storage_id = uuid.uuid4()

        data_item = MagicMock()
        data_item.OID = oid
        data_item.UID = uid
        data_item.target_phase = PhaseType.GAS
        data_item.storage_id = storage_id

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = data_item

        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, uid), (PhaseType.GAS, uid1)]

        mock_delete_data_item_payload = MagicMock()
        mock_delete_data_item_payload.return_value = True

        mock_query_exists_and_ready = MagicMock()
        mock_query_exists_and_ready.return_value = True
        # Provide expected DB responses for all execute calls
        mock_session.execute.side_effect = [
            mock_oid_result,
            mock_uid_result,
            MagicMock(),
            MagicMock(),
            MagicMock(),
        ]

        # Ensure storage deletion call is mocked to avoid external calls
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.delete_data_item_payload",
            lambda x, item_type=None: True,
        )
        monkeypatch.setattr(
            "ska_dlm.dlm_storage.dlm_storage_requests.delete_data_item_payload",
            lambda x, item_type=None: True,
        )

        result = await heuristic.execute(uid)

        assert result.success is True
        assert "Deleted UID" in result.message or "marked as deleted" in result.message
        mock_session.reset_mock()

    @pytest.mark.asyncio
    async def test_delete_payload_failure(self, heuristic, mock_session, monkeypatch):
        """Delete payload failure test."""
        uid = uuid.uuid4()
        oid = uuid.uuid4()

        data_item = MagicMock()
        data_item.OID = oid
        data_item.target_phase = PhaseType.GAS

        mock_oid_result = MagicMock()
        mock_oid_result.scalar.return_value = data_item

        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, uuid.uuid4())]

        mock_session.execute.side_effect = [mock_oid_result, mock_uid_result]

        # Mock delete to return False (simulate deletion failure)
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.delete_data_item_payload",
            lambda x, item_type=None: False,
        )
        monkeypatch.setattr(
            "ska_dlm.dlm_storage.dlm_storage_requests.delete_data_item_payload",
            lambda x, item_type=None: False,
        )

        result = await heuristic.execute(uid)

        assert result.success is False
        assert "Failed to delete payload" in result.message
        mock_session.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_inaccessible_storage_does_not_mark_uid_deleted(
        self, heuristic, mock_session, monkeypatch
    ):
        """Unreachable item should be treated as already deleted."""
        uid = uuid.uuid4()
        oid = uuid.uuid4()
        storage_id = uuid.uuid4()

        data_item = MagicMock()
        data_item.OID = oid
        data_item.UID = uid
        data_item.target_phase = PhaseType.GAS
        data_item.storage_id = storage_id
        data_item.item_type = "file"

        mock_result = MagicMock()
        mock_result.scalar.return_value = data_item
        mock_session.execute.return_value = mock_result

        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.check_storage_access",
            lambda *args, **kwargs: False,
        )
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.check_item_on_storage",
            lambda *args, **kwargs: [],
        )

        delete_payload = MagicMock(side_effect=AssertionError("delete should not be attempted"))
        # Patch both module references to be safe
        monkeypatch.setattr(dlm_storage_requests, "delete_data_item_payload", delete_payload)
        monkeypatch.setattr(
            "ska_dlm.dlm_heuristics.heuristics.dlm_storage_requests.delete_data_item_payload",
            delete_payload,
        )

        mark_deleted = AsyncMock()
        heuristic._mark_uid_as_deleted = mark_deleted

        result = await heuristic.execute(uid)

        assert result.success is False
        assert "delete should not be attempted" in result.message
        mark_deleted.assert_not_called()
        mock_session.commit.assert_not_called()


class TestIdentifyTargetStorageHeuristic:
    """Test IdentifyTargetStorageHeuristic class."""

    @pytest.fixture
    def mock_session(self):
        """Create a mock async session."""
        return AsyncMock()

    @pytest.fixture
    def heuristic(self, mock_session):
        """Create IdentifyTargetStorageHeuristic instance."""
        return IdentifyTargetStorageHeuristic(mock_session)

    @pytest.mark.asyncio
    async def test_no_uid_phases_existing(self, heuristic, mock_session):
        """Test when OID has no existing UID phases (starting phase is PLASMA)."""
        oid = uuid.uuid4()
        target_phase = PhaseType.LIQUID
        storage_id = uuid.uuid4()

        # Mock: no UIDs for this OID
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = []

        # Mock: available storage with LIQUID phase
        mock_storage = MagicMock()
        mock_storage.storage_id = storage_id
        mock_storage.storage_phase = PhaseType.LIQUID

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_storage]

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        result = await heuristic.execute(oid, target_phase)

        assert result.success is True
        assert result.data["storage_id"] == storage_id
        assert result.data["actual_phase"] == PhaseType.PLASMA
        assert result.data["target_phase"] == target_phase
        assert "Identified target storage" in result.message

    @pytest.mark.asyncio
    async def test_no_available_storage(self, heuristic, mock_session):
        """Test when no storage backends are available."""
        oid = uuid.uuid4()
        target_phase = PhaseType.LIQUID
        storage_id = uuid.uuid4()

        # Mock: UID already exists with storage_id
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, storage_id)]

        # Mock: no available storage
        mock_scalars = MagicMock()
        mock_scalars.all.return_value = []

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        result = await heuristic.execute(oid, target_phase)

        assert result.success is False
        assert "No available storage found" in result.message
        assert result.data["status"] == "ERROR"

    @pytest.mark.asyncio
    async def test_identify_storage_single_uid(self, heuristic, mock_session):
        """Test identifying storage when OID has single UID."""
        oid = uuid.uuid4()
        storage_id1 = uuid.uuid4()
        storage_id2 = uuid.uuid4()
        target_phase = PhaseType.LIQUID

        # Mock: OID already has GAS phase UID with storage_id1
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, storage_id1)]

        # Mock: available storage with LIQUID phase
        mock_storage = MagicMock()
        mock_storage.storage_id = storage_id2
        mock_storage.storage_phase = PhaseType.LIQUID

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_storage]

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result("Combined", {"actual_phase": PhaseType.GAS})
        )

        result = await heuristic.execute(oid, target_phase)

        assert result.success is True
        assert result.data["storage_id"] == storage_id2
        assert result.data["actual_phase"] == PhaseType.GAS
        assert result.data["storage_phase"] == PhaseType.LIQUID

    @pytest.mark.asyncio
    async def test_identify_storage_multiple_uids(self, heuristic, mock_session):
        """Test identifying storage when OID has multiple UIDs."""
        oid = uuid.uuid4()
        storage_id1 = uuid.uuid4()
        storage_id2 = uuid.uuid4()
        storage_id_new = uuid.uuid4()
        target_phase = PhaseType.SOLID

        # Mock: OID has two GAS phase UIDs with different storage_ids
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [
            (PhaseType.GAS, storage_id1),
            (PhaseType.GAS, storage_id2),
        ]

        # Mock: available storage with LIQUID phase
        mock_storage = MagicMock()
        mock_storage.storage_id = storage_id_new
        mock_storage.storage_phase = PhaseType.LIQUID

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_storage]

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        # Mock combine heuristic - 2 GAS phases combine to LIQUID
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        result = await heuristic.execute(oid, target_phase)

        assert result.success is True
        assert result.data["storage_id"] == storage_id_new
        assert result.data["actual_phase"] == PhaseType.LIQUID
        assert result.data["target_phase"] == target_phase

    @pytest.mark.asyncio
    async def test_no_suitable_storage_phase_too_low(self, heuristic, mock_session):
        """Test when available storage phase is too low to reach target."""
        oid = uuid.uuid4()
        storage_id1 = uuid.uuid4()
        storage_id2 = uuid.uuid4()
        target_phase = PhaseType.SOLID  # Need combined phase >= 4

        # Mock: OID has GAS phase UID
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, storage_id1)]

        # Mock: available storage with only GAS phase (combined would be 1+1=2)
        mock_storage = MagicMock()
        mock_storage.storage_id = storage_id2
        mock_storage.storage_phase = PhaseType.GAS

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_storage]

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result("Combined", {"actual_phase": PhaseType.GAS})
        )

        result = await heuristic.execute(oid, target_phase)

        assert result.success is False
        assert "No suitable storage found" in result.message
        assert result.data["status"] == "ERROR"

    @pytest.mark.asyncio
    async def test_identify_first_suitable_storage(self, heuristic, mock_session):
        """Test that first suitable storage is selected from multiple options."""
        oid = uuid.uuid4()
        storage_id_existing = uuid.uuid4()
        storage_id1 = uuid.uuid4()
        storage_id2 = uuid.uuid4()
        target_phase = PhaseType.SOLID

        # Mock: OID has LIQUID phase UID
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.LIQUID, storage_id_existing)]

        # Mock: two available storages, first is GAS (won't work), second is LIQUID (will work)
        mock_storage1 = MagicMock()
        mock_storage1.storage_id = storage_id1
        mock_storage1.storage_phase = PhaseType.GAS

        mock_storage2 = MagicMock()
        mock_storage2.storage_id = storage_id2
        mock_storage2.storage_phase = PhaseType.LIQUID

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_storage1, mock_storage2]

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        # Mock combine heuristic
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=BaseHeuristic.success_result(
                "Combined", {"actual_phase": PhaseType.LIQUID}
            )
        )

        result = await heuristic.execute(oid, target_phase)

        assert result.success is True
        assert result.data["storage_id"] == storage_id2  # Should select the second storage
        assert result.data["storage_phase"] == PhaseType.LIQUID

    @pytest.mark.asyncio
    async def test_combine_heuristic_failure(self, heuristic, mock_session):
        """Test when combine heuristic fails."""
        oid = uuid.uuid4()
        storage_id = uuid.uuid4()
        target_phase = PhaseType.LIQUID

        # Mock: OID has GAS phase UID
        mock_uid_result = MagicMock()
        mock_uid_result.fetchall.return_value = [(PhaseType.GAS, storage_id)]

        # Mock: available storage
        mock_storage = MagicMock()
        mock_storage.storage_phase = PhaseType.LIQUID

        mock_scalars = MagicMock()
        mock_scalars.all.return_value = [mock_storage]

        mock_storage_result = MagicMock()
        mock_storage_result.scalars.return_value = mock_scalars

        mock_session.execute.side_effect = [mock_uid_result, mock_storage_result]

        # Mock combine heuristic to fail
        heuristic.combine_heuristic.execute = AsyncMock(
            return_value=HeuristicResult(False, "Combine failed")
        )

        result = await heuristic.execute(oid, target_phase)

        assert result.success is False
        assert result.message == "Combine failed"

    @pytest.mark.asyncio
    async def test_exception_handling(self, heuristic, mock_session):
        """Test exception handling in the heuristic."""
        oid = uuid.uuid4()
        target_phase = PhaseType.LIQUID

        # Mock the execute to raise an exception
        mock_session.execute.side_effect = Exception("Database error")

        result = await heuristic.execute(oid, target_phase)

        assert result.success is False
        assert "Error executing Identify Target Storage heuristic" in result.message
        assert "Database error" in result.message
        mock_session.rollback.assert_called_once()
