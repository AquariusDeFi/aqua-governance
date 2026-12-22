import hashlib
import json

from django.conf import settings
from django.db.models import OuterRef, Subquery

from rest_framework.exceptions import APIException, ValidationError
from rest_framework.generics import GenericAPIView

from aqua_governance.governance.models import DaoBallotChange, DaoCursor, DaoLedger, DaoProposalTerm
from aqua_governance.governance.pagination import CustomPageNumberPagination


class SampleUnavailable(APIException):
    status_code = 503
    default_detail = 'The requested DAO sample is outside verified ledger coverage.'


class DaoVoteSnapshot(GenericAPIView):
    pagination_class = CustomPageNumberPagination

    def get(self, request):
        try:
            at = int(request.query_params['at'])
        except (KeyError, ValueError):
            raise ValidationError({'at': 'A Unix timestamp is required.'})
        if not 0 <= at < 2 ** 63:
            raise ValidationError({'at': 'The timestamp is outside the supported range.'})
        state = DaoCursor.objects.filter(pk=1, contract=settings.DAO_CONTRACT_ID, network=settings.NETWORK_PASSPHRASE,
                                         deployment=settings.DAO_DEPLOYMENT_LEDGER).first()
        if not state:
            raise SampleUnavailable()
        ledgers = DaoLedger.objects.filter(sequence__lte=state.ledger)
        close = ledgers.filter(closed_at__lte=at).order_by('-sequence').first()
        if close is None or not ledgers.filter(closed_at__gte=at).exists():
            raise SampleUnavailable()
        terms = DaoProposalTerm.objects.filter(ledger_id__lte=close.sequence)
        latest = terms.filter(contract_id=OuterRef('contract_id')).order_by('-ledger_id').values('pk')[:1]
        active = list(terms.filter(pk=Subquery(latest), starts__lte=close.closed_at, ends__gt=close.closed_at,
                                   status=1).values_list('contract_id', flat=True)[:2])
        if len(active) > 1:
            raise SampleUnavailable('More than one DAO proposal occupies this voting term.')
        fields = ('votes_for', 'votes_against', 'votes_abstain', 'base', 'added')
        proposal_id = active[0] if active else None
        rows = []
        if active:
            changes = DaoBallotChange.objects.filter(contract_id=proposal_id, ledger_id__lte=close.sequence)
            for change in changes.order_by('voter', '-ledger_id').distinct('voter'):
                if any(int(n) for n in change.amounts[:3]):
                    rows.append({'voter': change.voter, **dict(zip(fields, change.amounts))})
        binding = {
            'network_id': hashlib.sha256(state.network.encode()).hexdigest(),
            'contract_id': state.contract, 'proposal_id': proposal_id,
            'ledger': {'sequence': close.sequence, 'hash': close.ledger_hash, 'closed_at': close.closed_at},
        }
        digest = hashlib.sha256(json.dumps({**binding, 'results': rows}, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        response = self.get_paginated_response(self.paginate_queryset(rows))
        response.data.update(**binding, view_id=digest)
        return response
