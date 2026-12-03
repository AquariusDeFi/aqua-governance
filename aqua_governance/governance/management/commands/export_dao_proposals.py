import json

from django.core.management.base import BaseCommand
from django.utils import timezone

from aqua_governance.governance.dao.content import export_proposals


class Command(BaseCommand):
    help = 'Export confirmed Classic discussions and future bookings for operator import.'

    def add_arguments(self, parser):
        parser.add_argument('--stage', choices=('binding', 'cutover'), required=True)

    def handle(self, *args, **options):
        self.stdout.write(json.dumps(list(export_proposals(timezone.now(), options['stage'])), indent=2))
