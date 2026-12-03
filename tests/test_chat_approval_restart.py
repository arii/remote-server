import json
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend.api.routers import chat


class ChatApprovalRestartTest(unittest.TestCase):
    session = "test-approval"
    repo = "arii/example"
    interrupt = {"id": "interrupt", "value": {"action_requests": [{"kind": "test"}]}}

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"DEEP_AGENT_STATE_DIR": root}))
        self.checkpoint = self.enterContext(
            patch.object(chat, "_approval_checkpoint", return_value="checkpoint")
        )
        self.resume = self.enterContext(
            patch.object(chat, "run_resume_spawn", return_value=(0, "Done"))
        )
        self.execute = self.enterContext(
            patch.object(chat.proposal_exec, "execute_proposals", return_value=[])
        )
        self.enterContext(patch.object(chat, "ledger_append"))
        self.enterContext(
            patch.object(
                chat, "checked_requests", return_value=[(True, "Approved card")]
            )
        )

    def publish(self):
        blob = {"thread_id": self.session, "interrupts": [self.interrupt]}
        frames = list(
            chat._approval_events(
                self.session,
                self.repo,
                {"gh": self.repo},
                ["INTERRUPT:" + json.dumps(blob)],
                0,
            )
        )
        self.assertTrue(any("event: approval" in frame for frame in frames))
        return chat.chat_session_status(self.session)["approval"]["approval_id"]

    def fresh_backend(self):
        self.enterContext(patch.object(chat, "pending_resumes", {}))
        self.enterContext(patch.object(chat, "chat_sessions", {}))

    def test_restart_reattaches_without_replay_then_allows_one_explicit_approval(self):
        self.fresh_backend()
        approval_id = self.publish()
        self.fresh_backend()
        status = chat.chat_session_status(self.session)
        self.assertEqual(status["state"], "approval_pending")
        self.assertEqual(status["approval"]["proposals"], ["Approved card"])
        self.assertEqual(status["text"], "")
        self.resume.assert_not_called()
        self.execute.assert_not_called()
        self.assertEqual(
            chat._resume_decision(self.session, "stale-approval", "approve", "")[1], 409
        )
        self.resume.assert_not_called()
        self.assertEqual(
            chat._resume_decision(self.session, approval_id, "approve", "")[1], 202
        )
        self.assertEqual(
            chat._resume_decision(self.session, approval_id, "approve", "")[1], 409
        )
        self.resume.assert_called_once()
        self.execute.assert_called_once()

    def test_mismatched_or_expired_checkpoint_is_not_restored(self):
        self.fresh_backend()
        self.publish()
        self.fresh_backend()
        self.checkpoint.return_value = "different-checkpoint"
        with self.assertRaises(HTTPException) as mismatch:
            chat.chat_session_status(self.session)
        self.assertEqual(mismatch.exception.status_code, 404)
        self.checkpoint.return_value = "checkpoint"
        with patch.object(
            chat.time,
            "time",
            return_value=chat.time.time() + chat.PENDING_RESUME_TTL + 1,
        ):
            with self.assertRaises(HTTPException) as expired:
                chat.chat_session_status(self.session)
            self.assertEqual(expired.exception.status_code, 404)
        self.resume.assert_not_called()
        self.execute.assert_not_called()

    def test_reject_does_not_execute_proposed_writes(self):
        self.fresh_backend()
        approval_id = self.publish()
        self.fresh_backend()
        self.assertEqual(
            chat._resume_decision(self.session, approval_id, "reject", "")[1], 202
        )
        self.resume.assert_called_once()
        self.execute.assert_not_called()

    def test_restart_mid_decision_does_not_replay_uncertain_work(self):
        self.fresh_backend()
        approval_id = self.publish()

        def crash(*args):
            self.fresh_backend()
            self.assertEqual(
                chat._resume_decision(self.session, approval_id, "approve", "")[1], 404
            )
            raise SystemExit("crashed after claiming approval")

        self.resume.side_effect = crash
        with self.assertRaises(SystemExit):
            chat._resume_decision(self.session, approval_id, "approve", "")
        self.execute.assert_not_called()

    def test_old_decision_cannot_approve_followup_card(self):
        self.fresh_backend()
        approval_id = self.publish()
        followup = {**self.interrupt, "id": "followup-interrupt"}
        blob = {"thread_id": self.session, "interrupts": [followup]}
        self.resume.return_value = (3, "INTERRUPT:" + json.dumps(blob))
        result, status, _ = chat._resume_decision(
            self.session, approval_id, "approve", ""
        )
        self.assertEqual(status, 202)
        self.assertNotEqual(result["approval"]["approval_id"], approval_id)
        self.fresh_backend()
        self.assertEqual(
            chat._resume_decision(self.session, approval_id, "approve", "")[1], 409
        )
        self.resume.assert_called_once()
        self.execute.assert_called_once()
