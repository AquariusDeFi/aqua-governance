import json

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Q

from django_quill.quill import Quill
from stellar_sdk import StrKey

from aqua_governance.governance.models import DaoContent, DaoProposal, DaoProposalTerm, Proposal
from aqua_governance.utils.memo import (
    MEMO_PREFIX,
    MEMO_SEPARATOR,
    PURPOSE_CREATE,
    create_memo_payload,
    field_digest,
    memo_digest,
)


TYPES = (Proposal.PROPOSAL_TYPE_GENERAL, Proposal.PROPOSAL_TYPE_ADD_ASSET, Proposal.PROPOSAL_TYPE_REMOVE_ASSET)


def content_hash(creator, proposal_type, title, html):
    if proposal_type not in TYPES:
        raise ValueError('Unknown DAO proposal type.')
    if StrKey.is_valid_contract(creator):
        # Contract owners use the same framing as G-addresses, with their canonical C-address.
        payload = MEMO_SEPARATOR.join(
            (
                MEMO_PREFIX,
                PURPOSE_CREATE,
                creator,
                proposal_type,
                field_digest(title),
                field_digest(html),
            ),
        )
    else:
        payload = create_memo_payload(proposed_by=creator, proposal_type=proposal_type, title=title, text_html=html)
    return memo_digest(payload).hex()


def quill(html):
    return Quill(json.dumps({'delta': {'ops': []}, 'html': html}))


def lock_content(digest):
    # The preimage and its first on-chain commitment may arrive concurrently, before either row exists.
    key = int.from_bytes(bytes.fromhex(digest)[:8], 'big', signed=True)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])


@transaction.atomic
def register_content(creator, proposal_type, title, html):
    digest = content_hash(creator, proposal_type, title, html)
    lock_content(digest)
    DaoContent.objects.get_or_create(digest=digest, defaults={'title': title, 'html': html})
    ids = DaoProposal.objects.filter(content_hash=digest).select_for_update().values_list('proposal_id', flat=True)
    rows = Proposal.objects.filter(pk__in=list(ids))
    if not settings.DAO_VOTING_ENABLED:
        rows = rows.exclude(dao__legacy_id=F('pk'), dao__linked_classic=True)
    rows.update(title=title, text=quill(html))
    return digest


def classic_vote_source():
    query = Q(dao__isnull=True)
    if not settings.DAO_VOTING_ENABLED:
        query |= Q(dao__legacy_id=F('pk'), dao__linked_classic=True)
    return query


def classic_proposals():
    return Proposal.objects.filter(classic_vote_source())


def is_shadow(dao):
    return not settings.DAO_VOTING_ENABLED and dao.linked_classic and dao.legacy_id == dao.proposal_id


def export_proposals(now, stage):
    if stage not in ('binding', 'cutover'):
        raise ValueError('Unknown DAO import stage.')
    rows = (
        Proposal.objects.filter(Q(dao__isnull=True) | Q(dao__legacy_id=F('pk'), dao__linked_classic=True)).filter(
            hide=False,
            draft=False,
            action=Proposal.NONE,
            proposal_status__in=[Proposal.DISCUSSION, Proposal.QUEUED],
        )
        .select_related('queue_slot', 'dao')
        .order_by('start_at', 'pk')
    )
    if stage == 'binding':
        rows = rows.filter(proposal_status=Proposal.QUEUED)
    if classic_proposals().filter(hide=False, draft=False, proposal_status=Proposal.VOTING).exists():
        raise ValueError('A Classic proposal is voting. Complete its vote before export.')
    for row in rows:
        if row.proposal_status == Proposal.DISCUSSION and row.last_updated_at + settings.EXPIRED_TIME <= now:
            continue
        kind = TYPES.index(row.proposal_type)
        start = None
        if row.proposal_status == Proposal.QUEUED:
            slot = getattr(row, 'queue_slot', None)
            if not slot or row.start_at != slot.start_at or row.end_at != slot.end_at or row.start_at <= now:
                raise ValueError(f'Legacy proposal {row.pk} has an inconsistent or started booking.')
            start = int(row.start_at.timestamp())
        if kind and not row.asset_contract_address:
            raise ValueError(f'Legacy proposal {row.pk} has no asset contract.')
        if start is not None and row.start_at.date().isoformat() == settings.DAO_RELEASE_WEEK:
            raise ValueError(f'Legacy proposal {row.pk} already occupies the release week.')
        digest = content_hash(row.proposed_by, row.proposal_type, row.title, row.text.html)
        dao = getattr(row, 'dao', None)
        if dao is not None:
            if dao.content_hash != digest or dao.content_version != row.version:
                raise ValueError(f'Legacy proposal {row.pk} content differs from its indexed DAO commitment.')
            if start is None and dao.status == 0:
                continue
            if dao.status != 0:
                term = DaoProposalTerm.objects.filter(contract_id=dao.contract_id).order_by('-ledger_id').first()
                if dao.status != 1 or start is None or not term or (term.starts, term.ends) != (
                    start, int(row.end_at.timestamp()) + 1,
                ):
                    raise ValueError(f'Legacy proposal {row.pk} differs from its prepaid DAO term.')
                continue
        yield {
            'legacy_id': row.pk,
            'creator': row.proposed_by,
            'proposal_type': kind,
            'content_hash': digest,
            'content_version': row.version,
            'actions': [{'asset': row.asset_contract_address, 'allowed': kind == 1}] if kind else [],
            'voting_starts': start,
        }
