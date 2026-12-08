from django.forms.renderers import get_default_renderer
from django.forms.utils import flatatt
from django.utils.safestring import mark_safe

from django_quill.widgets import QuillWidget, json_encode

from aqua_governance.utils.rich_text import sanitize_proposal_html


class CustomQuillWidget(QuillWidget):

    def render(self, name, value, attrs=None, renderer=None):
        if renderer is None:
            renderer = get_default_renderer()
        if value is None:
            value = ''

        attrs = attrs or {}
        attrs['name'] = name
        if hasattr(value, 'quill'):
            attrs['quill'] = value.quill
            html = value.quill.html
        else:
            attrs['value'] = value
            html = value.html if hasattr(value, 'html') else ''
        final_attrs = self.build_attrs(self.attrs, attrs)
        # The template hands the config and the text to the editor through json_script
        # elements, which escape markup, so a stored text is read as data only.
        return mark_safe(renderer.render('admin/widgets/quill_text_widget.html', { # NOQA S703
            'final_attrs': flatatt(final_attrs),
            'id': final_attrs['id'],
            'name': final_attrs['name'],
            'config': json_encode(self.config),
            'config_data': self.config,
            'config_element_id': 'quill-config-{0}'.format(final_attrs['id']),
            'html_element_id': 'quill-html-{0}'.format(final_attrs['id']),
            'quill': final_attrs.get('quill', None),
            'value': final_attrs.get('value', None),
            'html': sanitize_proposal_html(html) if isinstance(html, str) else html,
        }))
