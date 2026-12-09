from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


class NestingLimitedJSONParser(JSONParser):
    """Answers a body nested deeper than the decoder can recurse with a 400, like any other malformed JSON."""

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            return super().parse(stream, media_type, parser_context)
        except RecursionError:
            raise ParseError('JSON parse error - the body is nested too deeply.')
