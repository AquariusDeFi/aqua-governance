from datetime import datetime, timezone

from django.test import TestCase

from stellar_sdk import Keypair

from aqua_governance.governance.dao.content import content_hash, export_proposals
from aqua_governance.governance.tests._factories import _quill_text, make_general_proposal


class ContractGovernanceTests(TestCase):
    def test_discussion_export_commits_current_title_and_html(self):
        creator = Keypair.from_raw_ed25519_seed(bytes(32)).public_key
        proposal = make_general_proposal(proposed_by=creator, title='AQUA', text=_quill_text('<p>Vote</p>'))
        rows = list(export_proposals(datetime(2026, 12, 3, tzinfo=timezone.utc), 'cutover'))
        digest = content_hash(creator, 'GENERAL', 'AQUA', '<p>Vote</p>')
        self.assertEqual(digest, '51aa97e426d5370c3347495563ffc4da7f0d035de53caad51f06240521d7d4d9')
        self.assertEqual(
            rows,
            [
                {
                    'legacy_id': proposal.pk,
                    'creator': creator,
                    'proposal_type': 0,
                    'content_hash': digest,
                    'content_version': 1,
                    'actions': [],
                    'voting_starts': None,
                },
            ],
        )

    def test_split_revote_and_unvote_leave_other_voter_intact(self):
        from stellar_sdk import Address

        from aqua_governance.governance.dao.ledger import Operation
        from aqua_governance.governance.dao.projection import project
        from aqua_governance.governance.models import DaoBallot, DaoProposal

        one = Address(Keypair.from_raw_ed25519_seed(bytes(32)).public_key)
        two = Address(Keypair.from_raw_ed25519_seed(bytes([1]) * 32).public_key)
        proposal = make_general_proposal()
        row = DaoProposal.objects.create(contract_id=0, proposal=proposal, content_version=1, status=1)
        for voter, amounts in ((one, [2, 1, 3, 5, 1]), (two, [5, 3, 1, 8, 1]), (one, [3, 1, 1, 5, 0])):
            project(Operation('a' * 64, [], [(['voted', 0], [voter, *amounts])]), 18, 123)
        self.assertEqual(
            list(
                row.ballots.order_by('voter').values_list(
                    'votes_for',
                    'votes_against',
                    'votes_abstain',
                    'base',
                    'added',
                ),
            ),
            [(3, 1, 1, 5, 0), (5, 3, 1, 8, 1)],
        )
        page = self.client.get('/api/votes-for-proposal/', {
            'proposal_id': proposal.pk, 'owner_public_key': two.address, 'ordering': '-amount',
        })
        self.assertEqual(page.json()['count'], 1)
        self.assertEqual(page.json()['results'][0]['votes_for'], '5')
        project(Operation('b' * 64, [], [(['voted', 0], [one, 0, 0, 0, 0, 0])]), 19, 124)
        self.assertEqual(DaoBallot.objects.get().voter, two.address)

    def test_cutoff_accepts_metadata_without_promoting_unsigned_proposal(self):
        from django.test import override_settings

        from aqua_governance.governance.models import DaoContent, Proposal

        account = Keypair.from_raw_ed25519_seed(bytes(32)).public_key
        with override_settings(DAO_VOTING_ENABLED=True):
            result = self.client.post(
                '/api/proposal/', {'title': 'AQUA', 'text': '<p>Vote</p>', 'proposed_by': account},
            )
            self.assertEqual(result.status_code, 200)
            self.assertTrue(DaoContent.objects.filter(digest=result.json()['content_hash']).exists())
        self.assertFalse(Proposal.objects.exists())

    def test_reserved_monday_and_following_week(self):
        from datetime import timedelta

        from django.test import override_settings

        from aqua_governance.governance.proposal_queue import is_within_booking_horizon

        today = datetime(2026, 12, 3, tzinfo=timezone.utc)
        blocked = datetime(2026, 12, 7, tzinfo=timezone.utc)
        week = timedelta(days=7)
        with override_settings(DAO_RELEASE_WEEK='2026-12-07'):
            self.assertFalse(is_within_booking_horizon(blocked, blocked + week - timedelta(seconds=1), now=today))
            self.assertTrue(
                is_within_booking_horizon(blocked + week, blocked + 2 * week - timedelta(seconds=1), now=today),
            )

    def test_retention_gap_uses_full_history_with_owned_next_sequence(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from django.test import override_settings

        from aqua_governance.governance.dao import indexer

        archive = Mock()
        online = Mock()
        online.get_health.return_value = SimpleNamespace(oldest_ledger=101, latest_ledger=110)
        archive.get_ledgers.return_value.ledgers = [SimpleNamespace(sequence=90)]
        with (
            override_settings(
                DAO_CONTRACT_ID='contract',
                DAO_DEPLOYMENT_LEDGER=90,
                SOROBAN_RPC_URL='live',
                DAO_ARCHIVE_RPC_URL='archive',
                DAO_LEDGER_BATCH_SIZE=3,
            ),
            patch.object(
                indexer,
                'checked_rpc',
                side_effect=[online, archive],
            ),
            patch.object(indexer, 'apply', return_value=True),
        ):
            self.assertEqual(indexer.sync(), 1)
            archive.get_ledgers.assert_called_once_with(start_ledger=90, limit=3)
            online.get_ledgers.assert_not_called()

    def test_failed_ledger_projection_rolls_back_cursor_and_all_rows(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from django.test import override_settings

        from aqua_governance.governance.dao import indexer
        from aqua_governance.governance.models import DaoContent

        def failing(*args):
            DaoContent.objects.create(digest='b' * 64, title='x', html='y')
            raise ValueError('bad projection')

        with (
            override_settings(DAO_CONTRACT_ID='contract', DAO_DEPLOYMENT_LEDGER=3),
            patch.object(
                indexer,
                'decode',
                return_value=(None, 'f' * 64, 15),
            ),
            patch.object(indexer, 'operations', return_value=[object()]),
            patch.object(indexer, 'project', side_effect=failing),
        ):
            with self.assertRaisesRegex(ValueError, 'bad projection'):
                indexer.apply(SimpleNamespace(sequence=3, hash='a' * 64), 5)
            self.assertEqual(indexer.cursor().ledger, 2)
            self.assertFalse(DaoContent.objects.exists())

    def test_finalized_events_match_separate_side_reference_cases(self):
        from decimal import Decimal

        from aqua_governance.governance.dao.ledger import Operation
        from aqua_governance.governance.dao.projection import project
        from aqua_governance.governance.models import DaoProposal
        from aqua_governance.governance.proposal_outcome import compute_outcome

        row = DaoProposal.objects.create(contract_id=0, proposal=make_general_proposal(), content_version=1, status=3)
        cases = [
            ('9', '1', '0.1', 'NoQuorum'), ('9.1', '9', '0', 'NoQuorum'), ('10', '9', '0', 'Passed'),
            ('5', '4', '6', 'Passed'), ('3', '5', '6', 'Rejected'), ('6', '6', '4', 'Rejected'),
            ('0', '0', '10', 'Rejected'),
        ]
        for votes_for, against, abstain, event in cases:
            with self.subTest(votes_for=votes_for, against=against, abstain=abstain):
                project(Operation('a' * 64, [], [(['proposal_finalized', 0], [[event]])]), 19, 124)
                expected = compute_outcome(Decimal(votes_for), Decimal(against), Decimal(abstain), 100, 10, True)
                row.refresh_from_db()
                self.assertEqual(row.outcome, expected.value)
