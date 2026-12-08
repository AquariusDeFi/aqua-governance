"""Proposal text markup: accepted on write only within the allow-list, served through it.

The payment memo commits to the exact text, so a text with markup outside the allow-list
is refused before payment rather than rewritten.  Texts stored earlier are served through
the same allow-list.
"""
import json
import re
from unittest.mock import patch

from django.test import TestCase

from rest_framework.test import APIClient

from django_quill.quill import Quill

from aqua_governance.governance.models import HistoryProposal, Proposal
from aqua_governance.governance.tests._factories import (
    DEFAULT_PROPOSED_BY,
    distinct_hash,
    make_general_proposal,
    patch_ice_circulating_supply,
)
from aqua_governance.utils.widgets import CustomQuillWidget


INSPECT_ENVELOPE = 'aqua_governance.governance.serializers_v2.inspect_envelope'
OWNER_CHECK = 'aqua_governance.governance.views.ProposalViewSet._reject_declared_owner_mismatch'

# What the proposal editor (Quill 2) writes: headings, inline formats, a link, both list
# kinds, an indented and a centred paragraph, a block quote and a code block.
EDITOR_HTML = (
    '<h2>Summary</h2>'
    '<p><strong>Bold</strong>, <em>italic</em>, <u>underlined</u>, <s>struck</s>, '
    'x<sub>1</sub> and y<sup>2</sup>, &lt;escaped&gt; &amp; "quoted".</p>'
    '<p><a href="https://aqua.network/" rel="noopener noreferrer" target="_blank">A link</a></p>'
    '<ol><li data-list="ordered"><span class="ql-ui" contenteditable="false"></span>First</li>'
    '<li data-list="bullet" class="ql-indent-1"><span class="ql-ui" contenteditable="false"></span>Second</li></ol>'
    '<p class="ql-indent-2">Indented</p>'
    '<p style="text-align: center;">Centred</p>'
    '<blockquote>Quoted</blockquote>'
    '<div class="ql-code-block-container" spellcheck="false"><div class="ql-code-block">a &lt; b</div></div>'
    '<p><br></p>'
)

SCRIPTED_HTML = (
    '<p onclick="window.marker = 1">Body</p>'
    '<img src="x" onerror="window.marker = 2">'
    '<a href="javascript:window.marker = 3">link</a>'
    '<script>window.marker = 4</script>'
)
SCRIPTED_HTML_SANITIZED = '<p>Body</p><img src="x"><a>link</a>'


def _quill(html):
    return Quill(json.dumps({'delta': '', 'html': html}))


class ProposalTextMarkupBase(TestCase):
    def setUp(self):
        super().setUp()
        self.ice_supply_patcher = patch_ice_circulating_supply()
        self.ice_supply_patcher.start()
        self.addCleanup(self.ice_supply_patcher.stop)
        self.client = APIClient()

    def post_create(self, text, index):
        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE):
            return self.client.post(
                '/api/proposal/',
                {
                    'proposed_by': DEFAULT_PROPOSED_BY,
                    'title': 'Markup proposal {0}'.format(index),
                    'text': text,
                    'transaction_hash': distinct_hash(index),
                    'envelope_xdr': 'create-xdr',
                    'discord_username': 'tester',
                },
                format='json',
            )


class ProposalTextWriteTests(ProposalTextMarkupBase):
    def test_a_create_with_markup_outside_the_allow_list_is_refused(self):
        response = self.post_create(SCRIPTED_HTML, 2000)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('text', response.data)
        self.assertFalse(Proposal.objects.filter(transaction_hash=distinct_hash(2000)).exists())

    def test_an_update_with_markup_outside_the_allow_list_is_refused(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(2010))

        with patch(INSPECT_ENVELOPE, return_value=Proposal.FINE), patch(OWNER_CHECK):
            response = self.client.put(
                '/api/proposal/{0}/'.format(proposal.id),
                {
                    'new_title': 'Updated title',
                    'new_text': SCRIPTED_HTML,
                    'new_transaction_hash': distinct_hash(2011),
                    'new_envelope_xdr': 'update-xdr',
                },
                format='json',
            )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('new_text', response.data)
        proposal.refresh_from_db()
        self.assertEqual(proposal.action, Proposal.NONE)
        self.assertIsNone(proposal.new_transaction_hash)

    def test_editor_markup_is_accepted_and_stored_unchanged(self):
        response = self.post_create(EDITOR_HTML, 2020)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Proposal.objects.get(id=response.data['id']).text.html, EDITOR_HTML)
        self.assertEqual(response.data['text'], EDITOR_HTML)


class ProposalTextReadTests(ProposalTextMarkupBase):
    def test_stored_texts_are_served_through_the_allow_list(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(2030), text=_quill(SCRIPTED_HTML))
        HistoryProposal.objects.create(
            version=1,
            title='Earlier version',
            text=_quill(SCRIPTED_HTML),
            transaction_hash=distinct_hash(2031),
            envelope_xdr='earlier-xdr',
            proposal=proposal,
            created_at=proposal.created_at,
        )

        detail = self.client.get('/api/proposal/{0}/'.format(proposal.id))
        listing = self.client.get('/api/proposal/')

        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data['text'], SCRIPTED_HTML_SANITIZED)
        self.assertEqual(detail.data['history_proposal'][0]['text'], SCRIPTED_HTML_SANITIZED)
        listed = [row for row in listing.data['results'] if row['id'] == proposal.id]
        self.assertEqual(listed[0]['text'], SCRIPTED_HTML_SANITIZED)
        # The stored text, which the payment memo committed to, is left as it was.
        proposal.refresh_from_db()
        self.assertEqual(proposal.text.html, SCRIPTED_HTML)

    def test_the_admin_editor_receives_the_text_through_the_allow_list(self):
        proposal = make_general_proposal(transaction_hash=distinct_hash(2040), text=_quill(SCRIPTED_HTML))

        output = CustomQuillWidget().render('text', proposal.text, attrs={'id': 'id_text'})

        data = re.search(r'<script id="quill-html-id_text" type="application/json">(.*?)</script>', output, re.S)
        self.assertIsNotNone(data, output)
        self.assertEqual(json.loads(data.group(1)), SCRIPTED_HTML_SANITIZED)
