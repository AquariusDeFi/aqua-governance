"""The HTML a proposal text may carry.

The allow-list is what the proposal editors produce: Quill paragraphs, headings, inline
formatting, links, ordered and bullet lists, block quotes, code blocks, indentation and
alignment classes, text colours and alignment as inline styles, and images, which older
texts carry. Everything else is removed: other elements, every event-handler attribute,
and links or images whose URL scheme is not listed.
"""
import re

import nh3


ALLOWED_TAGS = {
    'a', 'b', 'blockquote', 'br', 'code', 'div', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'i', 'img', 'li', 'ol', 'p', 'pre', 's', 'span', 'strike', 'strong', 'sub', 'sup', 'u', 'ul',
}

ALLOWED_ATTRIBUTES = {
    '*': {'class', 'style'},
    'a': {'href', 'rel'},
    'img': {'alt', 'height', 'src', 'width'},
}

# Attributes the editor writes with a fixed set of values.
ALLOWED_ATTRIBUTE_VALUES = {
    'a': {'target': {'_blank'}},
    'div': {'spellcheck': {'false'}},
    'li': {'data-list': {'bullet', 'checked', 'ordered', 'unchecked'}},
    'span': {'contenteditable': {'false'}},
}

URL_SCHEMES = {'data', 'http', 'https', 'mailto', 'sms', 'tel'}

CLASS_NAME_RE = re.compile(r'ql-[a-z0-9-]+\Z')
STYLE_DECLARATION_RE = re.compile(
    r'\s*(?:background-color|color|text-align)\s*:\s*[#a-z0-9(),./%\s-]+\Z',
    re.IGNORECASE,
)
DATA_IMAGE_RE = re.compile(r'data:image/(?:gif|jpeg|png|webp);base64,', re.IGNORECASE)


def _filter_attribute(element, attribute, value):
    """Keep an attribute value as written, or drop the attribute (``None``)."""
    if attribute == 'class':
        return value if all(CLASS_NAME_RE.match(name) for name in value.split()) else None
    if attribute == 'style':
        declarations = [declaration for declaration in value.split(';') if declaration.strip()]
        return value if all(STYLE_DECLARATION_RE.match(declaration) for declaration in declarations) else None
    if attribute in ('href', 'src') and value.strip().lower().startswith('data:'):
        return value if element == 'img' and DATA_IMAGE_RE.match(value.strip()) else None
    return value


def sanitize_proposal_html(html: str) -> str:
    """The proposal HTML with everything outside the allow-list removed.

    Markup inside the allow-list comes back unchanged, so for editor output the result
    equals the input.
    """
    return nh3.clean(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        tag_attribute_values=ALLOWED_ATTRIBUTE_VALUES,
        url_schemes=URL_SCHEMES,
        attribute_filter=_filter_attribute,
        link_rel=None,
    )
