from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.task_logic.unlock_rules import get_expected_unlock_timestamp, is_valid_vote_balance
from aqua_governance.governance.task_logic.vote_indexing import update_proposal_votes_snapshot
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
    QUATERNARY_ACCOUNT,
    SECONDARY_ACCOUNT,
    TERTIARY_ACCOUNT,
    _create_proposal,
)


INDEXING = 'aqua_governance.governance.task_logic.vote_indexing'
GOVERN_ICE = f'{settings.GOVERNANCE_ICE_ASSET_CODE}:{settings.GOVERNANCE_ICE_ASSET_ISSUER}'
GDICE = f'{settings.GDICE_ASSET_CODE}:{settings.GDICE_ASSET_ISSUER}'
AQUA = f'{settings.AQUA_ASSET_CODE}:{settings.AQUA_ASSET_ISSUER}'
MARKER_PREDICATE = {'not': {'unconditional': True}}


class VoteBalanceTestMixin:
    def setUp(self):
        self.proposal = _create_proposal(proposal_status=Proposal.VOTING)
        Proposal.objects.filter(pk=self.proposal.pk).update(end_at=timezone.now() + timedelta(days=3))
        self.proposal.refresh_from_db()
        self.unlock = get_expected_unlock_timestamp(self.proposal)
        self.choice_issuers = {
            self.proposal.vote_for_issuer,
            self.proposal.vote_against_issuer,
            self.proposal.abstain_issuer,
        }

    def voter_predicate(self, unlock=None, with_epoch=True):
        unlock = self.unlock if unlock is None else unlock
        abs_before = datetime.fromtimestamp(unlock, tz=dt_timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        predicate_not = {'abs_before': abs_before}
        if with_epoch:
            predicate_not['abs_before_epoch'] = str(unlock)
        return {'not': predicate_not}

    def balance(self, balance_id, choice_issuer, voter=DEFAULT_PROPOSED_BY, asset=GOVERN_ICE, amount='100',
                sponsor=None, extra_claimants=()):
        return {
            'id': balance_id,
            'asset': asset,
            'amount': amount,
            'sponsor': sponsor or voter,
            'last_modified_time': timezone.now().isoformat(),
            'claimants': [
                {'destination': choice_issuer, 'predicate': MARKER_PREDICATE},
                {'destination': voter, 'predicate': self.voter_predicate()},
                *extra_claimants,
            ],
            '_links': {'transactions': {'href': 'https://horizon.example/transactions{?cursor,limit,order}'}},
        }

    def is_valid(self, claimable_balance, choice_issuer=None):
        return is_valid_vote_balance(
            claimable_balance,
            choice_issuer or self.proposal.vote_for_issuer,
            self.choice_issuers,
            self.unlock,
        )


class IsValidVoteBalanceTests(VoteBalanceTestMixin, TestCase):
    def test_accepts_wallet_vote(self):
        self.assertTrue(self.is_valid(self.balance('a', self.proposal.vote_for_issuer)))

    def test_accepts_delegated_ice_vote(self):
        self.assertTrue(self.is_valid(self.balance('a', self.proposal.vote_for_issuer, asset=GDICE)))

    def test_accepts_replacement_created_by_asset_issuer(self):
        replacement = self.balance(
            'a', self.proposal.vote_for_issuer, sponsor=settings.GOVERNANCE_ICE_ASSET_ISSUER,
        )
        self.assertTrue(self.is_valid(replacement))

    def test_accepts_unlock_without_epoch_and_within_tolerance(self):
        claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
        claimable_balance['claimants'][1]['predicate'] = self.voter_predicate(self.unlock + 1, with_epoch=False)
        self.assertTrue(self.is_valid(claimable_balance))

    def test_rejects_balance_for_another_choice(self):
        claimable_balance = self.balance('a', self.proposal.vote_against_issuer)
        self.assertFalse(self.is_valid(claimable_balance, self.proposal.vote_for_issuer))

    def test_rejects_balance_naming_two_choices(self):
        for second_choice in (self.proposal.vote_against_issuer, self.proposal.abstain_issuer):
            with self.subTest(second_choice=second_choice):
                claimable_balance = self.balance(
                    'a', self.proposal.vote_for_issuer, voter=second_choice,
                )
                self.assertFalse(self.is_valid(claimable_balance))
                claimable_balance = self.balance(
                    'a', self.proposal.vote_for_issuer,
                    extra_claimants=[{'destination': second_choice, 'predicate': MARKER_PREDICATE}],
                )
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_extra_claimant(self):
        for predicate in (MARKER_PREDICATE, self.voter_predicate(), {'unconditional': True}):
            with self.subTest(predicate=predicate):
                claimable_balance = self.balance(
                    'a', self.proposal.vote_for_issuer,
                    extra_claimants=[{'destination': SECONDARY_ACCOUNT, 'predicate': predicate}],
                )
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_missing_choice_marker(self):
        claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
        claimable_balance['claimants'][0]['destination'] = SECONDARY_ACCOUNT
        self.assertFalse(self.is_valid(claimable_balance))
        claimable_balance['claimants'] = claimable_balance['claimants'][1:]
        self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_claimable_choice_marker(self):
        for predicate in ({'unconditional': True}, {}, {'not': {'abs_before': '2099-01-01T00:00:00Z'}}):
            with self.subTest(predicate=predicate):
                claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
                claimable_balance['claimants'][0]['predicate'] = predicate
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_voter_predicate_allowing_early_claim(self):
        unlock_time = self.voter_predicate()['not']
        early_claim_predicates = (
            {'unconditional': True},
            {},
            {'abs_before': unlock_time['abs_before']},
            {'not': {**unlock_time, 'rel_before': '1'}},
            {'not': {**unlock_time, 'unconditional': True}},
            {'not': unlock_time, 'unconditional': True},
            {'or': [{'not': unlock_time}, {'unconditional': True}]},
            {'and': [{'not': unlock_time}, {'unconditional': True}]},
            {'not': {'not': {'abs_before': unlock_time['abs_before']}}},
            {'not': {'abs_before_epoch': unlock_time['abs_before_epoch']}},
        )
        for predicate in early_claim_predicates:
            with self.subTest(predicate=predicate):
                claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
                claimable_balance['claimants'][1]['predicate'] = predicate
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_wrong_unlock_time(self):
        for unlock in (self.unlock - 2, self.unlock + 2, self.unlock - 3600):
            with self.subTest(unlock=unlock):
                claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
                claimable_balance['claimants'][1]['predicate'] = self.voter_predicate(unlock)
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_epoch_disagreeing_with_unlock_time(self):
        for epoch in (str(self.unlock + 2), 'inf', '1e999', 'nan', 'not-a-number'):
            with self.subTest(epoch=epoch):
                claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
                claimable_balance['claimants'][1]['predicate']['not']['abs_before_epoch'] = epoch
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_malformed_voter_predicate(self):
        for predicate in (None, 'not', [], {'not': None}, {'not': []}, {'not': {'abs_before': None}},
                          {'not': {'abs_before': '10000-01-01T00:00:00Z'}}):
            with self.subTest(predicate=predicate):
                claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
                claimable_balance['claimants'][1]['predicate'] = predicate
                self.assertFalse(self.is_valid(claimable_balance))

    def test_rejects_malformed_claimant_list(self):
        for claimants in (None, []):
            with self.subTest(claimants=claimants):
                claimable_balance = self.balance('a', self.proposal.vote_for_issuer)
                claimable_balance['claimants'] = claimants
                self.assertFalse(self.is_valid(claimable_balance))
        claimable_balance = self.balance('a', self.proposal.vote_for_issuer, voter=self.proposal.vote_for_issuer)
        self.assertFalse(self.is_valid(claimable_balance))


class VoteSnapshotSkipsInvalidBalancesTests(VoteBalanceTestMixin, TestCase):
    def server(self):
        server = Mock()
        server.operations.return_value.for_claimable_balance.return_value.order.return_value.limit.return_value.call.return_value = {  # noqa: E501
            '_embedded': {'records': [{
                'type': 'create_claimable_balance',
                'created_at': timezone.now().isoformat(),
                'amount': '100',
            }]},
        }
        return server

    def snapshot(self, for_records, against_records, abstain_records=()):
        with patch(
            f'{INDEXING}.load_all_records',
            side_effect=[list(for_records), list(against_records), list(abstain_records)],
        ):
            update_proposal_votes_snapshot(self.proposal, self.server())

    def indexed(self):
        return dict(self.proposal.logvote_set.values_list('claimable_balance_id', 'vote_choice'))

    def test_balance_naming_two_choices_is_skipped_and_honest_votes_are_indexed(self):
        two_choices = self.balance(
            'two-choices', self.proposal.vote_for_issuer, voter=TERTIARY_ACCOUNT,
            extra_claimants=[{'destination': self.proposal.vote_against_issuer, 'predicate': MARKER_PREDICATE}],
        )
        honest_for = self.balance('honest-for', self.proposal.vote_for_issuer)
        honest_against = self.balance('honest-against', self.proposal.vote_against_issuer, voter=SECONDARY_ACCOUNT)

        self.snapshot([honest_for, two_choices], [two_choices, honest_against])

        self.assertEqual(
            self.indexed(),
            {'honest-for': LogVote.VOTE_FOR, 'honest-against': LogVote.VOTE_AGAINST},
        )

    def test_balance_listed_twice_is_indexed_once(self):
        vote = self.balance('vote', self.proposal.vote_for_issuer)

        self.snapshot([vote, vote], [vote])

        self.assertEqual(self.indexed(), {'vote': LogVote.VOTE_FOR})

    def test_extra_claimant_and_early_claim_votes_are_skipped(self):
        extra_claimant = self.balance(
            'extra-claimant', self.proposal.vote_for_issuer, voter=TERTIARY_ACCOUNT,
            extra_claimants=[{'destination': SECONDARY_ACCOUNT, 'predicate': {'unconditional': True}}],
        )
        early_claim = self.balance('early-claim', self.proposal.vote_for_issuer, voter=QUATERNARY_ACCOUNT)
        early_claim['claimants'][1]['predicate'] = {'unconditional': True}
        honest = self.balance('honest', self.proposal.vote_for_issuer)

        self.snapshot([extra_claimant, early_claim, honest], [])

        self.assertEqual(self.indexed(), {'honest': LogVote.VOTE_FOR})

    def test_only_ice_votes_are_indexed(self):
        aqua_vote = self.balance('aqua', self.proposal.vote_for_issuer, voter=SECONDARY_ACCOUNT, asset=AQUA)
        ice_vote = self.balance('ice', self.proposal.vote_for_issuer)
        delegated_vote = self.balance('gdice', self.proposal.vote_for_issuer, voter=TERTIARY_ACCOUNT, asset=GDICE)

        self.snapshot([aqua_vote, ice_vote, delegated_vote], [])

        self.assertEqual(self.indexed(), {'ice': LogVote.VOTE_FOR, 'gdice': LogVote.VOTE_FOR})

    def test_rejected_ice_balance_is_logged_as_warning(self):
        rejected = self.balance(
            'rejected-ice', self.proposal.vote_for_issuer, voter=TERTIARY_ACCOUNT,
            extra_claimants=[{'destination': SECONDARY_ACCOUNT, 'predicate': {'unconditional': True}}],
        )
        foreign = self.balance(
            'foreign-asset', self.proposal.vote_for_issuer, voter=SECONDARY_ACCOUNT, asset=AQUA,
            extra_claimants=[{'destination': TERTIARY_ACCOUNT, 'predicate': {'unconditional': True}}],
        )

        with self.assertLogs(level='INFO') as logs:
            self.snapshot([rejected, foreign], [])

        rejected_records = [record for record in logs.records if 'rejected-ice' in record.getMessage()]
        self.assertEqual([record.levelname for record in rejected_records], ['WARNING'])
        self.assertFalse(any('foreign-asset' in record.getMessage() for record in logs.records))
        self.assertEqual(self.indexed(), {})
