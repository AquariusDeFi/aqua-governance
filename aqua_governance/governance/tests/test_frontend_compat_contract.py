"""The backward-compatibility contract with the shipped frontends, as executable assertions.

Every request body below is the one a currently deployed, unmodified client sends, copied
key for key, with the call site named in the test's docstring.  The payment checks this
change introduces are all satisfied by those clients by construction - the payer is the
connected account, the amount is a constant matching the backend's, and the legacy memo is
still accepted - so the contract is that nothing in the flow moves.

Two clauses are pinned here and nowhere else: ``POST /api/proposals/`` now answers 405, and
``POST /check_payment/`` reports the verdict the call actually computed rather than whatever
is persisted on the row, so a poll cannot read success off a transition that never happened.

``CheckPaymentAnswerTests`` pins the values of that answer: for a row the public detail
endpoint does not serve, the fields that carry what the proposal says are empty, and the
fields a client follows the payment by are as they are on the row.
"""
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

from stellar_sdk import TransactionEnvelope

from aqua_governance.governance import payment_statuses
from aqua_governance.governance.models import ConsumedTransaction, Proposal
from aqua_governance.governance.tests._chain import (
    CREATE_COST,
    OTHER_ACCOUNT,
    OWNER,
    SUBMIT_COST,
    OnChainTestCase,
    utc_second_iso,
)
from aqua_governance.governance.tests._factories import (
    DEFAULT_CODE,
    DEFAULT_ISSUER,
    DEFAULT_PROPOSED_BY,
    asset_narratives,
    distinct_hash,
    make_asset_proposal_raw,
    make_general_proposal,
)
from aqua_governance.governance.tests._promotions import VERIFY_PAYMENT, PromotionTestCase, fine, verdict
from aqua_governance.utils.memo import legacy_memo_digest


PROPOSAL_TEXT = '<p>A proposal written in the browser.</p>'
REVISED_TEXT = '<p>A proposal revised in the browser.</p>'

# Response shapes, frozen.  A key added or removed on any of these is a client-visible
# change even when every value is unchanged, so the sets are spelled out rather than derived
# from the serializers they are meant to pin.
CREATE_RESPONSE_KEYS = {
    'created_at', 'discord_channel_name', 'discord_channel_url', 'discord_username', 'draft',
    'end_at', 'envelope_xdr', 'id', 'last_updated_at', 'onchain_action_args',
    'onchain_action_type', 'onchain_execution_poll_count', 'onchain_execution_started_at',
    'onchain_execution_status', 'onchain_execution_submitted_at', 'onchain_execution_tx_hash',
    'payment_status', 'payment_verification_status', 'proposal_status', 'proposal_type',
    'proposed_by', 'start_at', 'text', 'title', 'transaction_hash',
}

ASSET_CREATE_RESPONSE_KEYS = CREATE_RESPONSE_KEYS | {
    'asset_aquarius_traction', 'asset_audit_info', 'asset_code', 'asset_community_references',
    'asset_contract_address', 'asset_holder_distribution', 'asset_issuer',
    'asset_issuer_commitments', 'asset_issuer_information', 'asset_liquidity',
    'asset_related_projects', 'asset_stellar_flags', 'asset_token_description',
    'asset_trading_volume',
}

# `transaction_hash` and `envelope_xdr` are deliberately absent from the update shape and
# `envelope_xdr` from the submit shape: staging is unauthenticated, so echoing the victim's
# confirmed hash and archived envelope back to any caller was the reconnaissance step for
# the squat the staging pre-check now refuses.  Neither frontend reads either field.
UPDATE_RESPONSE_KEYS = {
    'created_at', 'discord_channel_name', 'discord_channel_url', 'discord_username', 'end_at',
    'id', 'last_updated_at', 'new_envelope_xdr', 'new_text', 'new_title',
    'new_transaction_hash', 'onchain_action_args', 'onchain_action_type',
    'onchain_execution_poll_count', 'onchain_execution_started_at', 'onchain_execution_status',
    'onchain_execution_submitted_at', 'onchain_execution_tx_hash', 'payment_status',
    'payment_verification_status', 'proposal_status', 'proposal_type', 'proposed_by',
    'start_at', 'text', 'title', 'version',
}

SUBMIT_RESPONSE_KEYS = {
    'asset_aquarius_traction', 'asset_audit_info', 'asset_code', 'asset_community_references',
    'asset_contract_address', 'asset_holder_distribution', 'asset_issuer',
    'asset_issuer_commitments', 'asset_issuer_information', 'asset_liquidity',
    'asset_related_projects', 'asset_stellar_flags', 'asset_token_description',
    'asset_trading_volume', 'created_at', 'discord_channel_name', 'discord_channel_url',
    'discord_username', 'end_at', 'id', 'last_updated_at', 'new_envelope_xdr',
    'new_transaction_hash', 'onchain_action_args', 'onchain_action_type',
    'onchain_execution_poll_count', 'onchain_execution_started_at', 'onchain_execution_status',
    'onchain_execution_submitted_at', 'onchain_execution_tx_hash', 'payment_status',
    'payment_verification_status', 'proposal_status', 'proposal_type', 'proposed_by',
    'start_at', 'text', 'title',
}

CHECK_PAYMENT_RESPONSE_KEYS = {
    'abstain_issuer', 'aqua_circulating_supply', 'asset_aquarius_traction', 'asset_audit_info',
    'asset_code', 'asset_community_references', 'asset_contract_address',
    'asset_holder_distribution', 'asset_issuer', 'asset_issuer_commitments',
    'asset_issuer_information', 'asset_liquidity', 'asset_related_projects',
    'asset_stellar_flags', 'asset_token_description', 'asset_trading_volume', 'created_at',
    'discord_channel_name', 'discord_channel_url', 'discord_username', 'end_at',
    'history_proposal', 'ice_circulating_supply', 'id', 'is_simple_proposal', 'last_updated_at',
    'onchain_action_args', 'onchain_action_type', 'onchain_execution_poll_count',
    'onchain_execution_started_at', 'onchain_execution_status',
    'onchain_execution_submitted_at', 'onchain_execution_tx_hash', 'payment_status',
    'payment_verification_status', 'percent_for_quorum', 'proposal_status', 'proposal_type',
    'proposed_by', 'separate_side_quorum', 'start_at', 'text', 'title', 'version', 'vote_abstain_result',
    'vote_against_issuer', 'vote_against_result', 'vote_for_issuer', 'vote_for_result',
}

KNOWN_PAYMENT_STATUSES = {
    payment_statuses.FINE,
    payment_statuses.HORIZON_ERROR,
    payment_statuses.BAD_MEMO,
    payment_statuses.INVALID_PAYMENT,
    payment_statuses.FAILED_TRANSACTION,
}


@override_settings(DEBUG=False)
class FrontendCompatContractTests(OnChainTestCase):
    def setUp(self):
        super().setUp()
        self.observed_payment_statuses = set()

    # -- the client's own payment ----------------------------------------

    def _burn(self, *, amount, text_html, source=OWNER):
        """The burn both clients build: one source-less payment operation, memo over the text."""
        return self.burn(amount=amount, memo_bytes=legacy_memo_digest(text_html), source=source)

    def _record(self, response):
        payment_status = response.data.get('payment_status') if hasattr(response, 'data') else None
        if payment_status is not None:
            self.observed_payment_statuses.add(payment_status)
        return response

    # -- the verbatim client bodies --------------------------------------

    def _v2_create_body(self, transaction_hash, envelope_xdr, *, title='Browser proposal'):
        """``aquarius-frontend`` CreateDiscussionModal.tsx:122-131 via governance.ts:150."""
        return {
            'proposed_by': OWNER,
            'title': title,
            'text': PROPOSAL_TEXT,
            'start_at': None,
            'end_at': None,
            'transaction_hash': transaction_hash,
            'discord_username': 'browser-user',
            'envelope_xdr': envelope_xdr,
        }

    def _v2_edit_body(self, transaction_hash, envelope_xdr):
        """``aquarius-frontend`` CreateDiscussionModal.tsx:113-121 via governance.ts:153."""
        return {
            'new_title': 'Browser proposal, revised',
            'new_text': REVISED_TEXT,
            'new_transaction_hash': transaction_hash,
            'new_envelope_xdr': envelope_xdr,
        }

    def _v2_publish_body(self, transaction_hash, envelope_xdr, start_at, end_at):
        """``aquarius-frontend`` PublishProposalModal.tsx:194-202 via governance.ts:166."""
        return {
            'start_at': utc_second_iso(start_at),
            'end_at': utc_second_iso(end_at),
            'new_transaction_hash': transaction_hash,
            'new_envelope_xdr': envelope_xdr,
        }

    def _v2_asset_create_body(self, transaction_hash, envelope_xdr):
        """``aquarius-frontend`` CreateAssetProposalModal.tsx:127-142 via asset-registry.ts:22.

        A classic pair is sent as code plus issuer with ``asset_contract_address: null``; the
        backend derives the address after insert, which is why no asset value can appear in
        the memo preimage.
        """
        return dict(
            {
                'proposed_by': OWNER,
                'title': 'Browser asset proposal',
                'text': PROPOSAL_TEXT,
                'start_at': None,
                'end_at': None,
                'transaction_hash': transaction_hash,
                'discord_username': 'browser-user',
                'envelope_xdr': envelope_xdr,
                'proposal_type': Proposal.PROPOSAL_TYPE_ADD_ASSET,
                'asset_code': DEFAULT_CODE,
                'asset_issuer': DEFAULT_ISSUER,
                'asset_contract_address': None,
            },
            **asset_narratives(),
        )

    # -- flows ------------------------------------------------------------

    def _created_proposal(self, title='Browser proposal'):
        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=PROPOSAL_TEXT)
        response = self._record(self.client.post(
            '/api/proposal/', self._v2_create_body(transaction_hash, envelope_xdr, title=title),
            format='json'))
        self.assertEqual(response.status_code, 201, response.data)
        return Proposal.objects.get(id=response.data['id']), response

    def _confirm(self, proposal, path='/api/proposal/{0}/check_payment/'):
        """``checkProposalStatus`` posts no body at all (governance.ts:179)."""
        return self._record(self.confirm(proposal, path=path))

    # -- the create / confirm round trip ----------------------------------

    def test_the_v2_create_body_still_creates_and_still_confirms(self):
        proposal, response = self._created_proposal()

        self.assertEqual(set(response.data.keys()), CREATE_RESPONSE_KEYS)
        self.assertEqual(response.data['payment_status'], payment_statuses.FINE)
        self.assertTrue(response.data['draft'])

        confirmation = self._confirm(proposal)

        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(set(confirmation.data.keys()), CHECK_PAYMENT_RESPONSE_KEYS)
        self.assertEqual(confirmation.data['payment_status'], payment_statuses.FINE)
        proposal.refresh_from_db()
        self.assertFalse(proposal.draft)
        self.assertEqual(proposal.action, Proposal.NONE)

    def test_a_source_less_payment_operation_binds_to_the_transaction_source(self):
        """Both clients' ``createBurnAquaOperation`` sets no operation source.

        The payer binding therefore has to fall back to the transaction source, or every
        honest payment fails.
        """
        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=PROPOSAL_TEXT)

        envelope = TransactionEnvelope.from_xdr(envelope_xdr, settings.NETWORK_PASSPHRASE)
        self.assertIsNone(envelope.transaction.operations[0].source)
        self.assertEqual(envelope.transaction.source.account_id, OWNER)

        response = self._record(self.client.post(
            '/api/proposal/', self._v2_create_body(transaction_hash, envelope_xdr),
            format='json'))

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['payment_status'], payment_statuses.FINE)

    def test_the_v2_asset_create_body_still_creates_and_still_confirms(self):
        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=PROPOSAL_TEXT)

        response = self._record(self.client.post(
            '/api/asset-proposal/', self._v2_asset_create_body(transaction_hash, envelope_xdr),
            format='json'))

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(set(response.data.keys()), ASSET_CREATE_RESPONSE_KEYS)
        self.assertEqual(response.data['payment_status'], payment_statuses.FINE)
        self.assertIsNotNone(response.data['asset_contract_address'])

        proposal = Proposal.objects.get(id=response.data['id'])
        confirmation = self._confirm(proposal)

        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(confirmation.data['payment_status'], payment_statuses.FINE)
        proposal.refresh_from_db()
        self.assertFalse(proposal.draft)

    # -- the edit round trip ----------------------------------------------

    def test_the_v2_edit_body_still_stages_and_still_confirms(self):
        """The live client sends ``PATCH``; a ``PUT``-only test would miss the real path."""
        proposal, _created = self._created_proposal()
        self.assertEqual(self._confirm(proposal).status_code, 200)

        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=REVISED_TEXT)
        staged = self._record(self.client.patch(
            '/api/proposal/{0}/'.format(proposal.id),
            self._v2_edit_body(transaction_hash, envelope_xdr),
            format='json'))

        self.assertEqual(staged.status_code, 200, staged.data)
        self.assertEqual(set(staged.data.keys()), UPDATE_RESPONSE_KEYS)
        self.assertEqual(staged.data['payment_status'], payment_statuses.FINE)

        confirmation = self._confirm(proposal)

        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(confirmation.data['payment_status'], payment_statuses.FINE)
        proposal.refresh_from_db()
        self.assertEqual(proposal.title, 'Browser proposal, revised')
        self.assertEqual(proposal.text.html, REVISED_TEXT)

    # -- the publish round trip -------------------------------------------

    def test_the_v2_publish_body_still_books_the_selected_slot(self):
        proposal, _created = self._created_proposal()
        self.assertEqual(self._confirm(proposal).status_code, 200)
        self.open_for_submit(proposal)

        start_at, end_at = self.week()
        envelope_xdr, transaction_hash = self._burn(
            amount=SUBMIT_COST, text_html=proposal.text.html)
        staged = self._record(self.client.post(
            '/api/proposal/{0}/submit/'.format(proposal.id),
            self._v2_publish_body(transaction_hash, envelope_xdr, start_at, end_at),
            format='json'))

        self.assertEqual(staged.status_code, 200, staged.data)
        self.assertEqual(set(staged.data.keys()), SUBMIT_RESPONSE_KEYS)
        self.assertEqual(staged.data['payment_status'], payment_statuses.FINE)

        confirmation = self._confirm(proposal)

        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(confirmation.data['payment_status'], payment_statuses.FINE)
        proposal.refresh_from_db()
        self.assertEqual(proposal.proposal_status, Proposal.QUEUED)
        self.assertEqual(proposal.start_at, start_at)
        self.assertEqual(proposal.end_at, end_at)

    # -- the legacy client -------------------------------------------------

    def test_the_dao_aquarius_bodies_are_byte_identical_and_get_the_same_verdicts(self):
        """``dao-aquarius`` governance.ts:109 / :112 / :138 send the same three shapes.

        Its publish flow is left out on purpose: it posts ``new_start_at``/``new_end_at``
        against a serializer that declares ``start_at``/``end_at``, which is a 400 that
        predates this change and is not repaired by it.
        """
        create_envelope, create_hash = self._burn(amount=CREATE_COST, text_html=PROPOSAL_TEXT)
        legacy_create_body = {
            'proposed_by': OWNER,
            'title': 'Legacy client proposal',
            'text': PROPOSAL_TEXT,
            'start_at': None,
            'end_at': None,
            'transaction_hash': create_hash,
            'discord_username': 'legacy-user',
            'envelope_xdr': create_envelope,
        }

        with self.subTest('create'):
            response = self._record(self.client.post(
                '/api/proposal/', legacy_create_body, format='json'))
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(set(response.data.keys()), CREATE_RESPONSE_KEYS)
            proposal = Proposal.objects.get(id=response.data['id'])
            self.assertEqual(self._confirm(proposal).data['payment_status'], payment_statuses.FINE)

        edit_envelope, edit_hash = self._burn(amount=CREATE_COST, text_html=REVISED_TEXT)
        with self.subTest('edit'):
            proposal.refresh_from_db()
            response = self._record(self.client.patch(
                '/api/proposal/{0}/'.format(proposal.id),
                {
                    'new_title': 'Legacy client proposal, revised',
                    'new_text': REVISED_TEXT,
                    'new_transaction_hash': edit_hash,
                    'new_envelope_xdr': edit_envelope,
                },
                format='json',
            ))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(set(response.data.keys()), UPDATE_RESPONSE_KEYS)

        with self.subTest('check_payment'):
            confirmation = self._confirm(proposal)
            self.assertEqual(confirmation.status_code, 200, confirmation.data)
            self.assertEqual(set(confirmation.data.keys()), CHECK_PAYMENT_RESPONSE_KEYS)
            proposal.refresh_from_db()
            self.assertEqual(proposal.title, 'Legacy client proposal, revised')

    # -- the contract clauses ----------------------------------------------

    def test_no_flow_emits_a_payment_status_outside_the_documented_set(self):
        proposal, _created = self._created_proposal()
        self._confirm(proposal)

        envelope_xdr, transaction_hash = self._burn(
            amount=CREATE_COST, text_html=REVISED_TEXT, source=OTHER_ACCOUNT)
        self._record(self.client.patch(
            '/api/proposal/{0}/'.format(proposal.id),
            self._v2_edit_body(transaction_hash, envelope_xdr),
            format='json'))
        self._confirm(proposal)

        self.assertTrue(self.observed_payment_statuses)
        self.assertLessEqual(self.observed_payment_statuses, KNOWN_PAYMENT_STATUSES)

    def test_check_payment_does_not_report_success_for_a_transition_it_did_not_apply(self):
        """The staged copy moving under a confirmation must not read as success.

        Both clients' polling loops resolve on ``FINE`` and retry only on ``HORIZON_ERROR``,
        so reporting the persisted column here would navigate the owner away from a proposal
        that was never updated.
        """
        proposal, _created = self._created_proposal()
        self.assertEqual(self._confirm(proposal).status_code, 200)

        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=REVISED_TEXT)
        staged = self._record(self.client.patch(
            '/api/proposal/{0}/'.format(proposal.id),
            self._v2_edit_body(transaction_hash, envelope_xdr),
            format='json'))
        self.assertEqual(staged.data['payment_status'], payment_statuses.FINE)

        def restage_underneath(**kwargs):
            Proposal.objects.filter(id=proposal.id).update(new_title='Someone else entirely')
            return fine(transaction_hash)

        with patch(VERIFY_PAYMENT, side_effect=restage_underneath):
            confirmation = self._confirm(proposal)

        self.assertEqual(confirmation.status_code, 200, confirmation.data)
        self.assertEqual(confirmation.data['payment_status'], payment_statuses.HORIZON_ERROR)

        proposal.refresh_from_db()
        self.assertEqual(proposal.title, 'Browser proposal')
        self.assertEqual(proposal.payment_status, payment_statuses.FINE)
        self.assertFalse(ConsumedTransaction.objects.filter(
            transaction_hash=transaction_hash).exists())

    def test_the_deprecated_bulk_create_endpoint_answers_405(self):
        """Nothing else pins the removal, and re-adding the mixin would restore it silently."""
        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=PROPOSAL_TEXT)

        response = self.client.post(
            '/api/proposals/', self._v2_create_body(transaction_hash, envelope_xdr),
            format='json')

        self.assertEqual(response.status_code, 405)
        self.assertFalse(Proposal.objects.filter(transaction_hash=transaction_hash).exists())

    def test_the_deprecated_bulk_read_endpoint_still_lists(self):
        listing = self.client.get('/api/proposals/')

        self.assertEqual(listing.status_code, 200)
        self.assertIn('results', listing.data)

    # -- the quorum rule ---------------------------------------------------

    def test_list_and_detail_report_the_stored_quorum_rule(self):
        # False is not the model default, so the assertions below can only pass by reading the row.
        proposal = make_general_proposal(proposal_status=Proposal.VOTED, separate_side_quorum=False)

        listing = self.client.get('/api/proposal/')
        detail = self.client.get('/api/proposal/{0}/'.format(proposal.id))

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(detail.status_code, 200)
        results = listing.json()['results']
        self.assertEqual([row['id'] for row in results], [proposal.id])
        self.assertIs(results[0]['separate_side_quorum'], False)
        self.assertIs(detail.json()['separate_side_quorum'], False)

    def test_a_client_body_cannot_set_the_quorum_rule(self):
        """The create ``POST`` and the edit ``PATCH`` both ignore ``separate_side_quorum``."""
        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=PROPOSAL_TEXT)
        created = self.client.post(
            '/api/proposal/',
            {**self._v2_create_body(transaction_hash, envelope_xdr), 'separate_side_quorum': False},
            format='json',
        )
        self.assertEqual(created.status_code, 201, created.data)
        proposal = Proposal.objects.get(id=created.data['id'])
        self.assertEqual(self._confirm(proposal).status_code, 200)

        envelope_xdr, transaction_hash = self._burn(amount=CREATE_COST, text_html=REVISED_TEXT)
        staged = self.client.patch(
            '/api/proposal/{0}/'.format(proposal.id),
            {**self._v2_edit_body(transaction_hash, envelope_xdr), 'separate_side_quorum': False},
            format='json',
        )
        self.assertEqual(staged.status_code, 200, staged.data)
        self.assertEqual(self._confirm(proposal).status_code, 200)

        proposal.refresh_from_db()
        self.assertEqual(proposal.title, 'Browser proposal, revised')
        self.assertIs(proposal.separate_side_quorum, True)


# What the answer for a row the public endpoints do not serve holds in place of each field
# that carries what the proposal says, or who wrote it.
EMPTY_CONTENT = {
    'proposed_by': '',
    'title': '',
    'text': '',
    'discord_channel_url': None,
    'discord_channel_name': None,
    'discord_username': None,
    'history_proposal': [],
    'onchain_action_args': [],
    'asset_code': None,
    'asset_issuer': None,
    'asset_contract_address': None,
    **dict.fromkeys(asset_narratives(), None),
}


@override_settings(DEBUG=False)
class CheckPaymentAnswerTests(PromotionTestCase):
    def check(self, proposal, payment_status):
        with patch(VERIFY_PAYMENT, side_effect=lambda **kwargs: verdict(payment_status, kwargs['transaction_hash'])):
            return self.client.post('/api/proposal/{0}/check_payment/'.format(proposal.id), format='json')

    def public_answer(self, proposal):
        response = self.client.get('/api/proposal/{0}/'.format(proposal.id))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def assert_content_empty(self, answer):
        self.assertEqual(set(answer), CHECK_PAYMENT_RESPONSE_KEYS)
        self.assertEqual({key: answer[key] for key in EMPTY_CONTENT}, EMPTY_CONTENT)

    def test_an_unpaid_draft_is_answered_without_its_content(self):
        draft = self.pending_create(8000, title='Draft title', discord_username='draft-author')
        self.assertEqual(self.client.get('/api/proposal/{0}/'.format(draft.id)).status_code, 404)

        response = self.check(draft, Proposal.HORIZON_ERROR)

        self.assertEqual(response.status_code, 200)
        answer = response.json()
        self.assert_content_empty(answer)
        self.assertEqual(answer['id'], draft.id)
        self.assertEqual(answer['payment_status'], Proposal.HORIZON_ERROR)
        self.assertEqual(answer['payment_verification_status'], 'PENDING')
        self.assertEqual(answer['proposal_status'], Proposal.DISCUSSION)
        self.assertEqual(answer['proposal_type'], Proposal.PROPOSAL_TYPE_GENERAL)
        self.assertEqual(answer['version'], draft.version)
        self.assertIsNotNone(answer['created_at'])

    def test_an_unpaid_asset_draft_is_answered_without_its_asset_or_narratives(self):
        draft = make_asset_proposal_raw(
            proposed_by=DEFAULT_PROPOSED_BY, transaction_hash=distinct_hash(8010),
            draft=True, action=Proposal.TO_CREATE,
        )

        answer = self.check(draft, Proposal.HORIZON_ERROR).json()

        self.assert_content_empty(answer)
        self.assertEqual(answer['proposal_type'], Proposal.PROPOSAL_TYPE_ADD_ASSET)
        self.assertEqual(answer['payment_status'], Proposal.HORIZON_ERROR)

    def test_a_rejected_draft_is_answered_without_its_content_and_its_status_is_recorded(self):
        draft = self.pending_create(8020, title='Draft title')

        answer = self.check(draft, Proposal.BAD_MEMO).json()

        self.assert_content_empty(answer)
        self.assertEqual(answer['payment_status'], Proposal.BAD_MEMO)
        draft.refresh_from_db()
        self.assertEqual(draft.payment_status, Proposal.BAD_MEMO)
        # A rejected creation is hidden, so the public endpoints still do not serve it.
        self.assertTrue(draft.hide)
        self.assertEqual(self.client.get('/api/proposal/{0}/'.format(draft.id)).status_code, 404)

    def test_a_draft_this_call_publishes_is_answered_as_the_public_endpoint_serves_it(self):
        draft = self.pending_create(8030, title='Draft title')

        answer = self.check(draft, Proposal.FINE).json()

        draft.refresh_from_db()
        self.assertFalse(draft.draft)
        self.assertEqual(answer['payment_status'], Proposal.FINE)
        self.assertEqual(answer['title'], 'Draft title')
        self.assertEqual(answer, self.public_answer(draft))

    def test_a_hidden_proposal_is_not_found(self):
        hidden = self.pending_create(8040, title='Hidden title', hide=True)

        response = self.check(hidden, Proposal.HORIZON_ERROR)

        self.assertEqual(response.status_code, 404)
        self.assertNotIn('Hidden title', response.content.decode())

    def test_a_published_proposal_with_a_staged_update_is_answered_as_the_public_endpoint_serves_it(self):
        proposal = self.pending_update(8050, title='Published title')

        response = self.check(proposal, Proposal.HORIZON_ERROR)

        self.assertEqual(response.status_code, 200)
        answer = response.json()
        self.assertEqual(answer['payment_status'], Proposal.HORIZON_ERROR)
        self.assertEqual(answer['title'], 'Published title')
        self.assertNotIn('Staged', response.content.decode())
        self.assertEqual(answer, dict(self.public_answer(proposal), payment_status=Proposal.HORIZON_ERROR))

    def test_a_published_proposal_with_a_staged_submit_is_answered_as_the_public_endpoint_serves_it(self):
        proposal = self.pending_submit(8060, title='Published title', discord_username='author')

        answer = self.check(proposal, Proposal.HORIZON_ERROR).json()

        self.assertEqual(answer['title'], 'Published title')
        self.assertEqual(answer['discord_username'], 'author')
        self.assertEqual(answer, dict(self.public_answer(proposal), payment_status=Proposal.HORIZON_ERROR))

    def test_a_published_proposal_with_nothing_staged_is_not_found(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(8070))

        self.assertEqual(self.check(proposal, Proposal.FINE).status_code, 404)

    def test_every_answer_field_is_either_content_or_payment_state(self):
        payment_state = {
            'id', 'version', 'start_at', 'end_at', 'is_simple_proposal', 'proposal_status', 'payment_status',
            'payment_verification_status', 'last_updated_at', 'vote_for_issuer', 'vote_against_issuer',
            'abstain_issuer', 'vote_for_result', 'vote_against_result', 'vote_abstain_result',
            'aqua_circulating_supply', 'ice_circulating_supply', 'created_at', 'percent_for_quorum',
            'separate_side_quorum', 'proposal_type', 'onchain_action_type', 'onchain_execution_status',
            'onchain_execution_tx_hash', 'onchain_execution_started_at', 'onchain_execution_submitted_at',
            'onchain_execution_poll_count',
        }

        self.assertFalse(payment_state & set(EMPTY_CONTENT))
        self.assertEqual(payment_state | set(EMPTY_CONTENT), CHECK_PAYMENT_RESPONSE_KEYS)


class InternalPaymentStateTests(PromotionTestCase):
    """The columns the payment checks keep for themselves are not part of any answer."""

    INTERNAL_COLUMNS = {'payment_check_rejected_hash', 'payment_not_found_since', 'payment_retry_alerted'}

    def test_the_detail_answer_keeps_its_key_set(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(8080))

        answer = self.client.get('/api/proposal/{0}/'.format(proposal.id)).json()

        self.assertEqual(set(answer), CHECK_PAYMENT_RESPONSE_KEYS)
        self.assertEqual(len(answer), 49)

    def test_the_list_answer_carries_no_internal_payment_state(self):
        make_general_proposal(transaction_hash=distinct_hash(8081))

        listed = self.client.get('/api/proposal/').json()['results']

        self.assertEqual(len(listed), 1)
        self.assertFalse(self.INTERNAL_COLUMNS & set(listed[0]))
