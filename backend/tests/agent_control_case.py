import os
import tempfile
import unittest
from unittest import mock


class AgentControlTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {"AGENT_CONTROL_STATE_FILE": os.path.join(directory, "control.json")},
            )
        )

    def _corrupt(self):
        from backend.api.routers.agent_control import state_file

        state_file().write_text("{not json", encoding="utf-8")

    def test_missing_file_is_idle_not_an_error(self):
        from backend.api.routers.agent_control import read_control_state

        self.assertEqual(read_control_state().state, "IDLE")

    def test_malformed_state_raises_and_api_surfaces_it(self):
        from fastapi import HTTPException

        from backend.api.routers.agent_control import (
            ControlStateError,
            get_agent_state,
            read_control_state,
        )

        self._corrupt()
        with self.assertRaises(ControlStateError):
            read_control_state()
        with self.assertRaises(HTTPException) as ctx:
            get_agent_state()
        self.assertEqual(ctx.exception.status_code, 500)

    def test_untrusted_state_parks_turn_loop_and_safety_gate(self):
        from backend.browser_safety import (
            HumanWheelPaused,
            require_human_not_driving,
        )
        from backend.exec.agent_turn import _human_paused

        self._corrupt()
        self.assertTrue(_human_paused())
        with self.assertRaises(HumanWheelPaused):
            require_human_not_driving()

    def test_write_recovers_from_malformed_state(self):
        from backend.api.routers.agent_control import (
            AgentControlState,
            read_control_state,
            write_control_state,
        )

        self._corrupt()
        write_control_state(AgentControlState(state="RUNNING"))
        self.assertEqual(read_control_state().state, "RUNNING")

    def test_write_is_atomic_and_leaves_no_tmp_file(self):
        import json
        import os

        from backend.api.routers.agent_control import (
            AgentControlState,
            state_file,
            write_control_state,
        )

        write_control_state(AgentControlState(state="PAUSED_BY_USER"))
        path = state_file()
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["state"], "PAUSED_BY_USER")
        self.assertFalse(os.path.exists(str(path) + ".tmp"))

    def test_resolve_without_pending_handoff_keeps_manual_pause(self):
        from backend.api.routers.agent_control import (
            HandoffResolve,
            pause_agent,
            read_control_state,
            resolve_handoff,
        )

        pause_agent()
        result = resolve_handoff(HandoffResolve())
        self.assertEqual(result["state"], "PAUSED_BY_USER")
        self.assertEqual(read_control_state().state, "PAUSED_BY_USER")

    def test_resolve_with_pending_handoff_resumes(self):
        from backend.api.routers.agent_control import (
            HandoffRequest,
            HandoffResolve,
            read_control_state,
            request_handoff,
            resolve_handoff,
        )

        request_handoff(HandoffRequest(reason="login wall"))
        result = resolve_handoff(HandoffResolve())
        self.assertEqual(result["state"], "RUNNING")
        self.assertIsNone(result["handoff_reason"])
        self.assertFalse(read_control_state().handoff_pending)

    def test_state_api_response(self):
        from backend.api.routers.agent_control import (
            get_agent_state,
            write_control_state,
            AgentControlState,
        )

        state = AgentControlState(
            state="RUNNING",
            active_issue=123,
            phase="coding",
            phase_started_at=1000.0,
            last_activity_at=2000.0,
        )
        write_control_state(state)
        response = get_agent_state()
        self.assertIn("phase_duration", response)
        self.assertGreater(response["phase_duration"], 0)
        self.assertIn("last_activity_seconds", response)
        self.assertGreater(response["last_activity_seconds"], 0)
