from typing import Optional

from django.db.models import Exists, OuterRef, Prefetch
from rest_framework.exceptions import ValidationError
from rest_framework.filters import BaseFilterBackend, OrderingFilter

from aqua_governance.governance.dao.content import classic_proposals, classic_vote_source
from aqua_governance.governance.models import DaoBallot, Proposal, LogVote
from aqua_governance.governance.vote_eligibility import eligible_votes

ACTIVE_QUERY_VALUES = {'1', 'true', 'yes', 'on'}


def is_active_vote_query(request) -> bool:
    active_value = request.query_params.get('active')
    if active_value is None:
        return False
    return active_value.strip().lower() in ACTIVE_QUERY_VALUES


def build_logvote_prefetch(request, public_key: Optional[str] = None) -> Prefetch:
    queryset = eligible_votes(LogVote.objects.filter(proposal__in=classic_proposals()))
    if public_key:
        queryset = queryset.filter(account_issuer=public_key)
    if is_active_vote_query(request):
        queryset = queryset.filter(claimed=False)
    return Prefetch('logvote_set', queryset.order_by('-created_at'))


def apply_vote_owner_queryset_filters(queryset, request, public_key: Optional[str] = None):
    votes = eligible_votes(LogVote.objects.filter(proposal_id=OuterRef('pk')))
    if public_key:
        votes = votes.filter(account_issuer=public_key)
    if is_active_vote_query(request):
        votes = votes.filter(claimed=False)
    ballots = DaoBallot.objects.filter(proposal__proposal_id=OuterRef('pk'))
    if public_key:
        ballots = ballots.filter(voter=public_key)
    if is_active_vote_query(request):
        ballots = ballots.filter(proposal__status=1)
    classic = classic_vote_source()
    return queryset.filter((classic & Exists(votes)) | (~classic & Exists(ballots)))


class NulQueryParamFilterBackend(BaseFilterBackend):
    """Answers 400 to a query parameter that contains a NUL character, which PostgreSQL text cannot hold."""

    def filter_queryset(self, request, queryset, view):
        for name, values in request.query_params.lists():
            if any('\x00' in value for value in values):
                raise ValidationError({name: 'Null characters are not allowed.'})
        return queryset


class ModelFieldOrderingFilter(OrderingFilter):
    """Orders by the serializer fields that are columns of the model; other names are ignored."""

    def get_default_valid_fields(self, queryset, view, context=None):
        columns = {field.name for field in queryset.model._meta.concrete_fields}
        fields = super().get_default_valid_fields(queryset, view, context or {})
        return [(name, label) for name, label in fields if name in columns]


class HideFilterBackend(BaseFilterBackend):  # TODO: remove it
    def filter_queryset(self, request, queryset, view):
        hide_value = request.query_params.get('hide')

        if not hide_value or hide_value == 'false':
            return queryset.filter(hide=False)

        if hide_value == 'true':
            return queryset.filter(hide=True)

        if hide_value == 'all':
            return queryset

        return queryset.filter(hide=False)


class ProposalStatusFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        status_value = request.query_params.get('status')

        if status_value == 'discussion':
            return queryset.filter(proposal_status=Proposal.DISCUSSION)

        if status_value == 'voting':
            return queryset.filter(proposal_status=Proposal.VOTING)

        if status_value == 'voted':
            return queryset.filter(proposal_status=Proposal.VOTED)

        if status_value == 'expired':
            return queryset.filter(proposal_status=Proposal.EXPIRED)

        if status_value == 'queued':
            return queryset.filter(proposal_status=Proposal.QUEUED)

        return queryset


class ProposalOwnerFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        public_key = request.query_params.get('owner_public_key')

        if public_key:
            return queryset.filter(proposed_by=public_key)

        return queryset


ASSET_PROPOSAL_TYPE_SHORTCUT = 'ASSET'


class ProposalTypeFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        raw_values = request.query_params.getlist('proposal_type')
        if not raw_values:
            raw_value = request.query_params.get('proposal_types')
            if raw_value:
                raw_values = [raw_value]

        proposal_types = []
        for raw_value in raw_values:
            for value in raw_value.split(','):
                normalized = value.strip().upper()
                if not normalized:
                    continue
                if normalized == ASSET_PROPOSAL_TYPE_SHORTCUT:
                    proposal_types.extend(Proposal.ASSET_PROPOSAL_TYPES)
                else:
                    proposal_types.append(normalized)

        if proposal_types:
            return queryset.filter(proposal_type__in=proposal_types)

        return queryset


class ProposalVoteOwnerFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        public_key = request.query_params.get('vote_owner_public_key')
        if public_key:
            queryset = apply_vote_owner_queryset_filters(queryset, request, public_key)
            return queryset.prefetch_related(build_logvote_prefetch(request, public_key=public_key))
        return queryset.prefetch_related(build_logvote_prefetch(request))


class AssetTokenWhitelistedFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        whitelisted_value = request.query_params.get('whitelisted', '').strip().lower()

        if whitelisted_value == 'true':
            return queryset.filter(whitelisted=True)

        if whitelisted_value == 'false':
            return queryset.filter(whitelisted=False)

        return queryset


class LogVoteOwnerFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        public_key = request.query_params.get('owner_public_key')
        if public_key:
            return queryset.filter(account_issuer=public_key)
        return queryset


class LogVoteProposalIdFilterBackend(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        proposal_id = request.query_params.get('proposal_id', None)
        if proposal_id:
            try:
                proposal_id = int(proposal_id)
            except ValueError:
                raise ValidationError({'proposal_id': 'A valid integer is required.'})
            return queryset.filter(proposal=proposal_id)
        return queryset
