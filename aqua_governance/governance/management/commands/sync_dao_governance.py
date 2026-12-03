import gzip
from pathlib import Path

from django.core.management.base import BaseCommand

from aqua_governance.governance.dao.indexer import replay_batch, sync


class Command(BaseCommand):
    help = 'Apply a contiguous DAO ledger batch or replay a Galexie LedgerCloseMetaBatch XDR file.'

    def add_arguments(self, parser):
        parser.add_argument('--archive-file', type=Path)

    def handle(self, *args, **options):
        path = options['archive_file']
        if path:
            opener = gzip.open if path.suffix == '.gz' else open
            with opener(path, 'rb') as stream:
                count = replay_batch(stream.read())
        else:
            count = sync()
        self.stdout.write(f'Applied {count} ledgers.')
