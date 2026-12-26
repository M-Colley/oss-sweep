"""Stateless review requests and coordinator-bound approval receipts."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from oss_sweep import gate, providers
from test_proposals import edit, task
from test_providers import ollama_response, openai_response


def packet():
    source = dict(
        task(),
        repository="acme/demo",
        base_sha="b" * 40,
        id="d" * 24,
        kind="bugfix",
        objective="Preserve the middle value",
        hints=["leaked recommendation"],
        omitted=[{"path": "notes", "reason": "leaked author reasoning"}],
        issue=dict(
            number=42,
            title="Wrong middle value",
            body="A concrete report",
            labels=["leaked suggestion"],
            comments=[{"body": "leaked verdict"}],
        ),
    )
    return gate.packet(source, "a" * 40, edit())


class CleanAuditTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = gate.Gate(self.state)
        self.identity, self.payload = packet()

    def audit(self, verdict="approve", reservation=7):
        nonce = self.ledger.begin_audit(self.identity, self.payload)
        event = gate.save_audit(
            self.state,
            self.identity,
            json.dumps(dict(verdict=verdict, reason="Checks the missing row.")),
            dict(reservation_id=reservation, model="independent", provider="ollama"),
            payload=self.payload,
            nonce=nonce,
        )
        return json.loads(Path(event["review"]).read_text(encoding="utf-8"))

    def test_blind_prompt_omits_recommendations_and_conversation(self):
        _, payload = packet()
        data = json.loads(payload)
        self.assertNotIn("leaked", payload)
        self.assertEqual(data["task"]["issue"]["body"], "A concrete report")
        self.assertEqual(data["task"]["objective"], "Preserve the middle value")
        self.assertEqual(data["task"]["files"]["sample.py"], "one\ntwo\nthree\n")
        self.assertEqual(data["diff"], edit())

    def test_receipt_requires_coordinator_and_the_exact_approved_record(self):
        review = self.audit()
        restarted = gate.Gate(self.state)
        restarted.require_audit(self.identity, self.payload, review)
        for key, value in (
            ("reason", "A different explanation"),
            ("reviewer", "audit/8"),
            ("verdict", "revise"),
            ("usage", dict(reservation_id=7)),
            ("audit_nonce", "0" * 32),
            ("response_sha256", "0" * 64),
        ):
            with (
                self.subTest(field=key),
                self.assertRaisesRegex(ValueError, "gate audit"),
            ):
                restarted.require_audit(
                    self.identity, self.payload, {**review, key: value}
                )
        with self.assertRaisesRegex(ValueError, "gate audit"):
            restarted.require_audit(self.identity, self.payload + " ", review)
        with self.assertRaisesRegex(ValueError, "gate audit"):
            restarted.require_audit(
                dict(self.identity, head="b" * 40), self.payload, review
            )
        other = gate.Gate(self.state / "different-coordinator")
        with self.assertRaisesRegex(ValueError, "gate audit"):
            other.require_audit(self.identity, self.payload, review)

    def test_reissued_task_also_replaces_the_prior_patch_approval(self):
        approval = self.audit()
        old = self.identity, self.payload
        self.identity = dict(self.identity, task_id="7" * 24)
        self.payload = json.dumps(
            dict(json.loads(self.payload), identity=self.identity)
        )
        self.audit("revise", reservation=8)
        with self.assertRaisesRegex(ValueError, "gate audit"):
            self.ledger.require_audit(*old, approval)

    def test_only_the_latest_completed_attempt_can_approve(self):
        approval = self.audit()
        revised = self.audit("revise", reservation=8)
        self.assertNotEqual(approval["audit_nonce"], revised["audit_nonce"])
        for record in (approval, revised, dict(revised, verdict="approve")):
            with self.assertRaisesRegex(ValueError, "gate audit"):
                self.ledger.require_audit(self.identity, self.payload, record)
        fresh = self.audit(reservation=9)
        self.ledger.require_audit(self.identity, self.payload, fresh)
        # A new attempt starts, then the provider stops responding.
        self.ledger.begin_audit(self.identity, self.payload)
        with self.assertRaisesRegex(ValueError, "gate audit"):
            self.ledger.require_audit(self.identity, self.payload, fresh)
        with self.assertRaisesRegex(ValueError, "superseded"):
            gate.save_audit(
                self.state,
                self.identity,
                '{"verdict":"approve","reason":"Late."}',
                {"reservation_id": 10},
                payload=self.payload,
                nonce=approval["audit_nonce"],
            )

    def test_private_context_and_reviewer_text_stay_out_of_receipt_ledger(self):
        approval = self.audit()
        raw = self.ledger.path.read_bytes()
        for value in (
            approval["reason"],
            approval["audit_nonce"],
            "acme/demo",
            "A concrete report",
            "sample.py",
            "independent",
        ):
            self.assertNotIn(value.encode(), raw)

    def test_review_transports_send_only_fresh_messages(self):
        user = {"role": "user", "content": self.payload}
        config = {
            "model": "fixture",
            "previous_response_id": "untrusted",
            "messages": ["prior"],
        }
        with patch.object(providers, "_post", return_value=ollama_response()) as post:
            providers.complete(
                dict(config, kind="ollama"),
                self.payload,
                512,
                system_prompt=gate.SYSTEM,
            )
            body = post.call_args.args[1]
            self.assertEqual(
                body["messages"], [{"role": "system", "content": gate.SYSTEM}, user]
            )
            self.assertNotIn("context", body)
        with (
            patch.object(providers, "_post", return_value=openai_response()) as post,
            patch.dict("os.environ", OPENAI_API_KEY="fixture"),
        ):
            providers.complete(
                dict(config, kind="openai"),
                self.payload,
                512,
                system_prompt=gate.SYSTEM,
            )
            body = post.call_args.args[1]
            self.assertIs(body["store"], False)
            self.assertEqual(body["input"], [user])
            self.assertEqual(body["instructions"], gate.SYSTEM)
            self.assertNotIn("previous_response_id", body)
            self.assertNotIn("conversation", body)
