from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.task_logic.proposal_finalization import update_proposal_final_results
from aqua_governance.governance.task_logic.vote_indexing import update_proposal_votes_snapshot
from aqua_governance.governance.tasks import task_retry_failed_onchain_executions, task_update_proposal_results
from aqua_governance.governance.tests._factories import DEFAULT_PROPOSED_BY, make_asset_proposal, make_general_proposal


TASKS = 'aqua_governance.governance.tasks'
INDEXING = 'aqua_governance.governance.task_logic.vote_indexing'
FINALIZATION = 'aqua_governance.governance.task_logic.proposal_finalization'


class FinalSnapshotRecoveryTests(TestCase):
    """A VOTED proposal whose final snapshot never ran gets it from the periodic retry task."""

    def make_voted(self, factory=make_asset_proposal, ended_ago=timedelta(minutes=20), **fields):
        proposal = factory()
        Proposal.objects.filter(pk=proposal.pk).update(
            end_at=timezone.now() - ended_ago, proposal_status=Proposal.VOTED, **fields,
        )
        proposal.refresh_from_db()
        return proposal

    def queued_final_snapshots(self):
        with patch(f'{TASKS}.task_update_proposal_results.delay') as delay:
            task_retry_failed_onchain_executions()
        return [call.args for call in delay.call_args_list]

    def run_final_snapshot(self, proposal_id, listed=()):
        with patch(f'{INDEXING}.load_all_records', side_effect=[list(listed), [], []]) as listing, patch(
            f'{TASKS}.Server',
        ), patch(
            f'{FINALIZATION}._update_ice_circulating_supply', return_value=True,
        ), patch(
            f'{FINALIZATION}._enqueue_onchain_send_task',
        ):
            task_update_proposal_results.apply(args=(proposal_id, True))
        return listing

    def test_lost_final_snapshot_is_queued_again_and_then_finalizes(self):
        proposal = self.make_voted()
        self.assertEqual(proposal.onchain_execution_status, Proposal.ONCHAIN_EXECUTION_PENDING)

        with self.assertLogs(TASKS, level='WARNING') as logs:
            queued = self.queued_final_snapshots()
        self.assertEqual(queued, [(proposal.pk, True)])
        self.assertTrue(any(str(proposal.pk) in message for message in logs.output))

        self.run_final_snapshot(proposal.pk)
        proposal.refresh_from_db()
        self.assertIsNotNone(proposal.votes_frozen_at)
        self.assertEqual(proposal.onchain_execution_status, Proposal.ONCHAIN_EXECUTION_SKIPPED)

        self.assertEqual(self.queued_final_snapshots(), [])

    def test_lost_final_snapshot_of_a_general_proposal_is_queued_again(self):
        proposal = self.make_voted(factory=make_general_proposal)

        self.assertEqual(self.queued_final_snapshots(), [(proposal.pk, True)])

    def test_lost_final_snapshot_is_queued_again_within_a_day_of_the_close(self):
        recent = self.make_voted(ended_ago=timedelta(hours=23))
        old = self.make_voted(ended_ago=timedelta(hours=25))

        with self.assertLogs(TASKS, level='ERROR') as logs:
            queued = self.queued_final_snapshots()

        self.assertEqual(queued, [(recent.pk, True)])
        self.assertEqual(len(logs.records), 1)
        self.assertIn(str(old.pk), logs.records[0].getMessage())

    def test_hidden_and_draft_proposals_are_not_queued_again(self):
        self.make_voted(hide=True)
        self.make_voted(draft=True)

        self.assertEqual(self.queued_final_snapshots(), [])

    def test_recently_closed_proposal_is_left_to_its_own_final_snapshot(self):
        self.make_voted(ended_ago=timedelta(minutes=5))

        self.assertEqual(self.queued_final_snapshots(), [])

    def test_frozen_proposal_is_not_queued_again(self):
        self.make_voted(votes_frozen_at=timezone.now() - timedelta(minutes=19))

        self.assertEqual(self.queued_final_snapshots(), [])

    def test_final_snapshot_of_a_frozen_proposal_keeps_its_votes_and_completes_the_tally(self):
        frozen_at = timezone.now() - timedelta(minutes=19)
        proposal = self.make_voted(
            factory=make_general_proposal,
            votes_frozen_at=frozen_at,
            vote_for_result=Decimal('0'),
        )
        vote = LogVote.objects.create(
            proposal=proposal, claimable_balance_id='a', key='key', vote_choice=LogVote.VOTE_FOR,
            created_at=proposal.end_at - timedelta(days=1), amount=Decimal('100'), original_amount=Decimal('100'),
            voted_amount=Decimal('100'), account_issuer=DEFAULT_PROPOSED_BY, asset_code=settings.GDICE_ASSET_CODE,
        )

        listing = self.run_final_snapshot(proposal.pk)
        listing.assert_not_called()

        with patch(f'{INDEXING}.load_all_records', side_effect=[[], [], []]) as listing:
            update_proposal_votes_snapshot(proposal, horizon_server=None, freezing_amount=True)
        listing.assert_not_called()

        vote.refresh_from_db()
        proposal.refresh_from_db()
        self.assertEqual((vote.claimed, vote.voted_amount), (False, Decimal('100')))
        self.assertEqual(proposal.votes_frozen_at, frozen_at)
        self.assertEqual(proposal.vote_for_result, Decimal('100'))

    def frozen_general(self, frozen_ago, vote_for_result):
        proposal = self.make_voted(
            factory=make_general_proposal,
            ended_ago=frozen_ago,
            votes_frozen_at=timezone.now() - frozen_ago,
            vote_for_result=vote_for_result,
        )
        LogVote.objects.create(
            proposal=proposal, claimable_balance_id='a', key='key', vote_choice=LogVote.VOTE_FOR,
            created_at=proposal.end_at - timedelta(days=1), amount=Decimal('100'), original_amount=Decimal('100'),
            voted_amount=Decimal('100'), account_issuer=DEFAULT_PROPOSED_BY, asset_code=settings.GDICE_ASSET_CODE,
        )
        return proposal

    def retry_task(self):
        with patch(f'{TASKS}.task_update_proposal_results.delay'), patch(
            f'{FINALIZATION}._update_ice_circulating_supply', return_value=True,
        ):
            task_retry_failed_onchain_executions()

    def test_frozen_general_proposal_without_saved_results_gets_them_from_the_retry_task(self):
        proposal = self.frozen_general(timedelta(minutes=20), vote_for_result=Decimal('0'))

        with patch(f'{TASKS}.logger') as task_logger:
            self.retry_task()

        proposal.refresh_from_db()
        self.assertEqual(proposal.vote_for_result, Decimal('100'))
        self.assertIn(proposal.pk, task_logger.warning.call_args.args)

    def test_frozen_general_proposal_with_saved_results_is_left_alone(self):
        self.frozen_general(timedelta(minutes=20), vote_for_result=Decimal('100'))

        with patch(f'{TASKS}.update_proposal_final_results') as finalize:
            self.retry_task()

        finalize.assert_not_called()

    def test_general_results_are_saved_only_from_15_minutes_to_a_day_after_the_freeze(self):
        for frozen_ago in (timedelta(minutes=5), timedelta(hours=25)):
            with self.subTest(frozen_ago=frozen_ago):
                proposal = self.frozen_general(frozen_ago, vote_for_result=Decimal('0'))

                self.retry_task()

                proposal.refresh_from_db()
                self.assertEqual(proposal.vote_for_result, Decimal('0'))
                LogVote.objects.filter(proposal=proposal).delete()

    def test_an_error_saving_general_results_does_not_stop_the_asset_retries(self):
        general = self.frozen_general(timedelta(minutes=20), vote_for_result=Decimal('0'))
        asset = self.make_voted(
            votes_frozen_at=timezone.now() - timedelta(minutes=19),
            onchain_execution_status=Proposal.ONCHAIN_EXECUTION_FAILED,
        )
        finalized = []

        def finalize(proposal_id):
            if proposal_id == general.pk:
                raise RuntimeError('results could not be saved')
            finalized.append(proposal_id)

        with patch(f'{TASKS}.update_proposal_final_results', side_effect=finalize), patch(
            f'{TASKS}.task_update_proposal_results.delay',
        ), self.assertLogs(TASKS, level='ERROR'):
            task_retry_failed_onchain_executions()

        self.assertEqual(finalized, [asset.pk])

    def test_finalization_without_frozen_votes_warns(self):
        proposal = self.make_voted()

        with patch(f'{FINALIZATION}._update_ice_circulating_supply', return_value=True), patch(
            f'{FINALIZATION}._enqueue_onchain_send_task',
        ) as enqueue, self.assertLogs(level='WARNING') as logs:
            update_proposal_final_results(proposal.pk)

        enqueue.assert_not_called()
        proposal.refresh_from_db()
        self.assertEqual(proposal.onchain_execution_status, Proposal.ONCHAIN_EXECUTION_PENDING)
        self.assertTrue(any(str(proposal.pk) in message for message in logs.output))
