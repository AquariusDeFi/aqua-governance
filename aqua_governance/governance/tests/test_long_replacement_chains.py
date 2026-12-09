"""Vote balances the ICE melter has replaced many times are still indexed.

Each melt claws a vote balance back and creates a replacement with the same claimants.  The
indexer walks a replacement back only to the first balance a vote row already holds and takes
that row's date and amount, so the length of the whole chain does not matter.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.parser import generate_vote_key
from aqua_governance.governance.task_logic.unlock_rules import get_expected_unlock_timestamp
from aqua_governance.governance.task_logic.vote_indexing import update_proposal_votes_snapshot
from aqua_governance.governance.tests._factories import DEFAULT_PROPOSED_BY, SECONDARY_ACCOUNT, make_general_proposal
from aqua_governance.governance.tests.test_votes_closed_before_freeze import FakeHorizon


INDEXING = 'aqua_governance.governance.task_logic.vote_indexing'
ICE_ISSUER = settings.GDICE_ASSET_ISSUER
ICE_ASSET = f'{settings.GDICE_ASSET_CODE}:{ICE_ISSUER}'
# More replacements than the origin walk follows from one balance.
CHAIN_LENGTH = 130


class LongReplacementChainTests(TestCase):
    def setUp(self):
        self.end = timezone.now() + timedelta(days=1)
        self.proposal = make_general_proposal()
        Proposal.objects.filter(pk=self.proposal.pk).update(
            start_at=self.end - timedelta(days=7), end_at=self.end, proposal_status=Proposal.VOTING,
        )
        self.proposal.refresh_from_db()
        self.horizon = FakeHorizon()
        self.operation_ids = iter(range(1000, 100000))

    def claimants(self, owner=DEFAULT_PROPOSED_BY):
        unlock = get_expected_unlock_timestamp(self.proposal)
        return [
            {'destination': self.proposal.vote_for_issuer, 'predicate': {'not': {'unconditional': True}}},
            {
                'destination': owner,
                'predicate': {'not': {
                    'abs_before': timezone.datetime.fromtimestamp(unlock, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'abs_before_epoch': str(unlock),
                }},
            },
        ]

    def raw_vote(self, balance_id, amount, owner=DEFAULT_PROPOSED_BY, service=False):
        return {
            'id': balance_id,
            'paging_token': balance_id,
            'asset': ICE_ASSET,
            'amount': amount,
            'sponsor': ICE_ISSUER if service else owner,
            'claimants': self.claimants(owner),
            'last_modified_time': (self.end - timedelta(hours=2)).isoformat(),
            '_links': {'transactions': {'href': 'https://horizon.example/transactions{?cursor,limit,order}'}},
        }

    def operation(self, operation_type, at, transaction_hash, **fields):
        return {
            'id': str(next(self.operation_ids)),
            'type': operation_type,
            'created_at': at.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'transaction_hash': transaction_hash,
            'transaction_successful': True,
            **fields,
        }

    def create(self, balance_id, amount, at, sponsor=DEFAULT_PROPOSED_BY, transaction_hash=None):
        create = self.operation(
            'create_claimable_balance', at, transaction_hash or f'tx-create-{balance_id}',
            sponsor=sponsor, asset=ICE_ASSET, amount=amount, claimants=self.claimants(),
        )
        self.horizon.balance_operations[balance_id] = [create]
        return create

    def melt(self, balance_id, replacement_id, at):
        """The melter's transaction: claw the balance back and create its replacement."""
        transaction_hash = f'tx-melt-{balance_id}'
        clawback = self.operation(
            'clawback_claimable_balance', at, transaction_hash, source_account=ICE_ISSUER, balance_id=balance_id,
        )
        self.horizon.balance_operations[balance_id].append(clawback)
        create = self.create(replacement_id, '100', at, sponsor=ICE_ISSUER, transaction_hash=transaction_hash)
        self.horizon.transaction_operations[transaction_hash] = [clawback, create]

    def chain(self):
        """An original vote balance and ``CHAIN_LENGTH`` replacements; returns the balance ids in order."""
        balance_ids = ['origin'] + [f'melt-{index}' for index in range(1, CHAIN_LENGTH + 1)]
        self.create('origin', '100', self.end - timedelta(days=3))
        for previous_id, balance_id in zip(balance_ids, balance_ids[1:]):
            self.melt(previous_id, balance_id, self.end - timedelta(days=2))
        return balance_ids

    def stored_vote(self, balance_id):
        return LogVote.objects.create(
            proposal=self.proposal,
            claimable_balance_id=balance_id,
            key=generate_vote_key(self.raw_vote(balance_id, '100'), self.proposal, LogVote.VOTE_FOR),
            created_at=self.end - timedelta(days=3),
            amount=Decimal('100'),
            original_amount=Decimal('100'),
            account_issuer=DEFAULT_PROPOSED_BY,
            asset_code=settings.GDICE_ASSET_CODE,
            vote_choice=LogVote.VOTE_FOR,
        )

    def snapshot(self, listed, at, freezing_amount=False):
        with patch('django.utils.timezone.now', return_value=at), patch(
            f'{INDEXING}.load_all_records', side_effect=[list(listed), [], []],
        ):
            update_proposal_votes_snapshot(self.proposal, self.horizon, freezing_amount=freezing_amount)

    def test_a_replacement_at_the_end_of_a_long_chain_moves_the_stored_vote(self):
        balance_ids = self.chain()
        vote = self.stored_vote(balance_ids[-2])

        self.snapshot([self.raw_vote(balance_ids[-1], '100', service=True)], self.end - timedelta(hours=1))

        vote.refresh_from_db()
        self.assertEqual(vote.claimable_balance_id, balance_ids[-1])
        self.assertFalse(vote.claimed)
        self.assertEqual(LogVote.objects.filter(proposal=self.proposal).count(), 1)
        # One step back reaches the stored balance.
        self.assertLessEqual(self.horizon.balance_calls.count(balance_ids[-1]), 1)
        self.assertNotIn('origin', self.horizon.balance_calls)

    def test_the_final_snapshot_freezes_a_vote_at_the_end_of_a_long_chain(self):
        balance_ids = self.chain()
        vote = self.stored_vote(balance_ids[-2])
        frozen_at = self.end + timedelta(minutes=1)

        self.snapshot([self.raw_vote(balance_ids[-1], '100', service=True)], frozen_at, freezing_amount=True)

        vote.refresh_from_db()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)
        self.assertEqual(vote.claimable_balance_id, balance_ids[-1])
        self.assertIsNotNone(vote.voted_amount)

    def test_a_run_before_the_deadline_saves_the_votes_it_can_resolve(self):
        # A replacement whose chain Horizon does not show, in its own vote group.
        unresolved = self.raw_vote('unresolved', '50', owner=SECONDARY_ACCOUNT, service=True)
        self.create('new-vote', '100', self.end - timedelta(days=1))

        self.snapshot(
            [unresolved, self.raw_vote('new-vote', '100')], self.end - timedelta(hours=1),
        )

        saved = LogVote.objects.filter(proposal=self.proposal)
        self.assertEqual(list(saved.values_list('claimable_balance_id', flat=True)), ['new-vote'])
