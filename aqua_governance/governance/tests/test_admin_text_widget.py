"""The admin's rich-text widget hands the stored text to the editor as JSON data."""
import json
import re

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase

from django_quill.quill import Quill

from aqua_governance.governance.forms import ProposalAdminForm
from aqua_governance.governance.tests._factories import make_general_proposal, patch_ice_circulating_supply
from aqua_governance.utils.widgets import CustomQuillWidget


SCRIPT_CLOSING_TEXT = '<p>a</p></script><script>window.marker = 1</script>'


def _quill(html):
    return Quill(json.dumps({'delta': '', 'html': html}))


def _json_element(output, element_id):
    match = re.search(r'<script id="{0}" type="application/json">(.*?)</script>'.format(element_id), output, re.S)
    return None if match is None else json.loads(match.group(1))


def _json_elements_read_by_the_editor(output):
    """The parsed content of each JSON element the editor script reads, by element id."""
    element_ids = re.findall(r"getElementById\('([^']+)'\)\.textContent", output)
    return {element_id: _json_element(output, element_id) for element_id in element_ids}


class AdminTextWidgetTests(SimpleTestCase):
    def test_the_template_keeps_the_text_inside_one_json_script_element(self):
        output = render_to_string('admin/widgets/quill_text_widget.html', {
            'id': 'id_text',
            'name': 'text',
            'config': '{"theme": "snow"}',
            'config_data': {'theme': 'snow'},
            'config_element_id': 'quill-config-id_text',
            'html_element_id': 'quill-html-id_text',
            'html': SCRIPT_CLOSING_TEXT,
        })

        self.assertNotIn('</script><script>window.marker', output)
        self.assertEqual(output.count('<script'), output.count('</script>'))
        self.assertEqual(_json_element(output, 'quill-html-id_text'), SCRIPT_CLOSING_TEXT)

    def test_the_editor_reads_the_text_and_the_config_from_the_json_elements(self):
        widget = CustomQuillWidget()
        output = widget.render('text', _quill('<p>plain</p>'), attrs={'id': 'id_text'})

        read = _json_elements_read_by_the_editor(output)
        self.assertCountEqual(read.values(), ['<p>plain</p>', widget.config])


class AdminProposalFormTextTests(TestCase):
    def test_the_proposal_form_renders_stored_texts_as_json_data(self):
        with patch_ice_circulating_supply():
            proposal = make_general_proposal(text=_quill(SCRIPT_CLOSING_TEXT), new_text=_quill(SCRIPT_CLOSING_TEXT))

        form = ProposalAdminForm(instance=proposal)
        for field_name in ('text', 'new_text'):
            output = str(form[field_name])
            self.assertNotIn('</script><script>window.marker', output)
            self.assertEqual(output.count('<script'), output.count('</script>'))
            self.assertIsNotNone(_json_element(output, 'quill-html-id_{0}'.format(field_name)), output)
