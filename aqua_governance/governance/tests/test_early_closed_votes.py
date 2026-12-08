from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.parser import generate_vote_key
from aqua_governance.governance.task_logic.proposal_finalization import _sum_votes_for_proposal
from aqua_governance.governance.task_logic.unlock_rules import get_expected_unlock_timestamp
from aqua_governance.governance.task_logic.vote_indexing import update_proposal_votes_snapshot
from aqua_governance.governance.tasks import task_retry_failed_onchain_executions, task_update_proposal_results
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
    SECONDARY_ACCOUNT,
    make_asset_proposal,
    make_general_proposal,
)


INDEXING = 'aqua_governance.governance.task_logic.vote_indexing'


class VotesClosedBeforeDeadlineTests(TestCase):
    """A vote counts at the deadline only if its balance still existed then."""

    def setUp(self):
        self.end = timezone.now() + timedelta(days=1)
        self.before_end = self.end - timedelta(hours=2)
        self.proposal = make_general_proposal()
        Proposal.objects.filter(pk=self.proposal.pk).update(
            start_at=self.end - timedelta(days=7), end_at=self.end, proposal_status=Proposal.VOTING,
        )
        self.proposal.refresh_from_db()

    def raw_vote(self, balance_id, amount, service=False):
        unlock = get_expected_unlock_timestamp(self.proposal)
        return {
            'id': balance_id,
            'paging_token': balance_id,
            'asset': f'{settings.GDICE_ASSET_CODE}:{settings.GDICE_ASSET_ISSUER}',
            'amount': amount,
            'sponsor': SECONDARY_ACCOUNT if service else DEFAULT_PROPOSED_BY,
            'claimants': [
                {'destination': self.proposal.vote_for_issuer, 'predicate': {'not': {'unconditional': True}}},
                {
                    'destination': DEFAULT_PROPOSED_BY,
                    'predicate': {'not': {
                        'abs_before': timezone.datetime.fromtimestamp(unlock, timezone.utc).isoformat(),
                        'abs_before_epoch': str(unlock),
                    }},
                },
            ],
            'last_modified_time': self.before_end.isoformat(),
            '_links': {'transactions': {'href': 'https://example.com/transactions'}},
        }

    def stored_vote(self, balance_id, amount, **fields):
        key = generate_vote_key(self.raw_vote(balance_id, amount), self.proposal, LogVote.VOTE_FOR)
        values = {
            'proposal': self.proposal, 'claimable_balance_id': balance_id, 'key': key,
            'created_at': self.end - timedelta(days=2), 'amount': Decimal(amount),
            'original_amount': Decimal(amount), 'account_issuer': DEFAULT_PROPOSED_BY,
            'asset_code': settings.GDICE_ASSET_CODE, 'vote_choice': LogVote.VOTE_FOR,
        }
        values.update(fields)
        return LogVote.objects.create(**values)

    def horizon(self):
        server = Mock()
        create_op = {
            'type': 'create_claimable_balance',
            'created_at': (self.end - timedelta(days=2)).isoformat(),
            'amount': '100',
        }
        server.operations.return_value.for_claimable_balance.return_value.order.return_value.limit.return_value.call.return_value = {  # noqa: E501
            '_embedded': {'records': [create_op]},
        }
        return server

    def snapshot(self, at, listed, freezing=False):
        with patch('django.utils.timezone.now', return_value=at), patch(
            f'{INDEXING}.load_all_records', side_effect=[listed, [], []],
        ), patch(f'{INDEXING}.find_origin_claimable_balance_id', return_value='origin'):
            update_proposal_votes_snapshot(self.proposal, self.horizon(), freezing_amount=freezing)

    def final_for_result(self):
        Proposal.objects.filter(pk=self.proposal.pk).update(proposal_status=Proposal.VOTED)
        self.proposal.refresh_from_db()
        return _sum_votes_for_proposal(self.proposal, LogVote.VOTE_FOR)

    def test_vote_closed_before_deadline_is_not_counted(self):
        vote = self.stored_vote('a', '100')
        marked_earlier = self.stored_vote('b', '50', key='other-key', claimed=True)

        self.snapshot(self.before_end, [])
        vote.refresh_from_db()
        marked_earlier.refresh_from_db()
        self.assertEqual((vote.claimed, vote.voted_amount), (True, Decimal('0')))
        self.assertEqual((marked_earlier.claimed, marked_earlier.voted_amount), (True, Decimal('0')))

        self.snapshot(self.end + timedelta(minutes=1), [], freezing=True)
        self.assertEqual(self.final_for_result(), Decimal('0'))

    def test_vote_claimed_after_unlock_is_counted_even_when_freeze_runs_late(self):
        for runs in (
            [(timedelta(days=2), True)],
            [(timedelta(hours=3), False), (timedelta(days=2), True)],
        ):
            with self.subTest(runs=runs):
                LogVote.objects.all().delete()
                vote = self.stored_vote('a', '100')
                for delay, freezing in runs:
                    self.snapshot(self.end + delay, [], freezing=freezing)
                vote.refresh_from_db()
                self.assertEqual((vote.claimed, vote.voted_amount), (True, None))
                self.assertEqual(self.final_for_result(), Decimal('100'))

    def test_frozen_vote_claimed_after_unlock_keeps_its_weight(self):
        vote = self.stored_vote('a', '100')
        self.snapshot(self.end + timedelta(minutes=1), [self.raw_vote('a', '100')], freezing=True)
        self.snapshot(self.end + timedelta(hours=2), [])
        vote.refresh_from_db()
        self.assertEqual((vote.claimed, vote.voted_amount), (True, Decimal('100')))
        self.assertEqual(self.final_for_result(), Decimal('100'))

    def test_partially_melted_replacement_is_counted_once(self):
        vote = self.stored_vote('a', '100')
        replacement = self.raw_vote('b', '90', service=True)

        self.snapshot(self.before_end, [replacement])
        self.snapshot(self.end + timedelta(minutes=1), [replacement], freezing=True)

        vote.refresh_from_db()
        self.assertEqual(LogVote.objects.count(), 1)
        self.assertEqual((vote.claimable_balance_id, vote.claimed), ('b', False))
        self.assertEqual(vote.voted_amount, Decimal('90'))
        self.assertEqual(self.final_for_result(), Decimal('90'))

    def test_replacement_listed_with_its_predecessor_is_counted_once(self):
        vote = self.stored_vote('a', '100')
        replacement = self.raw_vote('b', '90', service=True)

        self.snapshot(self.before_end, [self.raw_vote('a', '100'), replacement])
        self.assertEqual(LogVote.objects.count(), 2)
        self.snapshot(self.before_end + timedelta(minutes=5), [replacement])
        self.snapshot(self.end + timedelta(minutes=1), [replacement], freezing=True)

        vote.refresh_from_db()
        self.assertEqual((vote.claimed, vote.voted_amount), (True, Decimal('0')))
        self.assertEqual(self.final_for_result(), Decimal('90'))

    def test_listed_again_before_deadline_has_no_frozen_weight(self):
        vote = self.stored_vote('a', '100', claimed=True, voted_amount=Decimal('0'))
        self.snapshot(self.before_end, [self.raw_vote('a', '100')])
        vote.refresh_from_db()
        self.assertEqual((vote.claimed, vote.voted_amount), (False, None))

    def test_freeze_marks_results_final(self):
        self.assertIsNone(self.proposal.votes_frozen_at)
        self.snapshot(self.before_end, [])
        self.proposal.refresh_from_db()
        self.assertIsNone(self.proposal.votes_frozen_at)

        frozen_at = self.end + timedelta(minutes=1)
        self.snapshot(frozen_at, [], freezing=True)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, frozen_at)


class OnchainActionWaitsForFreezeTests(TestCase):
    def setUp(self):
        self.proposal = make_asset_proposal()
        Proposal.objects.filter(pk=self.proposal.pk).update(
            end_at=timezone.now() - timedelta(minutes=1), proposal_status=Proposal.VOTED,
        )
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.onchain_execution_status, Proposal.ONCHAIN_EXECUTION_PENDING)

    def update_results(self, freezing):
        with patch(f'{INDEXING}.load_all_records', side_effect=[[], [], []]), patch(
            'aqua_governance.governance.tasks.Server',
        ), patch(
            'aqua_governance.governance.task_logic.proposal_finalization._update_ice_circulating_supply',
            return_value=True,
        ), patch(
            'aqua_governance.governance.task_logic.proposal_finalization._enqueue_onchain_send_task',
        ) as enqueue:
            task_update_proposal_results.apply(args=(self.proposal.pk, freezing))
        self.proposal.refresh_from_db()
        enqueue.assert_not_called()

    def test_periodic_update_running_after_close_does_not_decide_the_outcome(self):
        self.update_results(freezing=False)
        self.assertEqual(self.proposal.onchain_execution_status, Proposal.ONCHAIN_EXECUTION_PENDING)

        self.update_results(freezing=True)
        self.assertEqual(self.proposal.onchain_execution_status, Proposal.ONCHAIN_EXECUTION_SKIPPED)

    def test_retry_does_not_finalize_before_the_final_snapshot(self):
        proposal = self.proposal

        with patch('aqua_governance.governance.tasks.update_proposal_final_results') as finalize:
            task_retry_failed_onchain_executions()
        finalize.assert_not_called()

        with patch(f'{INDEXING}.load_all_records', side_effect=[[], [], []]):
            update_proposal_votes_snapshot(proposal, Mock(), freezing_amount=True)
        with patch('aqua_governance.governance.tasks.update_proposal_final_results') as finalize:
            task_retry_failed_onchain_executions()
        finalize.assert_called_once_with(proposal.pk)
