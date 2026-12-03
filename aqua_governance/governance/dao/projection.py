from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.conf import settings
from django.db.models import F

from aqua_governance.governance.dao.content import TYPES, content_hash, is_shadow, lock_content, quill
from aqua_governance.governance.models import (
    AssetToken,
    DaoBallot,
    DaoContent,
    DaoProposal,
    HistoryProposal,
    Proposal,
    ProposalQueueSlot,
)


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def tokens(value):
    # Construct the decimal exactly, including all 39 possible u128 digits.
    return Decimal(f'{int(value)}e-7')


def update_proposal(row, fields):
    if is_shadow(row):
        if 'text' in fields:
            fields['text'] = fields['text'].json_string
        row.shadow_fields.update(fields)
        row.save(update_fields=['shadow_fields'])
    else:
        Proposal.objects.filter(pk=row.proposal_id).update(**fields)


def publish_shadow():
    if not settings.DAO_VOTING_ENABLED:
        return
    for row in DaoProposal.objects.select_for_update().exclude(shadow_fields={}).select_related('proposal'):
        fields = row.shadow_fields
        proposal = row.proposal
        if row.content_version != proposal.version or row.content_hash != content_hash(
            proposal.proposed_by, proposal.proposal_type, proposal.title, proposal.text.html,
        ):
            raise ValueError(f'Legacy proposal {row.legacy_id} content differs from its indexed DAO commitment.')
        if proposal.proposal_status == Proposal.QUEUED and (
            row.status != 1 or not proposal.start_at or not fields.get('start_at')
            or proposal.start_at != datetime.fromisoformat(fields['start_at'].replace('Z', '+00:00'))
            or proposal.end_at != datetime.fromisoformat(fields['end_at'].replace('Z', '+00:00'))
        ):
            raise ValueError(f'Legacy proposal {row.legacy_id} has an unconfirmed prepaid DAO term.')
        # The confirmed Classic preimage already has the verified contract hash.
        fields.pop('title', None)
        fields.pop('text', None)
        Proposal.objects.filter(pk=proposal.pk).update(**fields)
        if row.status == 1 and fields.get('start_at'):
            ProposalQueueSlot.objects.update_or_create(
                proposal=proposal, defaults={'start_at': fields['start_at'], 'end_at': fields['end_at']},
            )
        else:
            ProposalQueueSlot.objects.filter(proposal=proposal).delete()
        row.shadow_fields = {}
        row.save(update_fields=['shadow_fields'])


def project_state(contract_id, state, legacy, actions, now):
    row = DaoProposal.objects.select_related('proposal').filter(contract_id=contract_id).first()
    digest = state['content_hash'].hex()
    creator = state['creator'].address
    kind = TYPES[state['proposal_type']]
    lock_content(digest)
    metadata = DaoContent.objects.filter(digest=digest).first()
    proposal = row.proposal if row else None
    if row:
        if legacy is not None and legacy != row.legacy_id:
            raise ValueError('Conflicting legacy ID.')
    elif legacy is not None:
        proposal = Proposal.objects.select_for_update(of=('self',)).filter(pk=legacy, dao__isnull=True).first()
        if proposal and (
            proposal.proposed_by != creator
            or proposal.proposal_type != kind
            or (settings.DAO_VOTING_ENABLED and (
                proposal.version != state['content_version']
                or content_hash(creator, kind, proposal.title, proposal.text.html) != digest
            ))
        ):
            raise ValueError(f'Legacy proposal {legacy} differs from imported content.')
        if proposal and actions and proposal.asset_contract_address != actions[0]['asset'].address:
            raise ValueError(f'Legacy proposal {legacy} differs from imported asset.')
    linked_classic = proposal is not None
    if proposal is None:
        # Chain data must not invoke the Classic creation hook (supply HTTP call and vote issuers).
        (proposal,) = Proposal.objects.bulk_create([Proposal(title='', text=quill(''), proposed_by=creator)])
    if not row:
        row = DaoProposal(proposal=proposal, contract_id=contract_id, legacy_id=legacy, linked_classic=linked_classic)
    changed = bool(row.content_hash and row.content_version != state['content_version'])
    if changed and not is_shadow(row):
        HistoryProposal.objects.create(
            proposal=proposal,
            version=proposal.version,
            title=proposal.title,
            text=proposal.text,
            created_at=proposal.last_updated_at,
        )
    fields = {
        'proposed_by': creator,
        'proposal_type': kind,
        'version': state['content_version'],
        'created_at': timestamp(state['created_at']),
        'last_updated_at': timestamp(state['last_content_update_at']),
    }
    if changed or metadata:
        fields.update(title=metadata.title if metadata else '', text=quill(metadata.html if metadata else ''))
    row.content_hash, row.content_version, row.status = digest, state['content_version'], state['status']
    row.quorum_bps = state['quorum_pct']
    row.epoch_supply = state['supply_at_t']['value'] if state['supply_at_t'] is not None else None
    if actions is not None:
        row.actions = [{'asset': a['asset'].address, 'allowed': a['allowed']} for a in actions]
    start, end = state['voting_starts'], state['voting_ends']
    if end:
        fields.update(start_at=timestamp(start), end_at=timestamp(end - 1))
    if row.status == 0:
        fields['proposal_status'] = Proposal.DISCUSSION
    elif row.status == 1:
        fields['proposal_status'] = Proposal.QUEUED if now < start else Proposal.VOTING
    elif row.status in (2, 3, 5):
        fields['proposal_status'] = Proposal.VOTED
    else:
        raise ValueError(f'Unknown committed proposal status {row.status}.')
    if row.actions:
        fields['asset_contract_address'] = row.actions[0]['asset']
        token, _ = AssetToken.objects.get_or_create(contract_address=row.actions[0]['asset'])
        fields['asset_token_id'] = token.pk
        fields['onchain_execution_status'] = {
            2: Proposal.ONCHAIN_EXECUTION_SUCCESS,
            3: Proposal.ONCHAIN_EXECUTION_SKIPPED,
        }.get(row.status, Proposal.ONCHAIN_EXECUTION_PENDING)
    fields['ice_circulating_supply'] = tokens(int(row.epoch_supply or 0) + int(row.added_supply or 0))
    row.save()
    update_proposal(row, fields)
    if is_shadow(row):
        return
    if end and row.status == 1:
        ProposalQueueSlot.objects.update_or_create(
            proposal=proposal,
            defaults={
                'start_at': fields['start_at'],
                'end_at': fields['end_at'],
            },
        )
    else:
        ProposalQueueSlot.objects.filter(proposal=proposal).delete()


def project(operation, sequence, now):
    legacy = {
        d[0]: t[1]
        for t, d in operation.events
        if t[0]
        in (
            'legacy_discussion_imported',
            'legacy_booking_imported',
        )
    }
    actions = {i: value for k, i, value in operation.changes if k == 'ProposalActions'}
    for key, proposal_id, state in operation.changes:
        if key == 'Proposal':
            project_state(proposal_id, state, legacy.get(proposal_id), actions.get(proposal_id), now)
    for key, proposal_id, tally in operation.changes:
        if key == 'ProposalTally':
            row = DaoProposal.objects.get(contract_id=proposal_id)
            row.added_supply = tally['added_supply']
            row.save(update_fields=['added_supply'])
            update_proposal(row, {
                'vote_for_result': tokens(tally['votes_for']),
                'vote_against_result': tokens(tally['votes_against']),
                'vote_abstain_result': tokens(tally['votes_abstain']),
                'ice_circulating_supply': tokens(int(row.epoch_supply or 0) + row.added_supply),
            })
    for topic, data in operation.events:
        name = topic[0]
        if name not in ('voted', 'proposal_finalized', 'proposal_executed', 'asset_action'):
            continue
        row = DaoProposal.objects.get(contract_id=topic[1])
        if name == 'voted':
            voter, votes_for, against, abstain, base, added = data
            if not (votes_for or against or abstain):
                DaoBallot.objects.filter(proposal=row, voter=voter.address).delete()
            else:
                DaoBallot.objects.update_or_create(
                    proposal=row,
                    voter=voter.address,
                    defaults={
                        'votes_for': votes_for,
                        'votes_against': against,
                        'votes_abstain': abstain,
                        'base': base,
                        'added': added,
                        'ledger': sequence,
                    },
                )
        elif name == 'proposal_finalized':
            row.outcome = {'Passed': 'ACCEPTED', 'Rejected': 'REJECTED', 'NoQuorum': 'NO_QUORUM'}[data[0][0]]
            row.save(update_fields=['outcome'])
        elif name == 'asset_action':
            AssetToken.objects.update_or_create(
                contract_address=data[0].address,
                defaults={
                    'whitelisted': data[1],
                    'last_execution_at': timestamp(now),
                },
            )
        else:
            update_proposal(row, {'onchain_execution_tx_hash': operation.transaction_hash})


def advance_clock(now):
    current = timestamp(now)
    proposals = Proposal.objects.all()
    if not settings.DAO_VOTING_ENABLED:
        proposals = proposals.exclude(dao__legacy_id=F('pk'), dao__linked_classic=True)
    proposals.filter(
        dao__status=0, proposal_status=Proposal.DISCUSSION, last_updated_at__lte=current - timedelta(days=30),
    ).update(proposal_status=Proposal.EXPIRED)
    proposals.filter(dao__status=1, proposal_status=Proposal.QUEUED, start_at__lte=current).update(
        proposal_status=Proposal.VOTING,
    )
