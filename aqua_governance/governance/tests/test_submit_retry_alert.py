"""The operator alert for a paid submit that cannot be applied yet goes out once per reason.

A confirmed submit payment whose slot is taken, or whose window no longer fits, stays
staged and is checked again on every pass of the payment sweep.  The rule pinned here: the
first pass that finds a reason alerts; a later pass that finds the same reason sends no
alert; a different reason - another proposal holding the slot, or another outcome -
alerts again; and a new attempt, a promotion or a re-arm starts over, so the next reason
found alerts.  What the check returns, and what ``/check_payment/`` answers, is the
same on a silent pass as on an alerting one.
"""
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from rest_framework.test import APIClient

from aqua_governance.governance import proposal_transactions, tasks
from aqua_governance.governance.models import Proposal, ProposalQueueSlot
from aqua_governance.governance.serializers_v2 import SubmitSerializer
from aqua_governance.governance.tests._factories import make_asset_proposal_raw, patch_ice_circulating_supply
from aqua_governance.governance.tests._promotions import ALERT, VERIFY_PAYMENT, verifies


UTC = datetime_timezone.utc

# A Monday-to-Sunday queue slot, and the slot after it.
START_AT = datetime(2026, 7, 13, 0, 0, 0, tzinfo=UTC)
END_AT = datetime(2026, 7, 19, 23, 59, 59, tzinfo=UTC)
NEXT_START_AT = START_AT + timedelta(weeks=1)
NEXT_END_AT = END_AT + timedelta(weeks=1)

BEFORE_THE_SLOT = START_AT - timedelta(days=3)
INSIDE_THE_SLOT = START_AT + timedelta(days=1)
AFTER_THE_SLOT = END_AT + timedelta(days=1)


@patch(VERIFY_PAYMENT, side_effect=verifies())
@patch('aqua_governance.governance.proposal_transactions.timezone.now', return_value=BEFORE_THE_SLOT)
class SubmitRetryAlertTests(TestCase):
    def setUp(self):
        super().setUp()
        self.ice_supply_patcher = patch_ice_circulating_supply()
        self.ice_supply_patcher.start()
        self.addCleanup(self.ice_supply_patcher.stop)
        self.hash_index = 0

    def _hash(self):
        self.hash_index += 1
        return '{0:064x}'.format(self.hash_index)

    def _proposal(self, **overrides):
        values = {
            'proposal_type': Proposal.PROPOSAL_TYPE_GENERAL,
            'proposal_status': Proposal.DISCUSSION,
            'draft': False,
            'action': Proposal.NONE,
            'transaction_hash': self._hash(),
        }
        values.update(overrides)
        return make_asset_proposal_raw(**values)

    def _holder(self, start_at=START_AT, end_at=END_AT):
        """A queued proposal that holds the slot."""
        holder = self._proposal(proposal_status=Proposal.QUEUED, start_at=start_at, end_at=end_at)
        ProposalQueueSlot.objects.create(proposal=holder, start_at=start_at, end_at=end_at)
        return holder

    def _release(self, holder):
        ProposalQueueSlot.objects.filter(proposal=holder).delete()
        Proposal.objects.filter(id=holder.id).update(proposal_status=Proposal.VOTED)

    def _staged_submit(self):
        return self._proposal(
            action=Proposal.TO_SUBMIT,
            new_start_at=START_AT,
            new_end_at=END_AT,
            new_envelope_xdr='submit-xdr',
            new_transaction_hash=self._hash(),
        )

    def _pass(self, proposal):
        """One check of the row, as the sweep makes it: the outcome and whether it alerted."""
        with patch(ALERT) as alert:
            result = proposal_transactions.check_transaction(Proposal.objects.get(id=proposal.id))
        return result, alert.call_count

    def _check_payment(self, proposal):
        with patch(ALERT) as alert:
            response = APIClient().post(f'/api/proposal/{proposal.id}/check_payment/', {}, format='json')
        return response, alert.call_count

    # -- one reason, found again and again -------------------------------

    def test_the_first_pass_that_finds_the_slot_taken_alerts_and_later_passes_do_not(self, _now, _verify):
        holder = self._holder()
        proposal = self._staged_submit()

        first, first_alerts = self._pass(proposal)
        second, second_alerts = self._pass(proposal)
        third, third_alerts = self._pass(proposal)

        self.assertEqual(first['outcome'], 'slot_conflict')
        self.assertEqual(first['conflict']['proposal'], holder.id)
        self.assertEqual((first_alerts, second_alerts, third_alerts), (1, 0, 0))
        self.assertEqual(second, first)
        self.assertEqual(third, first)

    def test_the_sweep_alerts_on_a_taken_slot_on_its_first_run_only(self, _now, _verify):
        self._holder()
        proposal = self._staged_submit()

        with patch(ALERT) as alert:
            tasks.task_check_pending_proposal_payments()
            tasks.task_check_pending_proposal_payments()
            tasks.task_check_pending_proposal_payments()

        self.assertEqual(alert.call_count, 1)
        proposal.refresh_from_db()
        self.assertEqual(proposal.action, Proposal.TO_SUBMIT)
        self.assertEqual(proposal.payment_status, Proposal.FINE)

    def test_check_payment_answers_the_same_conflict_on_a_silent_pass(self, _now, _verify):
        holder = self._holder()
        proposal = self._staged_submit()

        alerting, alerting_alerts = self._check_payment(proposal)
        silent, silent_alerts = self._check_payment(proposal)

        self.assertEqual((alerting_alerts, silent_alerts), (1, 0))
        self.assertEqual(alerting.status_code, 409)
        self.assertEqual(silent.status_code, 409)
        self.assertEqual(alerting.json()['code'], 'proposal_queue_slot_conflict')
        self.assertEqual(alerting.json()['conflict']['proposal'], holder.id)
        self.assertEqual(silent.json(), alerting.json())

    def test_check_payment_answers_the_same_short_window_on_a_silent_pass(self, now, _verify):
        now.return_value = INSIDE_THE_SLOT
        proposal = self._staged_submit()

        alerting, alerting_alerts = self._check_payment(proposal)
        silent, silent_alerts = self._check_payment(proposal)

        self.assertEqual((alerting_alerts, silent_alerts), (1, 0))
        self.assertEqual(alerting.status_code, 409)
        self.assertEqual(alerting.json()['code'], 'proposal_voting_window_too_short')
        self.assertEqual(silent.status_code, 409)
        self.assertEqual(silent.json(), alerting.json())

    # -- a different reason ----------------------------------------------

    def test_another_proposal_taking_the_slot_alerts_again(self, _now, _verify):
        first_holder = self._holder()
        proposal = self._staged_submit()
        _, first_alerts = self._pass(proposal)

        self._release(first_holder)
        second_holder = self._holder()
        result, second_alerts = self._pass(proposal)
        _, third_alerts = self._pass(proposal)

        self.assertEqual(result['conflict']['proposal'], second_holder.id)
        self.assertEqual((first_alerts, second_alerts, third_alerts), (1, 1, 0))

    def test_each_new_outcome_alerts_once(self, now, _verify):
        self._holder()
        proposal = self._staged_submit()
        outcomes = []
        alerts = []
        for moment in (BEFORE_THE_SLOT, BEFORE_THE_SLOT, INSIDE_THE_SLOT, INSIDE_THE_SLOT,
                       AFTER_THE_SLOT, AFTER_THE_SLOT):
            now.return_value = moment
            result, alert_count = self._pass(proposal)
            outcomes.append(result['outcome'])
            alerts.append(alert_count)

        self.assertEqual(outcomes, [
            'slot_conflict', 'slot_conflict',
            'voting_window_too_short', 'voting_window_too_short',
            'invalid_submit_window', 'invalid_submit_window',
        ])
        self.assertEqual(alerts, [1, 0, 1, 0, 1, 0])

    def test_the_alerted_reason_is_readable_on_the_row(self, now, _verify):
        holder = self._holder()
        proposal = self._staged_submit()
        recorded = []
        for moment in (BEFORE_THE_SLOT, INSIDE_THE_SLOT, AFTER_THE_SLOT):
            now.return_value = moment
            self._pass(proposal)
            proposal.refresh_from_db()
            recorded.append(proposal.payment_retry_alerted)

        self.assertEqual(recorded, [
            'slot_conflict:{0}'.format(holder.id),
            'voting_window_too_short',
            'invalid_submit_window',
        ])

    def test_a_pass_stopped_by_an_asset_conflict_does_not_alert_on_the_slot_conflict_again(self, _now, _verify):
        self._holder()
        proposal = self._staged_submit()
        _, first_alerts = self._pass(proposal)

        with patch.multiple(
            proposal_transactions,
            find_active_asset_proposal_conflict=MagicMock(return_value=MagicMock()),
            serialize_asset_proposal_conflict=MagicMock(return_value={}),
        ):
            asset_result, asset_alerts = self._pass(proposal)
        slot_result, slot_alerts = self._pass(proposal)

        self.assertEqual(asset_result['outcome'], 'asset_proposal_conflict')
        self.assertEqual(slot_result['outcome'], 'slot_conflict')
        self.assertEqual((first_alerts, asset_alerts, slot_alerts), (1, 0, 0))

    # -- a new start -----------------------------------------------------

    @patch('aqua_governance.governance.serializers_v2.inspect_envelope', return_value=Proposal.FINE)
    def test_staging_a_new_attempt_alerts_on_the_next_conflict(self, _inspect, _now, _verify):
        self._holder()
        proposal = self._staged_submit()
        _, first_alerts = self._pass(proposal)

        serializer = SubmitSerializer(
            Proposal.objects.get(id=proposal.id),
            data={
                'start_at': NEXT_START_AT,
                'end_at': NEXT_END_AT,
                'new_envelope_xdr': 'submit-xdr-2',
                'new_transaction_hash': self._hash(),
            },
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        proposal.refresh_from_db()
        self.assertIsNone(proposal.payment_retry_alerted)

        self._holder(start_at=NEXT_START_AT, end_at=NEXT_END_AT)
        result, second_alerts = self._pass(proposal)

        self.assertEqual(result['outcome'], 'slot_conflict')
        self.assertEqual((first_alerts, second_alerts), (1, 1))

    def test_a_promotion_clears_the_alerted_reason(self, _now, _verify):
        holder = self._holder()
        proposal = self._staged_submit()
        self._pass(proposal)

        self._release(holder)
        result, alerts = self._pass(proposal)

        proposal.refresh_from_db()
        self.assertEqual(result['outcome'], 'booked')
        self.assertEqual(alerts, 0)
        self.assertEqual(proposal.proposal_status, Proposal.QUEUED)
        self.assertIsNone(proposal.payment_retry_alerted)

    def test_a_rearm_alerts_on_the_next_conflict(self, _now, _verify):
        self._holder()
        proposal = self._staged_submit()
        _, first_alerts = self._pass(proposal)

        call_command('rearm_proposal_payment_check', proposal.id, action=Proposal.TO_SUBMIT, stdout=StringIO())
        proposal.refresh_from_db()
        self.assertIsNone(proposal.payment_retry_alerted)
        result, second_alerts = self._pass(proposal)

        self.assertEqual(result['outcome'], 'slot_conflict')
        self.assertEqual((first_alerts, second_alerts), (1, 1))
