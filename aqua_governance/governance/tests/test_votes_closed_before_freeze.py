from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from celery.exceptions import SoftTimeLimitExceeded
from requests.exceptions import ConnectionError as RequestsConnectionError

from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.parser import generate_vote_key
from aqua_governance.governance.task_logic.proposal_finalization import _sum_votes_for_proposal
from aqua_governance.governance.task_logic.unlock_rules import get_expected_unlock_timestamp
from aqua_governance.governance.task_logic.vote_indexing import update_proposal_votes_snapshot
from aqua_governance.governance.tasks import _finish_due_voting_proposals
from aqua_governance.governance.tests._factories import DEFAULT_PROPOSED_BY, make_general_proposal


INDEXING = 'aqua_governance.governance.task_logic.vote_indexing'
ICE_ISSUER = settings.GDICE_ASSET_ISSUER


class _Request:
    def __init__(self, records):
        self._records = records

    def order(self, desc=True):
        return self

    def limit(self, limit):
        return self

    def call(self):
        if isinstance(self._records, Exception):
            raise self._records
        return {'_embedded': {'records': list(self._records)}}


class _Operations:
    def __init__(self, horizon):
        self._horizon = horizon

    def for_claimable_balance(self, balance_id):
        self._horizon.balance_calls.append(balance_id)
        return _Request(self._horizon.balance_operations.get(balance_id, []))

    def for_transaction(self, transaction_hash):
        return _Request(self._horizon.transaction_operations.get(transaction_hash, []))


class _Effects:
    def __init__(self, horizon):
        self._horizon = horizon

    def for_operation(self, operation_id):
        return _Request(self._horizon.operation_effects.get(operation_id, []))


class _ClaimableBalances:
    def for_claimant(self, claimant):
        return _Request([])


class FakeHorizon:
    """Operations and effects of claimable balances, keyed as Horizon keys them.

    The balance listing itself is patched in each test.
    """

    def __init__(self):
        self.balance_operations = {}
        self.transaction_operations = {}
        self.operation_effects = {}
        self.balance_calls = []

    def claimable_balances(self):
        return _ClaimableBalances()

    def operations(self):
        return _Operations(self)

    def effects(self):
        return _Effects(self)


class VotesClosedBeforeFreezeTests(TestCase):
    """At the final snapshot a vote gone from the listing weighs 0 if its balance closed by the deadline."""

    def setUp(self):
        self.end = timezone.now() + timedelta(days=1)
        self.proposal = make_general_proposal()
        Proposal.objects.filter(pk=self.proposal.pk).update(
            start_at=self.end - timedelta(days=7), end_at=self.end, proposal_status=Proposal.VOTING,
        )
        self.proposal.refresh_from_db()
        self.horizon = FakeHorizon()
        self.operation_ids = iter(range(1000, 100000))

    def claimants(self):
        unlock = get_expected_unlock_timestamp(self.proposal)
        return [
            {'destination': self.proposal.vote_for_issuer, 'predicate': {'not': {'unconditional': True}}},
            {
                'destination': DEFAULT_PROPOSED_BY,
                'predicate': {'not': {
                    'abs_before': timezone.datetime.fromtimestamp(unlock, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'abs_before_epoch': str(unlock),
                }},
            },
        ]

    def raw_vote(self, balance_id, amount, service=False):
        return {
            'id': balance_id,
            'paging_token': balance_id,
            'asset': f'{settings.GDICE_ASSET_CODE}:{ICE_ISSUER}',
            'amount': amount,
            'sponsor': ICE_ISSUER if service else DEFAULT_PROPOSED_BY,
            'claimants': self.claimants(),
            'last_modified_time': (self.end - timedelta(hours=2)).isoformat(),
            '_links': {'transactions': {'href': 'https://horizon.example/transactions{?cursor,limit,order}'}},
        }

    def stored_vote(self, balance_id, amount):
        return LogVote.objects.create(
            proposal=self.proposal,
            claimable_balance_id=balance_id,
            key=generate_vote_key(self.raw_vote(balance_id, amount), self.proposal, LogVote.VOTE_FOR),
            created_at=self.end - timedelta(days=2),
            amount=Decimal(amount),
            original_amount=Decimal(amount),
            account_issuer=DEFAULT_PROPOSED_BY,
            asset_code=settings.GDICE_ASSET_CODE,
            vote_choice=LogVote.VOTE_FOR,
        )

    def operation(self, operation_type, at, transaction_hash, **fields):
        return {
            'id': str(next(self.operation_ids)),
            'type': operation_type,
            'created_at': at.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'transaction_hash': transaction_hash,
            'transaction_successful': True,
            **fields,
        }

    def create_operation(self, balance_id, amount, at, sponsor=DEFAULT_PROPOSED_BY):
        create = self.operation(
            'create_claimable_balance', at, f'tx-create-{balance_id}',
            sponsor=sponsor, asset=f'{settings.GDICE_ASSET_CODE}:{ICE_ISSUER}', amount=amount,
            claimants=self.claimants(),
        )
        self.horizon.balance_operations[balance_id] = [create]
        return create

    def claim(self, balance_id, at):
        self.horizon.balance_operations[balance_id].append(self.operation(
            'claim_claimable_balance', at, f'tx-claim-{balance_id}',
            balance_id=balance_id, claimant=DEFAULT_PROPOSED_BY,
        ))

    def clawback(self, balance_id, at, replacement_id=None, replacement_amount='90'):
        transaction_hash = f'tx-clawback-{balance_id}'
        clawback = self.operation(
            'clawback_claimable_balance', at, transaction_hash, source_account=ICE_ISSUER, balance_id=balance_id,
        )
        self.horizon.balance_operations[balance_id].append(clawback)
        transaction_operations = [clawback]
        if replacement_id is not None:
            create = self.create_operation(replacement_id, replacement_amount, at, sponsor=ICE_ISSUER)
            create['transaction_hash'] = transaction_hash
            transaction_operations.append(create)
            self.horizon.operation_effects[create['id']] = [
                {'type': 'claimable_balance_created', 'balance_id': replacement_id, 'amount': replacement_amount},
                {'type': 'account_debited', 'amount': replacement_amount},
            ]
        self.horizon.transaction_operations[transaction_hash] = transaction_operations

    def vote(self, balance_id, amount='100'):
        self.create_operation(balance_id, amount, self.end - timedelta(days=2))
        return self.stored_vote(balance_id, amount)

    def freeze(self, at, listed=()):
        with patch('django.utils.timezone.now', return_value=at), patch(
            f'{INDEXING}.load_all_records', side_effect=[list(listed), [], []],
        ), patch(f'{INDEXING}.find_origin_claimable_balance_id', return_value='a'):
            update_proposal_votes_snapshot(self.proposal, self.horizon, freezing_amount=True)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.votes_frozen_at, at)

    def final_for_result(self):
        Proposal.objects.filter(pk=self.proposal.pk).update(proposal_status=Proposal.VOTED)
        self.proposal.refresh_from_db()
        return _sum_votes_for_proposal(self.proposal, LogVote.VOTE_FOR)

    def weight(self, vote):
        vote.refresh_from_db()
        return vote.voted_amount

    def test_balance_closed_by_the_deadline_and_first_seen_gone_at_the_freeze_weighs_nothing(self):
        for closed_at in (self.end - timedelta(minutes=3), self.end):
            with self.subTest(closed_at=closed_at):
                LogVote.objects.all().delete()
                Proposal.objects.filter(pk=self.proposal.pk).update(votes_frozen_at=None)
                vote = self.vote('a')
                self.clawback('a', closed_at)

                self.freeze(self.end + timedelta(minutes=1))

                self.assertEqual(self.weight(vote), Decimal('0'))
                self.assertEqual(self.final_for_result(), Decimal('0'))

    def test_balance_closed_after_the_deadline_counts_with_an_on_time_and_a_late_freeze(self):
        for closed_at, frozen_at in (
            (self.end + timedelta(seconds=30), self.end + timedelta(minutes=1)),
            (self.end + timedelta(hours=2), self.end + timedelta(days=2)),
        ):
            with self.subTest(frozen_at=frozen_at):
                LogVote.objects.all().delete()
                Proposal.objects.filter(pk=self.proposal.pk).update(votes_frozen_at=None)
                vote = self.vote('a')
                self.claim('a', closed_at)

                self.freeze(frozen_at)

                self.assertIsNone(self.weight(vote))
                self.assertEqual(self.final_for_result(), Decimal('100'))

    def test_unknown_closing_time_keeps_the_vote_and_warns(self):
        for history in ([], RequestsConnectionError('Horizon unavailable')):
            with self.subTest(history=history):
                LogVote.objects.all().delete()
                Proposal.objects.filter(pk=self.proposal.pk).update(votes_frozen_at=None)
                unknown = self.vote('unknown-history')
                self.horizon.balance_operations['unknown-history'] = history
                closed = self.stored_vote('closed-in-time', '50')
                self.create_operation('closed-in-time', '50', self.end - timedelta(days=2))
                self.clawback('closed-in-time', self.end - timedelta(minutes=3))

                with self.assertLogs(level='WARNING') as logs:
                    self.freeze(self.end + timedelta(minutes=1))

                self.assertIsNone(self.weight(unknown))
                self.assertEqual(self.weight(closed), Decimal('0'))
                self.assertEqual(self.final_for_result(), Decimal('100'))
                self.assertTrue(any(
                    str(self.proposal.pk) in message and 'unknown-history' in message for message in logs.output
                ), logs.output)

    def test_listed_vote_is_not_looked_up(self):
        vote = self.vote('a')

        self.freeze(self.end + timedelta(minutes=1), [self.raw_vote('a', '100')])

        self.assertEqual(self.weight(vote), Decimal('100'))
        self.assertEqual(self.horizon.balance_calls, [])

    def test_replacement_listed_at_the_freeze_carries_the_vote_once(self):
        vote = self.vote('a')
        self.clawback('a', self.end - timedelta(minutes=3), replacement_id='b')

        self.freeze(self.end + timedelta(minutes=1), [self.raw_vote('b', '90', service=True)])

        vote.refresh_from_db()
        self.assertEqual((vote.claimable_balance_id, vote.voted_amount), ('b', Decimal('90')))
        self.assertEqual(LogVote.objects.count(), 1)
        self.assertEqual(self.final_for_result(), Decimal('90'))

    def test_predecessor_of_an_indexed_replacement_weighs_nothing(self):
        predecessor = self.vote('a')
        replacement = self.stored_vote('b', '90')
        self.clawback('a', self.end + timedelta(seconds=30), replacement_id='b')

        self.freeze(self.end + timedelta(minutes=1), [self.raw_vote('b', '90', service=True)])

        self.assertEqual(self.weight(predecessor), Decimal('0'))
        self.assertEqual(self.weight(replacement), Decimal('90'))
        self.assertEqual(self.final_for_result(), Decimal('90'))

    def test_replacement_claimed_after_the_deadline_keeps_the_vote(self):
        vote = self.vote('a')
        self.clawback('a', self.end - timedelta(minutes=3), replacement_id='b')
        self.claim('b', self.end + timedelta(hours=2))

        self.freeze(self.end + timedelta(days=2))

        self.assertIsNone(self.weight(vote))
        self.assertEqual(self.final_for_result(), Decimal('100'))

    def test_replacement_closed_by_the_deadline_takes_the_vote_with_it(self):
        vote = self.vote('a')
        self.clawback('a', self.end - timedelta(minutes=3), replacement_id='b')
        self.clawback('b', self.end - timedelta(minutes=1))

        self.freeze(self.end + timedelta(minutes=1))

        self.assertEqual(self.weight(vote), Decimal('0'))
        self.assertEqual(self.final_for_result(), Decimal('0'))

    def test_balance_created_for_other_claimants_is_not_a_replacement(self):
        vote = self.vote('a')
        self.clawback('a', self.end - timedelta(minutes=3), replacement_id='other')
        other_create = self.horizon.transaction_operations['tx-clawback-a'][1]
        other_create['claimants'] = [dict(other_create['claimants'][0]), dict(other_create['claimants'][1])]
        other_create['claimants'][1]['destination'] = ICE_ISSUER
        self.claim('other', self.end + timedelta(hours=2))

        self.freeze(self.end + timedelta(days=2))

        self.assertEqual(self.weight(vote), Decimal('0'))

    def test_unexpected_lookup_error_leaves_the_row_unchanged(self):
        odd = self.vote('odd-record')
        self.horizon.balance_operations['odd-record'] = ['not-an-operation-record']
        closed = self.vote('closed-in-time', '50')
        self.clawback('closed-in-time', self.end - timedelta(minutes=3))

        with self.assertLogs(level='WARNING') as logs:
            self.freeze(self.end + timedelta(minutes=1))

        self.assertIsNone(self.weight(odd))
        self.assertEqual(self.weight(closed), Decimal('0'))
        self.assertTrue(any('odd-record' in message for message in logs.output), logs.output)

    def test_soft_time_limit_in_a_lookup_stops_the_snapshot(self):
        vote = self.vote('a')
        self.horizon.balance_operations['a'] = SoftTimeLimitExceeded()

        with self.assertRaises(SoftTimeLimitExceeded):
            self.freeze(self.end + timedelta(minutes=1))

        self.proposal.refresh_from_db()
        self.assertIsNone(self.proposal.votes_frozen_at)
        self.assertIsNone(self.weight(vote))

    def test_lookups_stop_when_their_time_budget_is_used(self):
        votes = [self.vote(balance_id) for balance_id in ('first', 'second', 'third')]
        for vote in votes:
            self.clawback(vote.claimable_balance_id, self.end - timedelta(minutes=3))

        with patch(f'{INDEXING}.monotonic', side_effect=[0, 0, 5, 25]), self.assertLogs(level='WARNING') as logs:
            self.freeze(self.end + timedelta(minutes=1))

        self.assertEqual([self.weight(vote) for vote in votes], [Decimal('0'), Decimal('0'), None])
        self.assertEqual(self.horizon.balance_calls, ['first', 'second'])
        self.assertTrue(any('1 rows' in message for message in logs.output), logs.output)

    def test_reopened_proposal_gets_a_new_final_snapshot(self):
        self.vote('a')
        self.freeze(self.end + timedelta(minutes=1), [self.raw_vote('a', '100')])

        second_end = self.end + timedelta(days=7)
        Proposal.objects.filter(pk=self.proposal.pk).update(proposal_status=Proposal.VOTING, end_at=second_end)
        self.proposal.refresh_from_db()
        self.create_operation('b', '500', second_end - timedelta(minutes=3))

        with patch('aqua_governance.governance.tasks.task_update_proposal_results.delay') as queue_final_snapshot:
            _finish_due_voting_proposals(second_end + timedelta(minutes=1))
        queue_final_snapshot.assert_called_once_with(self.proposal.pk, True)

        self.freeze(second_end + timedelta(minutes=1), [self.raw_vote('b', '500')])

        new_vote = LogVote.objects.get(claimable_balance_id='b')
        self.assertEqual(new_vote.voted_amount, Decimal('500'))
