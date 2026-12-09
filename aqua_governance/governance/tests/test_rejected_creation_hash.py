"""A rejected creation releases its transaction hash; re-arming the creation puts it back.

The rejection marker keeps the hash, so the alert dedup and the operator's re-arm still
know which payment was rejected.
"""
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase

from rest_framework.test import APIClient

from aqua_governance.governance import proposal_transactions
from aqua_governance.governance.models import Proposal
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
    distinct_hash,
    make_asset_proposal,
    make_general_proposal,
    patch_ice_circulating_supply,
)
from aqua_governance.governance.tests._promotions import ALERT, VERIFY_PAYMENT, verifies


INSPECT_ENVELOPE = 'aqua_governance.governance.serializers_v2.inspect_envelope'


class RejectedCreationHashTests(TestCase):
    def setUp(self):
        super().setUp()
        self.ice_supply_patcher = patch_ice_circulating_supply()
        self.ice_supply_patcher.start()
        self.addCleanup(self.ice_supply_patcher.stop)

    def reject(self, proposal):
        with patch(VERIFY_PAYMENT, side_effect=verifies(Proposal.INVALID_PAYMENT)), patch(ALERT):
            proposal_transactions.check_transaction(proposal)
        proposal.refresh_from_db()

    def test_a_rejected_creation_releases_its_transaction_hash(self):
        transaction_hash = distinct_hash(4000)
        proposal = make_general_proposal(action=Proposal.TO_CREATE, draft=True, transaction_hash=transaction_hash)

        self.reject(proposal)

        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertTrue(proposal.hide)
        self.assertIsNone(proposal.transaction_hash)
        self.assertEqual(proposal.payment_check_rejected_hash, transaction_hash)

    def test_a_rejected_asset_creation_releases_its_transaction_hash(self):
        transaction_hash = distinct_hash(4010)
        proposal = make_asset_proposal(action=Proposal.TO_CREATE, draft=True, transaction_hash=transaction_hash)

        self.reject(proposal)

        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertTrue(proposal.hide)
        self.assertIsNone(proposal.transaction_hash)
        self.assertEqual(proposal.payment_check_rejected_hash, transaction_hash)

    def test_the_released_hash_can_be_staged_on_a_new_proposal(self):
        transaction_hash = distinct_hash(4020)
        rejected = make_general_proposal(action=Proposal.TO_CREATE, draft=True, transaction_hash=transaction_hash)
        self.reject(rejected)

        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE):
            response = APIClient().post(
                '/api/proposal/',
                {
                    'proposed_by': DEFAULT_PROPOSED_BY,
                    'title': 'Staged again',
                    'text': '<p>Text</p>',
                    'transaction_hash': transaction_hash,
                    'envelope_xdr': 'create-xdr',
                    'discord_username': 'tester',
                },
                format='json',
            )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Proposal.objects.get(id=response.data['id']).transaction_hash, transaction_hash)


class RearmRejectedCreationTests(TestCase):
    def rejected_creation(self, index):
        transaction_hash = distinct_hash(index)
        with patch_ice_circulating_supply():
            proposal = make_general_proposal(
                action=Proposal.NONE,
                draft=False,
                hide=True,
                transaction_hash=None,
                payment_status=Proposal.INVALID_PAYMENT,
                payment_check_rejected_hash=transaction_hash,
            )
        return proposal, transaction_hash

    def test_re_arming_a_rejected_creation_puts_its_hash_back(self):
        proposal, transaction_hash = self.rejected_creation(4100)

        call_command(
            'rearm_proposal_payment_check', proposal.id,
            action=Proposal.TO_CREATE, unhide=True, stdout=StringIO(),
        )

        proposal.refresh_from_db()
        self.assertEqual(proposal.action, Proposal.TO_CREATE)
        self.assertEqual(proposal.transaction_hash, transaction_hash)
        self.assertIsNone(proposal.payment_check_rejected_hash)

    def test_re_arming_refuses_when_the_rejected_hash_is_staged_elsewhere(self):
        proposal, transaction_hash = self.rejected_creation(4110)
        with patch_ice_circulating_supply():
            make_general_proposal(transaction_hash=transaction_hash)

        with self.assertRaises(CommandError):
            call_command(
                'rearm_proposal_payment_check', proposal.id,
                action=Proposal.TO_CREATE, unhide=True, stdout=StringIO(),
            )

        proposal.refresh_from_db()
        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertIsNone(proposal.transaction_hash)
        self.assertEqual(proposal.payment_check_rejected_hash, transaction_hash)
