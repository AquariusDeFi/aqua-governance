from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from stellar_sdk import SorobanServer, xdr

from aqua_governance.governance.dao.ledger import decode, operations
from aqua_governance.governance.dao.projection import advance_clock, project, publish_shadow
from aqua_governance.governance.models import DaoBallotChange, DaoCursor, DaoLedger, DaoProposalTerm


def cursor():
    deployment = settings.DAO_DEPLOYMENT_LEDGER
    if not settings.DAO_CONTRACT_ID or deployment < 1:
        raise ValueError('DAO contract and deployment ledger are required.')
    context = {
        'contract': settings.DAO_CONTRACT_ID,
        'network': settings.NETWORK_PASSPHRASE,
        'deployment': deployment,
    }
    row, _ = DaoCursor.objects.get_or_create(pk=1, defaults=dict(**context, ledger=deployment - 1))
    if any(getattr(row, k) != v for k, v in context.items()):
        raise ValueError('Persisted DAO cursor belongs to a different contract, network or deployment.')
    return row


def checked_rpc(url):
    server = SorobanServer(url)
    if server.get_network().passphrase != settings.NETWORK_PASSPHRASE:
        raise ValueError('DAO RPC network passphrase mismatch.')
    return server


def record_changes(close, operation):
    for key, proposal_id, state in operation.changes:
        if key == 'Proposal':
            DaoProposalTerm.objects.update_or_create(contract_id=proposal_id, ledger=close, defaults={
                'starts': state['voting_starts'], 'ends': state['voting_ends'], 'status': state['status'],
            })
    for topic, data in operation.events:
        if topic[0] == 'voted':
            DaoBallotChange.objects.update_or_create(contract_id=topic[1], voter=data[0].address, ledger=close,
                                                     defaults={'amounts': [str(n) for n in data[1:]]})


@transaction.atomic
def apply(row, tip):
    state = DaoCursor.objects.select_for_update().get(pk=cursor().pk)
    meta, previous, close = decode(row)
    if row.sequence > state.ledger and (
        row.sequence != state.ledger + 1 or (state.ledger_hash and previous != state.ledger_hash)
    ):
        raise ValueError('Discontinuous DAO ledger chain.')
    if row.sequence == state.ledger and state.ledger_hash != row.hash:
        raise ValueError('Conflicting replayed ledger hash.')
    last = DaoLedger.objects.order_by('-sequence').first()
    if last and row.sequence <= last.sequence:
        if not DaoLedger.objects.filter(sequence=row.sequence, ledger_hash=row.hash).exists():
            raise ValueError('Conflicting archived DAO ledger.')
        return False
    if row.sequence != (last.sequence + 1 if last else state.deployment) or (last and previous != last.ledger_hash):
        raise ValueError('Replay DAO history from the configured deployment ledger.')
    history = DaoLedger.objects.create(sequence=row.sequence, ledger_hash=row.hash, closed_at=close)
    if row.sequence > state.ledger:
        publish_shadow()
    deployed = False
    for operation in operations(meta, state.contract):
        if row.sequence > state.ledger:
            project(operation, row.sequence, close)
        record_changes(history, operation)
        deployed |= operation.deployed
    if row.sequence == state.deployment and not deployed:
        raise ValueError('Configured DAO contract was not created in the deployment ledger.')
    if row.sequence <= state.ledger:
        return False
    advance_clock(close)
    state.ledger, state.ledger_hash = row.sequence, row.hash
    state.observed_tip, state.checked_at = max(tip, state.observed_tip), timezone.now()
    state.save()
    return True


def sync():
    row = cursor()
    live = checked_rpc(settings.SOROBAN_RPC_URL)
    health = live.get_health()
    last = DaoLedger.objects.order_by('-sequence').first()
    start = min(row.ledger + 1, last.sequence + 1 if last else row.deployment)
    tip = health.latest_ledger
    if start > tip:
        if row.ledger != tip:
            raise ValueError('DAO RPC is behind the stored cursor.')
        with transaction.atomic():
            DaoCursor.objects.select_for_update().get(pk=row.pk)
            publish_shadow()
            DaoCursor.objects.filter(pk=row.pk, ledger=tip).update(checked_at=timezone.now(), observed_tip=tip)
        return 0
    source = live
    if start < health.oldest_ledger:
        if not settings.DAO_ARCHIVE_RPC_URL:
            raise ValueError(
                f'RPC retention gap at ledger {start}. Configure the full-history RPC or replay an archive.',
            )
        source = checked_rpc(settings.DAO_ARCHIVE_RPC_URL)
    limit = min(settings.DAO_LEDGER_BATCH_SIZE, tip - start + 1)
    if limit <= 0:
        raise ValueError('A positive DAO ledger batch size is required.')
    records = source.get_ledgers(start_ledger=start, limit=limit).ledgers
    if not records or records[0].sequence != start:
        raise ValueError(f'DAO ledger source could not provide ledger {start}.')
    return sum(apply(record, tip) for record in records)


def replay_batch(binary):
    batch = xdr.LedgerCloseMetaBatch.from_xdr_bytes(binary)
    start, end = batch.start_sequence.uint32, batch.end_sequence.uint32
    if len(batch.ledger_close_metas) != end - start + 1:
        raise ValueError('Invalid ledger archive range.')
    seen = 0
    for sequence, meta in enumerate(batch.ledger_close_metas, start):
        if sequence < settings.DAO_DEPLOYMENT_LEDGER:
            continue
        entry = meta.v2.ledger_header
        seen += apply(
            SimpleNamespace(sequence=sequence, hash=entry.hash.hash.hex(), metadata_xdr=meta.to_xdr()), end,
        )
    return seen
