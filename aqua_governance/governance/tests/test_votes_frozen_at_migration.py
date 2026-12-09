import json
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from django_quill.quill import Quill

from aqua_governance.governance.tests._factories import DEFAULT_PROPOSED_BY, QUATERNARY_ACCOUNT, TERTIARY_ACCOUNT
from aqua_governance.governance.tests._migrations import RestoresMigrationLeaf


END = datetime(2026, 12, 8, 12, 0, 0, tzinfo=datetime_timezone.utc)


class VotesFrozenAtMigrationTests(RestoresMigrationLeaf, TransactionTestCase):
    migrate_from = [('governance', '0033_proposal_separate_side_quorum')]
    migrate_to = [('governance', '0034_proposal_votes_frozen_at')]

    def setUp(self):
        super().setUp()
        self.executor = MigrationExecutor(connection)
        self.executor.migrate(self.migrate_from)
        self.apps_0033 = self.executor.loader.project_state(self.migrate_from).apps

    def _create_proposal(self, **overrides):
        fields = {
            'proposed_by': DEFAULT_PROPOSED_BY,
            'title': 'Frozen marker proposal',
            'text': Quill(json.dumps({'delta': {'ops': []}, 'html': '<p>x</p>'})),
            # The historical model has no Proposal.save(), which generates the issuers.
            'vote_for_issuer': TERTIARY_ACCOUNT,
            'vote_against_issuer': QUATERNARY_ACCOUNT,
            'action': 'NONE',
        }
        fields.update(overrides)
        return self.apps_0033.get_model('governance', 'Proposal').objects.create(**fields)

    def test_forward_marks_every_voted_proposal(self):
        closed_end = END - timedelta(days=3)
        just_closed_end = END - timedelta(minutes=10)
        closed = self._create_proposal(proposal_status='VOTED', end_at=closed_end)
        just_closed = self._create_proposal(proposal_status='VOTED', end_at=just_closed_end)
        voting = self._create_proposal(proposal_status='VOTING', end_at=END - timedelta(days=3))
        discussion = self._create_proposal(proposal_status='DISCUSSION')
        expired = self._create_proposal(proposal_status='EXPIRED')

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        proposal_model = executor.loader.project_state(self.migrate_to).apps.get_model('governance', 'Proposal')

        frozen = dict(proposal_model.objects.values_list('pk', 'votes_frozen_at'))
        self.assertEqual(frozen[closed.pk], closed_end)
        self.assertEqual(frozen[just_closed.pk], just_closed_end)
        self.assertIsNone(frozen[voting.pk])
        self.assertIsNone(frozen[discussion.pk])
        self.assertIsNone(frozen[expired.pk])
