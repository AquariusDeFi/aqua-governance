from django.urls import include, path

from rest_framework import routers

from aqua_governance.governance.dao.samples import DaoVoteSnapshot
from aqua_governance.governance.health import health
from aqua_governance.governance.views import (
    AssetProposalViewSet,
    AssetTokenView,
    LogVoteView,
    ProposalQueueViewSet,
    ProposalsView,
    ProposalViewSet,
)


api_router = routers.SimpleRouter()
api_router.register(r'proposals', ProposalsView, basename='proposals')  # TODO: remove it
api_router.register(r'proposal', ProposalViewSet, basename='proposal')
api_router.register(r'votes-for-proposal', LogVoteView, basename='log_votes')
api_router.register(r'asset-tokens', AssetTokenView, basename='asset_tokens')
api_router.register(r'asset-proposal', AssetProposalViewSet, basename='asset_proposal')
api_router.register(r'proposal-queue', ProposalQueueViewSet, basename='proposal_queue')


urlpatterns = [
    path('dao-vote-snapshot/', DaoVoteSnapshot.as_view(), name='dao-vote-snapshot'),
    path('health/', health, name='health'),
    path('', include(api_router.urls)),
]
