from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from aqua_governance.governance.dao.content import export_proposals
from aqua_governance.governance.models import AssetToken, DaoCursor, DaoLedger, Proposal


@never_cache
@require_safe
def health(request):
    try:
        proposals = Proposal.objects.filter(
            onchain_execution_status=Proposal.ONCHAIN_EXECUTION_REQUIRES_REVIEW,
        ).count()
        asset_tokens = AssetToken.objects.filter(
            contract_sync_status=AssetToken.CONTRACT_SYNC_REQUIRES_REVIEW,
        ).count()
        dao = None
        if settings.DAO_CONTRACT_ID or settings.DAO_VOTING_ENABLED:
            row = DaoCursor.objects.filter(
                pk=1,
                contract=settings.DAO_CONTRACT_ID,
                network=settings.NETWORK_PASSPHRASE,
                deployment=settings.DAO_DEPLOYMENT_LEDGER,
            ).first()
            lag = row.observed_tip - row.ledger if row else None
            stale = not row or not row.checked_at or row.checked_at < timezone.now() - timedelta(minutes=5)
            covered = bool(row and DaoLedger.objects.filter(sequence=row.ledger).exists())
            try:
                pending = sum(1 for _ in export_proposals(timezone.now(), 'cutover'))
                mismatch = None
            except ValueError as exc:
                pending, mismatch = None, str(exc)
            dao = {
                'import_ready': covered and pending == 0 and not mismatch,
                'pending_imports': pending,
                'import_error': mismatch,
                'ledger': row.ledger if row else None,
                'lag': lag,
                'stale': bool(stale),
                'healthy': bool(covered and not stale and lag <= settings.DAO_MAX_LAG_LEDGERS),
            }
    except DatabaseError:
        return JsonResponse({'status': 'unavailable'}, status=503)

    requires_review = proposals > 0 or asset_tokens > 0
    body = {
        'status': 'requires_review' if requires_review else 'ok',
        'requires_review': {'proposals': proposals, 'asset_tokens': asset_tokens},
    }
    if dao is not None:
        body['dao'] = dao
        if not dao['healthy']:
            body['status'] = 'unavailable'
    return JsonResponse(body, status=200 if body['status'] == 'ok' else 503)
