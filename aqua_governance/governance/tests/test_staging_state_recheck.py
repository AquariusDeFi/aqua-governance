"""Staging an update or a submit re-reads the proposal under its row lock.

The view selects the proposal before the request body is validated; a promotion can commit
in between.  These tests commit that promotion at the last point before the staging write
(the declared-owner check, which runs after validation) and check that the write then
leaves the proposal as the promotion left it.
"""
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from rest_framework.test import APIClient

from aqua_governance.governance.models import Proposal
from aqua_governance.governance.proposal_queue import get_queue_week_start
from aqua_governance.governance.tests._factories import (
    distinct_hash,
    make_general_proposal,
    patch_ice_circulating_supply,
)


INSPECT_ENVELOPE = 'aqua_governance.governance.serializers_v2.inspect_envelope'
OWNER_CHECK = 'aqua_governance.governance.views.ProposalViewSet._reject_declared_owner_mismatch'


def _submit_window():
    start_at = get_queue_week_start(timezone.now()) + timedelta(weeks=1)
    return start_at, start_at + timedelta(days=7, seconds=-1)


class StagingStateRecheckTests(TestCase):
    def setUp(self):
        super().setUp()
        self.ice_supply_patcher = patch_ice_circulating_supply()
        self.ice_supply_patcher.start()
        self.addCleanup(self.ice_supply_patcher.stop)
        self.client = APIClient()
        self.start_at, self.end_at = _submit_window()

    def discussed_proposal(self, index, **overrides):
        proposal = make_general_proposal(transaction_hash=distinct_hash(index), **overrides)
        Proposal.objects.filter(id=proposal.id).update(
            last_updated_at=timezone.now() - settings.DISCUSSION_TIME - timedelta(days=1),
        )
        proposal.refresh_from_db()
        return proposal

    def queue(self, proposal, submit_hash):
        """What a submit promotion commits."""
        Proposal.objects.filter(id=proposal.id).update(
            proposal_status=Proposal.QUEUED,
            action=Proposal.NONE,
            start_at=self.start_at,
            end_at=self.end_at,
            transaction_hash=submit_hash,
            new_transaction_hash=None,
            new_start_at=None,
            new_end_at=None,
        )

    def post_submit(self, proposal, submit_hash, during_owner_check):
        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(
            OWNER_CHECK, side_effect=lambda *_args: during_owner_check(),
        ):
            return self.client.post(
                '/api/proposal/{0}/submit/'.format(proposal.id),
                {
                    'start_at': self.start_at.isoformat(),
                    'end_at': self.end_at.isoformat(),
                    'new_transaction_hash': submit_hash,
                    'new_envelope_xdr': 'submit-xdr',
                },
                format='json',
            )

    def test_a_submit_staged_after_the_proposal_was_queued_changes_nothing(self):
        submit_hash = distinct_hash(3001)
        proposal = self.discussed_proposal(
            3000,
            action=Proposal.TO_SUBMIT,
            new_transaction_hash=submit_hash,
            new_start_at=self.start_at,
            new_end_at=self.end_at,
        )

        response = self.post_submit(proposal, submit_hash, lambda: self.queue(proposal, submit_hash))

        self.assertEqual(response.status_code, 404, response.data)
        proposal.refresh_from_db()
        self.assertEqual(proposal.proposal_status, Proposal.QUEUED)
        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertIsNone(proposal.new_transaction_hash)

    def test_a_submit_staged_after_a_text_update_was_applied_changes_nothing(self):
        proposal = self.discussed_proposal(
            3010,
            action=Proposal.TO_SUBMIT,
            new_transaction_hash=distinct_hash(3011),
            new_start_at=self.start_at,
            new_end_at=self.end_at,
        )

        def apply_update():
            Proposal.objects.filter(id=proposal.id).update(
                action=Proposal.NONE,
                last_updated_at=timezone.now(),
                version=proposal.version + 1,
                new_transaction_hash=None,
            )

        response = self.post_submit(proposal, distinct_hash(3012), apply_update)

        self.assertEqual(response.status_code, 404, response.data)
        proposal.refresh_from_db()
        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertIsNone(proposal.new_transaction_hash)

    def test_an_update_staged_after_the_proposal_was_queued_changes_nothing(self):
        proposal = self.discussed_proposal(3020)
        submit_hash = distinct_hash(3021)

        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(
            OWNER_CHECK, side_effect=lambda *_args: self.queue(proposal, submit_hash),
        ):
            response = self.client.put(
                '/api/proposal/{0}/'.format(proposal.id),
                {
                    'new_title': 'Updated title',
                    'new_text': '<p>Updated text</p>',
                    'new_transaction_hash': distinct_hash(3022),
                    'new_envelope_xdr': 'update-xdr',
                },
                format='json',
            )

        self.assertEqual(response.status_code, 404, response.data)
        proposal.refresh_from_db()
        self.assertEqual(proposal.proposal_status, Proposal.QUEUED)
        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertEqual(proposal.transaction_hash, submit_hash)
        self.assertEqual(proposal.start_at, self.start_at)
        self.assertIsNone(proposal.new_transaction_hash)
