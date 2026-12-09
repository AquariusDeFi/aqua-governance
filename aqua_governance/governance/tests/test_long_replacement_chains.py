"""Vote balances the ICE melter has replaced many times are still indexed.

Each melt claws a vote balance back and creates a replacement with the same claimants.  The
indexer walks a replacement back only to the first balance a vote row already holds and takes
that row's date and amount, so the length of the whole chain does not matter.

A balance is a replacement only when the operation just before its create, in the same
transaction, claws back a balance of the same asset for the same claimant destinations.  Any
other balance starts its chain and is dated by its own create, whoever sponsored it.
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
from aqua_governance.governance.task_logic.vote_indexing import IncompleteVoteSnapshot, update_proposal_votes_snapshot
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
    SECONDARY_ACCOUNT,
    TERTIARY_ACCOUNT,
    make_general_proposal,
)
from aqua_governance.governance.tests.test_votes_closed_before_freeze import FakeHorizon, _Operations


INDEXING = 'aqua_governance.governance.task_logic.vote_indexing'
ICE_ISSUER = settings.GDICE_ASSET_ISSUER
ICE_ASSET = f'{settings.GDICE_ASSET_CODE}:{ICE_ISSUER}'
# More replacements than the origin walk follows from one balance.
CHAIN_LENGTH = 130
# An asset any account can issue with clawback enabled.
OTHER_ASSET = f'OTHER:{TERTIARY_ACCOUNT}'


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

    def sponsored_by_another_account(self, balance_id, at, owner=DEFAULT_PROPOSED_BY):
        """A vote balance created and sponsored by an account that is not one of its claimants."""
        create = self.create(balance_id, '1', at, sponsor=TERTIARY_ACCOUNT)
        self.horizon.transaction_operations[create['transaction_hash']] = [create]
        raw = self.raw_vote(balance_id, '1', owner=owner)
        raw['sponsor'] = TERTIARY_ACCOUNT
        return raw

    def saved_votes(self):
        return {
            vote.claimable_balance_id: vote
            for vote in LogVote.objects.filter(proposal=self.proposal)
        }

    def test_a_balance_another_account_sponsored_is_a_vote_dated_by_its_own_creation(self):
        created_at = self.end - timedelta(days=1)
        other = self.sponsored_by_another_account('other', created_at, owner=SECONDARY_ACCOUNT)
        frozen_at = self.end + timedelta(minutes=1)

        self.snapshot([other], frozen_at, freezing_amount=True)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)
        vote = self.saved_votes()['other']
        self.assertEqual(vote.account_issuer, SECONDARY_ACCOUNT)
        self.assertEqual(vote.created_at, created_at.replace(microsecond=0))
        self.assertEqual(vote.voted_amount, Decimal('1'))

    def test_a_balance_another_account_sponsored_after_the_deadline_is_not_counted(self):
        self.create('own-vote', '100', self.end - timedelta(days=3))
        late = self.sponsored_by_another_account('late', self.end + timedelta(seconds=1))
        frozen_at = self.end + timedelta(minutes=1)

        self.snapshot([self.raw_vote('own-vote', '100'), late], frozen_at, freezing_amount=True)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)
        self.assertEqual(set(self.saved_votes()), {'own-vote'})

    def test_a_balance_another_account_sponsored_does_not_hold_the_voters_own_votes(self):
        self.create('own-vote', '100', self.end - timedelta(days=3))
        # Same voter, asset, choice and unlock time: the same vote group as the voter's own vote.
        other = self.sponsored_by_another_account('other', self.end - timedelta(days=1))

        self.snapshot([self.raw_vote('own-vote', '100'), other], self.end - timedelta(hours=1))

        self.assertEqual(set(self.saved_votes()), {'own-vote', 'other'})

    def test_a_balance_another_account_sponsored_is_not_taken_for_a_replacement_of_a_stored_vote(self):
        # The stored vote's balance is gone from the listing; the other balance is not its replacement.
        stored = self.stored_vote('own-vote')
        other = self.sponsored_by_another_account('other', self.end - timedelta(days=1))

        self.snapshot([other], self.end + timedelta(minutes=1), freezing_amount=True)

        stored.refresh_from_db()
        self.assertEqual(stored.claimable_balance_id, 'own-vote')
        self.assertEqual(stored.amount, Decimal('100'))
        self.assertEqual(set(self.saved_votes()), {'own-vote', 'other'})
        self.assertEqual(self.saved_votes()['other'].original_amount, Decimal('1'))

    def test_a_replacement_of_a_balance_another_account_sponsored_keeps_its_date(self):
        created_at = self.end - timedelta(days=3)
        self.sponsored_by_another_account('other', created_at)
        self.melt('other', 'melted', self.end - timedelta(days=2))
        frozen_at = self.end + timedelta(minutes=1)

        self.snapshot([self.raw_vote('melted', '100', service=True)], frozen_at, freezing_amount=True)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)
        vote = self.saved_votes()['melted']
        self.assertEqual(vote.created_at, created_at.replace(microsecond=0))
        self.assertEqual(vote.original_amount, Decimal('1'))

    def test_a_replacement_whose_transaction_horizon_does_not_show_still_holds_the_final_snapshot(self):
        self.create('origin', '100', self.end - timedelta(days=3))
        self.melt('origin', 'melted', self.end - timedelta(days=2))
        del self.horizon.transaction_operations['tx-melt-origin']

        with self.assertRaises(IncompleteVoteSnapshot):
            self.snapshot(
                [self.raw_vote('melted', '100', service=True)], self.end + timedelta(minutes=1), freezing_amount=True,
            )

    def created_after_a_clawback(self, balance_id, at, clawed_back_id, between=()):
        """A balance created by another account in a transaction that first claws ``clawed_back_id`` back.

        ``between`` lists the types of operations placed between the clawback and the create.
        """
        transaction_hash = f'tx-{balance_id}'
        clawback = self.operation(
            'clawback_claimable_balance', at, transaction_hash,
            source_account=TERTIARY_ACCOUNT, balance_id=clawed_back_id,
        )
        self.horizon.balance_operations[clawed_back_id].append(clawback)
        others = [self.operation(operation_type, at, transaction_hash) for operation_type in between]
        create = self.create(balance_id, '1', at, sponsor=TERTIARY_ACCOUNT, transaction_hash=transaction_hash)
        self.horizon.transaction_operations[transaction_hash] = [clawback, *others, create]
        raw = self.raw_vote(balance_id, '1')
        raw['sponsor'] = TERTIARY_ACCOUNT
        return raw

    def balance(self, balance_id, at, asset=OTHER_ASSET, claimants=None, sponsor=DEFAULT_PROPOSED_BY):
        """A balance created on its own, by default of another asset for the vote's claimants."""
        create = self.operation(
            'create_claimable_balance', at, f'tx-create-{balance_id}',
            sponsor=sponsor, asset=asset, amount='999999', claimants=claimants or self.claimants(),
        )
        self.horizon.balance_operations[balance_id] = [create]
        self.horizon.transaction_operations[create['transaction_hash']] = [create]

    def test_a_clawback_of_another_asset_does_not_date_the_balance_created_after_it(self):
        created_at = self.end - timedelta(days=1)
        frozen_at = self.end + timedelta(minutes=1)
        for sponsor in [DEFAULT_PROPOSED_BY, TERTIARY_ACCOUNT]:
            with self.subTest(clawed_back_balance_sponsor=sponsor):
                LogVote.objects.all().delete()
                Proposal.objects.filter(pk=self.proposal.pk).update(votes_frozen_at=None)
                self.proposal.refresh_from_db()
                self.balance(f'other-asset-{sponsor}', self.end - timedelta(days=5), sponsor=sponsor)
                raw = self.created_after_a_clawback(f'vote-{sponsor}', created_at, f'other-asset-{sponsor}')

                self.snapshot([raw], frozen_at, freezing_amount=True)

                vote = self.saved_votes()[f'vote-{sponsor}']
                self.assertEqual(vote.created_at, created_at.replace(microsecond=0))
                self.assertEqual(vote.original_amount, Decimal('1'))
                self.assertEqual(vote.voted_amount, Decimal('1'))

    def test_a_balance_created_after_the_deadline_behind_a_clawback_of_another_asset_is_not_counted(self):
        self.create('own-vote', '100', self.end - timedelta(days=3))
        self.balance('other-asset', self.end - timedelta(days=5))
        late = self.created_after_a_clawback('late', self.end + timedelta(seconds=30), 'other-asset')
        frozen_at = self.end + timedelta(minutes=1)

        self.snapshot([self.raw_vote('own-vote', '100'), late], frozen_at, freezing_amount=True)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)
        self.assertEqual(set(self.saved_votes()), {'own-vote'})

    def test_a_clawback_of_a_balance_with_other_claimants_does_not_date_the_balance_created_after_it(self):
        created_at = self.end - timedelta(days=1)
        self.balance(
            'other-claimants', self.end - timedelta(days=5),
            asset=ICE_ASSET, claimants=self.claimants(SECONDARY_ACCOUNT),
        )
        raw = self.created_after_a_clawback('vote', created_at, 'other-claimants')

        self.snapshot([raw], self.end + timedelta(minutes=1), freezing_amount=True)

        vote = self.saved_votes()['vote']
        self.assertEqual(vote.created_at, created_at.replace(microsecond=0))
        self.assertEqual(vote.original_amount, Decimal('1'))

    def test_a_long_chain_of_clawbacks_of_another_asset_does_not_hold_the_final_snapshot(self):
        # Each balance of the other asset is clawed back and re-created, more times than the walk follows.
        self.balance('other-0', self.end - timedelta(days=5), sponsor=TERTIARY_ACCOUNT)
        for index in range(1, CHAIN_LENGTH + 1):
            transaction_hash = f'tx-other-{index}'
            clawback = self.operation(
                'clawback_claimable_balance', self.end - timedelta(days=4), transaction_hash,
                balance_id=f'other-{index - 1}',
            )
            self.horizon.balance_operations[f'other-{index - 1}'].append(clawback)
            create = self.operation(
                'create_claimable_balance', self.end - timedelta(days=4), transaction_hash,
                sponsor=TERTIARY_ACCOUNT, asset=OTHER_ASSET, amount='1', claimants=self.claimants(),
            )
            self.horizon.balance_operations[f'other-{index}'] = [create]
            self.horizon.transaction_operations[transaction_hash] = [clawback, create]
        created_at = self.end - timedelta(days=3)
        raw = self.created_after_a_clawback('vote', created_at, f'other-{CHAIN_LENGTH}')
        self.create('own-vote', '100', self.end - timedelta(days=3))
        frozen_at = self.end + timedelta(minutes=1)

        self.snapshot([self.raw_vote('own-vote', '100'), raw], frozen_at, freezing_amount=True)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)
        self.assertEqual(set(self.saved_votes()), {'own-vote', 'vote'})
        self.assertEqual(self.saved_votes()['vote'].created_at, created_at.replace(microsecond=0))

    def test_a_balance_whose_create_does_not_directly_follow_the_clawback_is_its_own_origin(self):
        created_at = self.end - timedelta(days=1)
        for operation_type in ['begin_sponsoring_future_reserves', 'set_trust_line_flags']:
            with self.subTest(between=operation_type):
                LogVote.objects.all().delete()
                Proposal.objects.filter(pk=self.proposal.pk).update(votes_frozen_at=None)
                self.proposal.refresh_from_db()
                self.create(f'earlier-{operation_type}', '100', self.end - timedelta(days=5))
                raw = self.created_after_a_clawback(
                    f'vote-{operation_type}', created_at, f'earlier-{operation_type}', between=[operation_type],
                )

                self.snapshot([raw], self.end + timedelta(minutes=1), freezing_amount=True)

                vote = self.saved_votes()[f'vote-{operation_type}']
                self.assertEqual(vote.created_at, created_at.replace(microsecond=0))
                self.assertEqual(vote.original_amount, Decimal('1'))

    def test_a_balance_whose_transaction_horizon_fails_to_return_is_not_a_vote_of_its_own(self):
        self.create('own-vote', '100', self.end - timedelta(days=3))
        other = self.sponsored_by_another_account('other', self.end - timedelta(days=1))
        listed = [self.raw_vote('own-vote', '100'), other]

        with patch.object(_Operations, 'for_transaction', side_effect=ConnectionError('Horizon unavailable')):
            self.snapshot(listed, self.end - timedelta(hours=1))
            self.assertNotIn('other', self.saved_votes())

            with self.assertRaises(IncompleteVoteSnapshot):
                self.snapshot(listed, self.end + timedelta(minutes=1), freezing_amount=True)
        self.assertNotIn('other', self.saved_votes())
