from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from stellar_sdk import Address, Keypair, StrKey, scval, xdr

from aqua_governance.governance.dao import indexer
from aqua_governance.governance.dao.content import content_hash, export_proposals
from aqua_governance.governance.dao.ledger import Operation, decode_tally, operations
from aqua_governance.governance.dao.projection import project, tokens
from aqua_governance.governance.models import DaoLedger, DaoProposal, Proposal, ProposalQueueSlot
from aqua_governance.governance.tests._factories import make_general_proposal


def stored_tally(*fields, version=1):
    # Byte image of the contract's V1 tally: version byte, then big-endian u128 fields.
    return bytes([version]) + b''.join(value.to_bytes(16, 'big') for value in fields)


def tally_ledger_operations(contract, proposal_id, stored):
    # One successful transaction whose only change creates the persistent ProposalTally entry.
    entry = xdr.LedgerEntry(
        last_modified_ledger_seq=xdr.Uint32(10),
        data=xdr.LedgerEntryData(
            type=xdr.LedgerEntryType.CONTRACT_DATA,
            contract_data=xdr.ContractDataEntry(
                ext=xdr.ExtensionPoint(0),
                contract=Address(contract).to_xdr_sc_address(),
                key=scval.to_vec([scval.to_symbol('ProposalTally'), scval.to_uint32(proposal_id)]),
                durability=xdr.ContractDataDurability.PERSISTENT,
                val=scval.to_bytes(stored),
            ),
        ),
        ext=xdr.LedgerEntryExt(0),
    )
    no_changes = xdr.LedgerEntryChanges([])
    tx = xdr.TransactionResultMetaV1(
        ext=xdr.ExtensionPoint(0),
        result=xdr.TransactionResultPair(
            transaction_hash=xdr.Hash(bytes([7]) * 32),
            result=xdr.TransactionResult(
                fee_charged=xdr.Int64(100),
                result=xdr.TransactionResultResult(code=xdr.TransactionResultCode.txSUCCESS, results=[]),
                ext=xdr.TransactionResultExt(0),
            ),
        ),
        fee_processing=no_changes,
        tx_apply_processing=xdr.TransactionMeta(4, v4=xdr.TransactionMetaV4(
            ext=xdr.ExtensionPoint(0),
            tx_changes_before=no_changes,
            operations=[xdr.OperationMetaV2(
                ext=xdr.ExtensionPoint(0),
                changes=xdr.LedgerEntryChanges([xdr.LedgerEntryChange(
                    type=xdr.LedgerEntryChangeType.LEDGER_ENTRY_CREATED, created=entry,
                )]),
                events=[],
            )],
            tx_changes_after=no_changes,
            soroban_meta=None,
            events=[],
            diagnostic_events=[],
        )),
        post_tx_apply_fee_processing=no_changes,
    )
    meta = SimpleNamespace(tx_processing=[xdr.TransactionResultMetaV1.from_xdr(tx.to_xdr())])
    return list(operations(meta, contract))


class ShadowGovernanceTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.start = (self.now - timedelta(days=self.now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0,
        ) + timedelta(days=14)
        self.end = self.start + timedelta(days=7, seconds=-1)
        self.p = make_general_proposal()
        Proposal.objects.filter(pk=self.p.pk).update(last_updated_at=self.now - timedelta(days=8))
        self.dao = DaoProposal.objects.create(
            proposal=self.p, contract_id=10, legacy_id=self.p.pk, content_version=self.p.version, status=0,
            content_hash=content_hash(self.p.proposed_by, self.p.proposal_type, self.p.title, self.p.text.html),
        )
        self.path = '/api/proposal/{0}/submit/'.format(self.p.pk)

    def test_linked_proposal_filters_and_ballots_follow_its_current_vote_source(self):
        from aqua_governance.governance.models import DaoBallot
        from aqua_governance.governance.tests.test_proposal_vote_owner_filters import _make_vote

        classic_voter = Keypair.from_raw_ed25519_seed(bytes([43]) * 32).public_key
        dao_voter = Keypair.from_raw_ed25519_seed(bytes([44]) * 32).public_key
        self.dao.status = 1
        self.dao.save(update_fields=['status'])
        _make_vote(self.p, classic_voter, 'classic-vote', claimed=False)
        DaoBallot.objects.create(proposal=self.dao, voter=dao_voter, votes_for=1, votes_against=0,
                                 votes_abstain=0, base=1, added=0, ledger=10)
        for enabled in (False, True):
            with self.subTest(enabled=enabled), self.settings(DAO_VOTING_ENABLED=enabled):
                for voter, expected in ((classic_voter, not enabled), (dao_voter, enabled)):
                    response = self.client.get('/api/proposal/', {'vote_owner_public_key': voter, 'active': 'true'})
                    self.assertEqual(response.json()['count'], int(expected))
                ballots = self.client.get('/api/proposal/{0}/ballots/'.format(self.p.pk))
                self.assertEqual(ballots.status_code, 200 if enabled else 404)

    def test_dao_proposal_hides_superseded_classic_votes_in_nested_results(self):
        from aqua_governance.governance.models import DaoBallot
        from aqua_governance.governance.tests.test_proposal_vote_owner_filters import _make_vote

        voter = self.p.proposed_by
        _make_vote(self.p, voter, 'former-classic-vote', claimed=False)
        DaoBallot.objects.create(proposal=self.dao, voter=voter, votes_for=1, votes_against=0,
                                 votes_abstain=0, base=1, added=0, ledger=10)
        for live in (False, True):
            with self.subTest(live=live), self.settings(DAO_VOTING_ENABLED=live):
                row, = self.client.get('/api/proposal/', {'vote_owner_public_key': voter}).json()['results']
                self.assertEqual(len(row['logvote_set']), 0 if live else 1)

    def test_binding_exports_only_paid_terms_and_cutover_exports_the_final_paid_content(self):
        self.dao.delete()
        paid = make_general_proposal()
        Proposal.objects.filter(pk=paid.pk).update(proposal_status=Proposal.QUEUED, start_at=self.start,
                                                   end_at=self.end)
        ProposalQueueSlot.objects.create(proposal=paid, start_at=self.start, end_at=self.end)
        binding = list(export_proposals(self.now, 'binding'))
        self.assertEqual([(r['legacy_id'], r['voting_starts']) for r in binding],
                         [(paid.pk, int(self.start.timestamp()))])
        Proposal.objects.filter(pk=self.p.pk).update(title='paid edit after binding', version=2)
        final = list(export_proposals(self.now, 'cutover'))
        self.assertEqual([r['legacy_id'] for r in final], [paid.pk, self.p.pk])
        self.assertEqual(final[1]['content_version'], 2)
        self.assertEqual(final[1]['content_hash'], content_hash(
            self.p.proposed_by, self.p.proposal_type, 'paid edit after binding', self.p.text.html,
        ))

    @override_settings(DAO_VOTING_ENABLED=True)
    def test_existing_submit_dates_remain_valid_wire_names(self):
        response = self.client.post(self.path, {'start_at': self.start.isoformat(), 'end_at': self.end.isoformat()})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['proposal_id'], 10)

    @override_settings(DAO_VOTING_ENABLED=False)
    def test_classic_booking_then_prepaid_delta_and_content_mismatch(self):
        data = {'start_at': self.start.isoformat(), 'end_at': self.end.isoformat(),
                'new_envelope_xdr': 'fixture', 'new_transaction_hash': '8' * 64}
        with (patch('aqua_governance.governance.views.ProposalViewSet._reject_declared_owner_mismatch'),
              patch('aqua_governance.governance.serializers_v2.inspect_envelope', return_value=Proposal.FINE)):
            response = self.client.post(self.path, data)
        self.assertEqual(response.status_code, 200, response.content)
        Proposal.objects.filter(pk=self.p.pk).update(proposal_status=Proposal.QUEUED, action=Proposal.NONE,
                                                     start_at=self.start, end_at=self.end)
        ProposalQueueSlot.objects.create(proposal=self.p, start_at=self.start, end_at=self.end)
        row, = export_proposals(self.now, 'cutover')
        self.assertEqual((row['legacy_id'], row['voting_starts']), (self.p.pk, int(self.start.timestamp())))
        Proposal.objects.filter(pk=self.p.pk).update(title='changed in Classic')
        with self.assertRaisesRegex(ValueError, 'content differs'):
            list(export_proposals(self.now, 'cutover'))

    @override_settings(DAO_VOTING_ENABLED=False)
    def test_shadow_tally_does_not_replace_classic_results(self):
        tally = decode_tally(stored_tally(20, 3, 2, 5))
        before = self.p.vote_for_result
        project(Operation('a' * 64, [('ProposalTally', 10, tally)], []), 10, 1000)
        self.p.refresh_from_db()
        self.assertEqual(self.p.vote_for_result, before)
        self.dao.refresh_from_db()
        self.assertEqual(self.dao.shadow_fields['vote_for_result'], '0.0000020')
        detail = self.client.get('/api/proposal/{0}/'.format(self.p.pk)).json()
        self.assertNotIn('dao', detail)

    @override_settings(DAO_VOTING_ENABLED=True)
    def test_stored_tally_entry_projects_through_ledger_decoder(self):
        contract = StrKey.encode_contract(bytes([5]) * 32)
        added = 2 ** 64 + 9
        operation, = tally_ledger_operations(contract, 10, stored_tally(20, 3, 2, added))
        self.assertEqual(operation.changes, [('ProposalTally', 10, {
            'votes_for': 20, 'votes_against': 3, 'votes_abstain': 2, 'added_supply': added,
        })])
        self.dao.epoch_supply = 100
        self.dao.save(update_fields=['epoch_supply'])
        project(operation, 10, 1000)
        self.dao.refresh_from_db()
        self.assertEqual(self.dao.added_supply, added)
        self.p.refresh_from_db()
        self.assertEqual(
            (self.p.vote_for_result, self.p.vote_against_result, self.p.vote_abstain_result),
            (tokens(20), tokens(3), tokens(2)),
        )
        self.assertEqual(self.p.ice_circulating_supply, tokens(100 + added))

    def test_tally_entry_with_wrong_length_or_version_is_rejected(self):
        contract = StrKey.encode_contract(bytes([5]) * 32)
        for stored in (stored_tally(20, 3, 2, 5, version=2), stored_tally(20, 3, 2, 5)[:-1],
                       stored_tally(20, 3, 2, 5) + b'\x00'):
            with self.subTest(stored=stored.hex()), self.assertRaisesRegex(ValueError, 'ProposalTally'):
                tally_ledger_operations(contract, 10, stored)

    @override_settings(DAO_VOTING_ENABLED=True)
    def test_cutover_requires_confirmed_paid_term_before_publishing_shadow(self):
        from aqua_governance.governance.dao.projection import publish_shadow

        Proposal.objects.filter(pk=self.p.pk).update(proposal_status=Proposal.QUEUED, start_at=self.start,
                                                     end_at=self.end)
        self.dao.shadow_fields = {'proposal_status': Proposal.DISCUSSION, 'vote_for_result': '0.0000020'}
        self.dao.save(update_fields=['shadow_fields'])
        with self.assertRaisesRegex(ValueError, 'prepaid DAO term'):
            publish_shadow()
        self.p.refresh_from_db()
        self.assertEqual(self.p.proposal_status, Proposal.QUEUED)
        self.dao.status = 1
        self.dao.shadow_fields.update(proposal_status=Proposal.QUEUED, start_at=self.start, end_at=self.end)
        self.dao.save(update_fields=['shadow_fields', 'status'])
        publish_shadow()
        self.p.refresh_from_db()
        self.assertEqual(self.p.queue_slot.start_at, self.start)
        self.assertEqual(str(self.p.vote_for_result), '0.0000020')


@override_settings(DAO_CONTRACT_ID='contract', DAO_DEPLOYMENT_LEDGER=20)
class SampleTests(TestCase):
    def test_origin_revoting_removal_week_end_and_timestamp_bounds(self):
        voter = Address(Keypair.from_raw_ed25519_seed(bytes([92]) * 32).public_key)

        def apply(ledger, at, operations):
            row = SimpleNamespace(sequence=ledger, hash=str(ledger).zfill(64))
            with (patch.object(indexer, 'decode', return_value=(None, str(ledger - 1).zfill(64), at)),
                  patch.object(indexer, 'operations', return_value=operations), patch.object(indexer, 'project')):
                indexer.apply(row, ledger)

        def sample(at):
            return self.client.get('/api/dao-vote-snapshot/', {'at': at})

        with self.assertRaisesRegex(ValueError, 'not created'):
            apply(20, 99, [])
        self.assertFalse(DaoLedger.objects.exists())
        state = {'voting_starts': 100, 'voting_ends': 120, 'status': 1}
        apply(20, 99, [Operation('a', [('Proposal', 0, state)], [], True)])

        def vote(values):
            return Operation('b', [], [(['voted', 0], [voter, *values])])

        apply(21, 100, [vote([3, 0, 0, 3, 0]), vote([1, 2, 0, 3, 0])])
        apply(22, 111, [vote([0, 1, 4, 3, 2])])
        apply(23, 115, [vote([0, 0, 0, 0, 0])])
        apply(24, 120, [])
        self.assertEqual(sample(98).status_code, 503)
        self.assertIsNone(sample(99).json()['proposal_id'])
        result = sample(109).json()
        self.assertEqual(result['ledger']['sequence'], 21)
        self.assertEqual(result['results'][0]['votes_against'], '2')
        self.assertEqual(sample(111).json()['results'][0]['votes_abstain'], '4')
        self.assertEqual(sample(115).json()['results'], [])
        self.assertIsNone(sample(120).json()['proposal_id'])
        self.assertEqual(sample(121).status_code, 503)
