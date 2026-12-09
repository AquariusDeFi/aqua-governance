"""Staging an update or a submit writes only to a proposal that is still open for staging.

The proposal is read again under its row lock.  Each test commits a promotion from inside
the declared-owner check and checks that the staging request then answers 404 and leaves
the proposal as the promotion left it.

A hash a concurrent request stages between the uniqueness check and the write gets the
same 400 as one staged before the check.
"""
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from rest_framework.serializers import ModelSerializer
from rest_framework.test import APIClient

from aqua_governance.governance.models import Proposal
from aqua_governance.governance.proposal_queue import get_queue_week_start
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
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


class ConcurrentHashStagingTests(TestCase):
    """Another request stages the same hash after this one has checked it is free."""

    def setUp(self):
        super().setUp()
        self.ice_supply_patcher = patch_ice_circulating_supply()
        self.ice_supply_patcher.start()
        self.addCleanup(self.ice_supply_patcher.stop)
        self.client = APIClient(raise_request_exception=False)

    def staged_meanwhile(self, **hash_columns):
        """inspect_envelope runs after the checks and before the write: the other request commits there."""
        def stage():
            make_general_proposal(title='The other request', **hash_columns)
            return Proposal.FINE
        return patch(INSPECT_ENVELOPE, side_effect=lambda **kwargs: stage())

    def test_a_create_whose_hash_was_staged_meanwhile_is_a_400(self):
        submitted_hash = distinct_hash(7000)

        with self.staged_meanwhile(transaction_hash=submitted_hash):
            response = self.client.post('/api/proposal/', {
                'proposed_by': DEFAULT_PROPOSED_BY,
                'title': 'Title',
                'text': '<p>Text</p>',
                'transaction_hash': submitted_hash,
                'envelope_xdr': 'create-xdr',
                'discord_username': None,
            }, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertIn('transaction_hash', response.json())
        self.assertEqual(Proposal.objects.filter(transaction_hash=submitted_hash).count(), 1)

    def test_an_update_or_submit_whose_hash_was_staged_meanwhile_is_a_400(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(7010))
        Proposal.objects.filter(id=proposal.id).update(last_updated_at=timezone.now() - timedelta(days=30))
        start_at, end_at = _submit_window()
        cases = [
            ('put', '/api/proposal/{0}/'.format(proposal.id), {
                'new_title': 'Title', 'new_text': '<p>Text</p>', 'new_envelope_xdr': 'update-xdr',
            }),
            ('post', '/api/proposal/{0}/submit/'.format(proposal.id), {
                'start_at': start_at.isoformat(), 'end_at': end_at.isoformat(), 'new_envelope_xdr': 'submit-xdr',
            }),
        ]
        for index, (method, url, payload) in enumerate(cases):
            submitted_hash = distinct_hash(7100 + 10 * index)
            with self.subTest(url=url), self.staged_meanwhile(
                transaction_hash=distinct_hash(7101 + 10 * index), new_transaction_hash=submitted_hash,
            ), patch(OWNER_CHECK):
                response = getattr(self.client, method)(
                    url, dict(payload, new_transaction_hash=submitted_hash), format='json',
                )

                self.assertEqual(response.status_code, 400)
                self.assertIn('new_transaction_hash', response.json())
                proposal.refresh_from_db()
                self.assertEqual(proposal.action, Proposal.NONE)

    def test_another_integrity_failure_of_the_write_is_not_this_400(self):
        """A write that breaks another constraint, here the check on version, is not a hash conflict."""
        self.client = APIClient()
        create, update = ModelSerializer.create, ModelSerializer.update
        proposal = make_general_proposal(transaction_hash=distinct_hash(7200))
        cases = [
            ('create', lambda serializer, data: create(serializer, dict(data, version=-1)),
             lambda: self.client.post('/api/proposal/', {
                 'proposed_by': DEFAULT_PROPOSED_BY, 'title': 'Title', 'text': '<p>Text</p>',
                 'transaction_hash': distinct_hash(7210), 'envelope_xdr': 'create-xdr', 'discord_username': None,
             }, format='json')),
            ('update', lambda serializer, instance, data: update(serializer, instance, dict(data, version=-1)),
             lambda: self.client.put('/api/proposal/{0}/'.format(proposal.id), {
                 'new_title': 'Title', 'new_text': '<p>Text</p>', 'new_envelope_xdr': 'update-xdr',
                 'new_transaction_hash': distinct_hash(7220),
             }, format='json')),
        ]
        for method, write, request in cases:
            with self.subTest(write=method), patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(
                OWNER_CHECK,
            ), patch.object(ModelSerializer, method, autospec=True, side_effect=write):
                with self.assertRaises(IntegrityError):
                    response = request()
                    self.fail('answered {0}: {1}'.format(response.status_code, response.content))
