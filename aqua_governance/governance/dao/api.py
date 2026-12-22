from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import F

from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from stellar_sdk import StrKey

from aqua_governance.governance.asset_tokens import derive_asset_contract_address
from aqua_governance.governance.dao.content import TYPES, is_shadow, register_content
from aqua_governance.governance.models import DaoBallot, DaoProposal, ProposalQueueSlot
from aqua_governance.governance.proposal_queue import validate_weekly_queue_slot
from aqua_governance.governance.serializer_fields import QuillField


class ProposalRepresentation:
    def to_representation(self, instance):
        values = super().to_representation(instance)
        dao = values.get('dao')
        if dao is None or is_shadow(instance.dao):
            values.pop('dao', None)
        elif dao['quorum_bps'] is not None:
            values['percent_for_quorum'] = dao['quorum_bps'] / 100
        return values


class ProposalDataSerializer(serializers.ModelSerializer):
    class Meta:
        model = DaoProposal
        fields = (
            'contract_id',
            'legacy_id',
            'content_hash',
            'content_version',
            'status',
            'outcome',
            'actions',
            'quorum_bps',
            'epoch_supply',
            'added_supply',
        )


class BallotSerializer(serializers.ModelSerializer):
    class Meta:
        model = DaoBallot
        fields = ('voter', 'votes_for', 'votes_against', 'votes_abstain', 'base', 'added', 'ledger')


def ballot_page(view, proposal):
    params = view.request.query_params
    rows = proposal.ballots.all()
    voter = params.get('voter') or params.get('owner_public_key')
    if voter:
        rows = rows.filter(voter=voter)
    requested = params.get('ordering', 'voter')
    key = requested.lstrip('-')
    order = {'created_at': 'ledger', 'account_issuer': 'voter', 'amount': 'total'}.get(key, key)
    if order == 'total':
        rows = rows.annotate(total=F('votes_for') + F('votes_against') + F('votes_abstain'))
    if order not in ('total', 'voter', 'ledger', 'votes_for', 'votes_against', 'votes_abstain'):
        order = 'voter'
    rows = rows.order_by(('-' if requested.startswith('-') else '') + order, 'voter')
    return view.get_paginated_response(BallotSerializer(view.paginate_queryset(rows), many=True).data)


class ContentSerializer(serializers.Serializer):
    proposed_by = serializers.CharField(max_length=56)
    proposal_type = serializers.ChoiceField(choices=TYPES, default=TYPES[0])
    title = serializers.CharField(max_length=256, trim_whitespace=False)
    text = QuillField()

    def validate_proposed_by(self, value):
        if not (StrKey.is_valid_ed25519_public_key(value) or StrKey.is_valid_contract(value)):
            raise ValidationError('A canonical account or contract address is required.')
        return value


class BookingSerializer(serializers.Serializer):
    start_at = serializers.DateTimeField()
    end_at = serializers.DateTimeField()


def content_response(data, proposal=None, asset=False):
    if proposal is not None and not hasattr(proposal, 'dao'):
        return Response({'detail': 'The Classic proposal must be imported before editing.'}, status=409)
    payload = dict(data.items())
    if proposal is not None:
        payload.update(proposed_by=proposal.proposed_by, proposal_type=proposal.proposal_type)
        for key in ('title', 'text'):
            if 'new_' + key in payload:
                payload[key] = payload['new_' + key]
    serializer = ContentSerializer(data=payload)
    serializer.is_valid(raise_exception=True)
    parsed = serializer.validated_data
    if proposal is None and (parsed['proposal_type'] != TYPES[0]) != asset:
        raise ValidationError({'proposal_type': 'Select the endpoint for this proposal type.'})
    actions = []
    if asset:
        try:
            address = derive_asset_contract_address(
                asset_code=payload.get('asset_code'), asset_issuer=payload.get('asset_issuer'),
                asset_contract_address=payload.get('asset_contract_address'),
            )
        except ValueError as exc:
            raise ValidationError({'asset_contract_address': str(exc)}) from exc
        actions = [{'asset': address, 'allowed': parsed['proposal_type'] == TYPES[1]}]
    digest = register_content(parsed['proposed_by'], parsed['proposal_type'], parsed['title'], parsed['text'].html)
    result = {
        'contract': settings.DAO_CONTRACT_ID,
        'method': 'create_proposal',
        'creator': parsed['proposed_by'],
        'proposal_type': TYPES.index(parsed['proposal_type']),
        'content_hash': digest,
        'actions': actions,
    }
    if proposal is not None:
        result.pop('actions')
        result.update(
            method='update_proposal_content',
            proposal_id=proposal.dao.contract_id,
            expected_version=proposal.dao.content_version,
            new_content_hash=digest,
        )
    return Response(result)


def booking_response(data, proposal):
    if not hasattr(proposal, 'dao'):
        return Response({'detail': 'The Classic proposal must be imported before booking.'}, status=409)
    payload = dict(data.items())
    for name in ('start_at', 'end_at'):
        if name not in payload and 'new_' + name in payload:
            payload[name] = payload['new_' + name]
    serializer = BookingSerializer(data=payload)
    serializer.is_valid(raise_exception=True)
    start, end = serializer.validated_data['start_at'], serializer.validated_data['end_at']
    try:
        validate_weekly_queue_slot(start, end)
    except DjangoValidationError as exc:
        raise ValidationError(exc.message_dict) from exc
    if ProposalQueueSlot.objects.filter(start_at=start).exclude(proposal=proposal).exists():
        return Response({'code': 'proposal_queue_slot_conflict'}, status=409)
    return Response(
        {
            'contract': settings.DAO_CONTRACT_ID,
            'method': 'activate_proposal',
            'proposal_id': proposal.dao.contract_id,
            'creator': proposal.proposed_by,
            'expected_content_hash': proposal.dao.content_hash,
            'expected_version': proposal.dao.content_version,
            'voting_starts': int(start.timestamp()),
        },
    )
