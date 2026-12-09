"""Malformed query parameters and over-long fields get a 400; unknown ordering names are ignored.

A page size above the cap is served at the cap, and a JSON body nested too deeply is a 400.
So are a lone surrogate in a text field and a queue slot that ends after the last
representable date.  The API reads no Basic or session credentials.
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from rest_framework.test import APIClient

from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.proposal_queue import get_queue_week_start
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
    distinct_hash,
    make_general_proposal,
    patch_ice_circulating_supply,
)


INSPECT_ENVELOPE = 'aqua_governance.governance.serializers_v2.inspect_envelope'
VALIDATE_ASSET_PAYLOAD = 'aqua_governance.governance.serializers_v2.validate_asset_payload'
NUL = 'G\x00A'
OWNER_CHECK = 'aqua_governance.governance.views.ProposalViewSet._reject_declared_owner_mismatch'
# JSON can spell a lone surrogate, which no UTF-8 text can hold.
SURROGATE = '\ud800'
ASSET_TEXT_FIELDS = [
    'asset_issuer_information',
    'asset_token_description',
    'asset_holder_distribution',
    'asset_liquidity',
    'asset_trading_volume',
    'asset_audit_info',
    'asset_stellar_flags',
    'asset_related_projects',
    'asset_community_references',
    'asset_aquarius_traction',
    'asset_issuer_commitments',
]


class QueryParamErrorTests(TestCase):
    def setUp(self):
        super().setUp()
        self.ice_supply_patcher = patch_ice_circulating_supply()
        self.ice_supply_patcher.start()
        self.addCleanup(self.ice_supply_patcher.stop)
        self.client = APIClient(raise_request_exception=False)

    def test_a_non_integer_proposal_id_in_the_vote_list_is_a_400(self):
        response = self.client.get('/api/votes-for-proposal/', {'proposal_id': 'abc'})

        self.assertEqual(response.status_code, 400)
        self.assertIn('proposal_id', response.json())

    def test_a_null_character_in_a_query_parameter_is_a_400(self):
        proposal = make_general_proposal()
        for url, name in (
            ('/api/proposal/', 'owner_public_key'),
            ('/api/proposal/{0}/'.format(proposal.id), 'owner_public_key'),
            ('/api/proposal/', 'vote_owner_public_key'),
            ('/api/proposal/', 'proposal_type'),
            ('/api/proposals/', 'proposal_type'),
            ('/api/votes-for-proposal/', 'owner_public_key'),
        ):
            with self.subTest(url=url, name=name):
                response = self.client.get(url, {name: NUL})

                self.assertEqual(response.status_code, 400)
                self.assertIn(name, response.json())

    def test_ordering_by_a_name_that_is_not_a_column_is_ignored(self):
        now = timezone.now()
        earlier = make_general_proposal(start_at=now + timedelta(days=7))
        later = make_general_proposal(start_at=now + timedelta(days=14))

        ignored = self.client.get('/api/proposal/', {'ordering': 'logvote_set'})
        by_start = self.client.get('/api/proposal/', {'ordering': '-start_at'})

        self.assertEqual(ignored.status_code, 200)
        self.assertEqual([row['id'] for row in ignored.json()['results']], [earlier.id, later.id])
        self.assertEqual([row['id'] for row in by_start.json()['results']], [later.id, earlier.id])

    def test_a_discord_username_longer_than_the_column_is_a_400(self):
        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE):
            response = self.client.post(
                '/api/proposal/',
                {
                    'proposed_by': DEFAULT_PROPOSED_BY,
                    'title': 'Long handle',
                    'text': '<p>Text</p>',
                    'transaction_hash': distinct_hash(5000),
                    'envelope_xdr': 'create-xdr',
                    'discord_username': 'u' * 65,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn('discord_username', response.json())
        self.assertFalse(Proposal.objects.filter(transaction_hash=distinct_hash(5000)).exists())

    def test_an_asset_proposal_discord_username_longer_than_the_column_is_a_400(self):
        payload = {
            'proposed_by': DEFAULT_PROPOSED_BY,
            'title': 'Long handle asset',
            'text': '<p>Text</p>',
            'transaction_hash': distinct_hash(5010),
            'envelope_xdr': 'create-xdr',
            'discord_username': 'u' * 65,
            'proposal_type': Proposal.PROPOSAL_TYPE_ADD_ASSET,
            'asset_code': 'AQUA',
            'asset_issuer': 'GBNZILSTVQZ4R7IKQDGHYGY2QXL5QOFJYQMXPKWRRM5PAV7Y4M67AQUA',
            'asset_issuer_information': 'info',
            'asset_token_description': 'desc',
            'asset_holder_distribution': 'dist',
            'asset_liquidity': 'liq',
            'asset_trading_volume': 'vol',
            'asset_audit_info': 'audit',
            'asset_stellar_flags': 'flags',
            'asset_related_projects': 'projects',
            'asset_community_references': 'refs',
            'asset_aquarius_traction': 'traction',
            'asset_issuer_commitments': 'commitments',
        }
        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(
            VALIDATE_ASSET_PAYLOAD, return_value=['CBMOCK'],
        ):
            response = self.client.post('/api/asset-proposal/', payload, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(response.json()), ['discord_username'])
        self.assertFalse(Proposal.objects.filter(transaction_hash=distinct_hash(5010)).exists())

    def test_a_page_size_above_the_cap_is_served_at_the_cap(self):
        proposal = make_general_proposal()
        LogVote.objects.bulk_create(
            LogVote(
                proposal=proposal,
                account_issuer=DEFAULT_PROPOSED_BY,
                claimable_balance_id='{0:072x}'.format(index),
                transaction_link='https://horizon.stellar.org/claimable_balances/{0}/transactions'.format(index),
                vote_choice=LogVote.VOTE_FOR,
                asset_code='governICE',
                amount='1.0000000',
                original_amount='1.0000000',
                created_at=timezone.now(),
            )
            for index in range(1001)
        )

        for limit in ('1000', '100000'):
            with self.subTest(limit=limit):
                response = self.client.get('/api/votes-for-proposal/', {'proposal_id': proposal.id, 'limit': limit})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['count'], 1001)
                self.assertEqual(len(response.json()['results']), 1000)
                self.assertIsNotNone(response.json()['next'])

    def test_a_json_body_nested_deeper_than_the_parser_allows_is_a_400(self):
        response = self.client.post(
            '/api/proposal/', '[' * 100000 + ']' * 100000, content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('detail', response.json())

    def test_the_api_does_not_check_basic_or_session_credentials(self):
        operator = User.objects.create_superuser('operator', 'operator@example.com', None)
        wrong = self.client.get('/api/proposal-queue/', HTTP_AUTHORIZATION='Basic b3BlcmF0b3I6d3Jvbmc=')
        malformed = self.client.get('/api/proposal-queue/', HTTP_AUTHORIZATION='Basic !!!')

        self.assertEqual(wrong.status_code, 200)
        self.assertEqual(malformed.status_code, 200)

        self.client.force_login(operator)
        admin = self.client.get('/open/cms/')
        api = self.client.get('/api/proposal-queue/')

        self.assertEqual(admin.status_code, 200)
        self.assertEqual(api.status_code, 200)

    def post_raw_json(self, url, payload, method='post'):
        body = json.dumps(payload)
        return getattr(self.client, method)(url, body, content_type='application/json')

    def create_payload(self, index, **overrides):
        payload = {
            'proposed_by': DEFAULT_PROPOSED_BY,
            'title': 'Title',
            'text': '<p>Text</p>',
            'transaction_hash': distinct_hash(index),
            'envelope_xdr': 'create-xdr',
            'discord_username': 'user',
        }
        payload.update(overrides)
        return payload

    def test_a_lone_surrogate_in_a_create_field_is_a_400(self):
        for index, field in enumerate(['title', 'envelope_xdr', 'discord_username']):
            with self.subTest(field=field), patch(INSPECT_ENVELOPE, return_value=Proposal.FINE):
                payload = self.create_payload(5100 + 10 * index, **{field: 'x' + SURROGATE})
                response = self.post_raw_json('/api/proposal/', payload)

                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())

    def test_a_lone_surrogate_in_an_asset_proposal_field_is_a_400(self):
        for index, field in enumerate(ASSET_TEXT_FIELDS):
            payload = self.create_payload(
                5300 + 10 * index,
                proposal_type=Proposal.PROPOSAL_TYPE_ADD_ASSET,
                asset_code='AQUA',
                asset_issuer='GBNZILSTVQZ4R7IKQDGHYGY2QXL5QOFJYQMXPKWRRM5PAV7Y4M67AQUA',
                **dict.fromkeys(ASSET_TEXT_FIELDS, 'text'),
            )
            payload[field] = 'x' + SURROGATE
            with self.subTest(field=field), patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(
                VALIDATE_ASSET_PAYLOAD, return_value=['CBMOCK'],
            ):
                response = self.post_raw_json('/api/asset-proposal/', payload)

                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())

    def test_a_lone_surrogate_in_an_update_or_submit_field_is_a_400(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(5500))
        Proposal.objects.filter(id=proposal.id).update(last_updated_at=timezone.now() - timedelta(days=30))
        start_at = get_queue_week_start(timezone.now()) + timedelta(weeks=1)
        update = {
            'new_title': 'Title',
            'new_text': '<p>Text</p>',
            'new_envelope_xdr': 'update-xdr',
            'new_transaction_hash': distinct_hash(5510),
        }
        submit = {
            'start_at': start_at.isoformat(),
            'end_at': (start_at + timedelta(days=7, seconds=-1)).isoformat(),
            'new_envelope_xdr': 'submit-xdr',
            'new_transaction_hash': distinct_hash(5520),
        }
        cases = [
            ('put', '/api/proposal/{0}/'.format(proposal.id), update, 'new_title'),
            ('put', '/api/proposal/{0}/'.format(proposal.id), update, 'new_envelope_xdr'),
            ('post', '/api/proposal/{0}/submit/'.format(proposal.id), submit, 'new_envelope_xdr'),
        ]
        for method, url, payload, field in cases:
            with self.subTest(url=url, field=field), patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(
                OWNER_CHECK,
            ):
                response = self.post_raw_json(url, dict(payload, **{field: 'x' + SURROGATE}), method=method)

                self.assertEqual(response.status_code, 400)
                self.assertIn(field, response.json())

    def test_a_queue_slot_at_the_end_of_the_calendar_is_a_400(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(5600))
        Proposal.objects.filter(id=proposal.id).update(last_updated_at=timezone.now() - timedelta(days=30))

        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(OWNER_CHECK):
            response = self.client.post(
                '/api/proposal/{0}/submit/'.format(proposal.id),
                {
                    # The last Monday of year 9999; its week ends after the last representable date.
                    'start_at': '9999-12-27T00:00:00Z',
                    'end_at': '9999-12-31T23:59:59Z',
                    'new_envelope_xdr': 'submit-xdr',
                    'new_transaction_hash': distinct_hash(5610),
                },
                format='json',
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn('end_at', response.json())
