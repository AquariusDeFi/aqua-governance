import logging
from datetime import timedelta
from itertools import chain
from typing import Optional

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from celery.exceptions import SoftTimeLimitExceeded
from stellar_sdk import Server
from stellar_sdk.soroban_rpc import GetTransactionStatus

from aqua_governance.governance import proposal_transactions
from aqua_governance.governance.dao import indexer, keeper
from aqua_governance.governance.dao.content import classic_proposals
from aqua_governance.governance.db_locks import (
    _release_payment_sweep_lock,
    _try_acquire_payment_sweep_lock,
    acquire_proposal_transition_lock,
)
from aqua_governance.governance.models import AssetToken, LogVote, Proposal, ProposalQueueSlot
from aqua_governance.governance.onchain_hooks import execute_onchain_action
from aqua_governance.governance.onchain_hooks.soroban import get_soroban_transaction
from aqua_governance.governance.proposal_outcome import as_decimal
from aqua_governance.governance.proposal_queue_slots import sync_proposal_queue_slot
from aqua_governance.governance.task_logic.proposal_finalization import (
    _sum_votes_for_proposal,
    update_proposal_final_results,
)
from aqua_governance.governance.task_logic.vote_indexing import IncompleteVoteSnapshot, update_proposal_votes_snapshot
from aqua_governance.taskapp import app as celery_app


logger = logging.getLogger(__name__)

# Longer than a final snapshot takes, including its own retries (three, three minutes apart).
LOST_FINAL_SNAPSHOT_DELAY = timedelta(minutes=15)
# A final snapshot still missing after a day is left to an operator.
LOST_FINAL_SNAPSHOT_RETRY_WINDOW = timedelta(hours=24)


def _start_due_scheduled_proposals(now) -> int:
    started_count = 0
    with transaction.atomic():
        acquire_proposal_transition_lock()
        proposals = list(
            classic_proposals().filter(
                hide=False,
                draft=False,
                action=Proposal.NONE,
                proposal_status=Proposal.QUEUED,
                start_at__lte=now,
                end_at__gt=now,
                queue_slot__start_at=F('start_at'),
                queue_slot__end_at=F('end_at'),
            ).order_by('start_at', 'id'),
        )
        for proposal in proposals:
            locked_proposal = Proposal.objects.select_for_update().get(id=proposal.id)
            if locked_proposal.proposal_status != Proposal.QUEUED:
                continue
            if locked_proposal.hide or locked_proposal.draft:
                continue
            if locked_proposal.action != Proposal.NONE:
                continue
            if locked_proposal.start_at is None or locked_proposal.start_at > now:
                continue
            if locked_proposal.end_at is None or locked_proposal.end_at <= now:
                continue
            if not ProposalQueueSlot.objects.filter(
                proposal_id=locked_proposal.id,
                start_at=locked_proposal.start_at,
                end_at=locked_proposal.end_at,
            ).exists():
                continue
            if Proposal.has_active_voting_proposal_conflict(current_proposal_id=locked_proposal.id):
                continue
            locked_proposal.proposal_status = Proposal.VOTING
            locked_proposal.save(update_fields=['proposal_status'])
            started_count += 1
            # The global voting invariant allows only one proposal to be active at a time.
            break
    return started_count


def _finish_due_voting_proposals(now) -> None:
    proposals = classic_proposals().filter(
        hide=False,
        draft=False,
        proposal_status=Proposal.VOTING,
        end_at__lte=now,
    )
    for proposal in proposals:
        proposal.proposal_status = Proposal.VOTED
        # A proposal closed again after being re-opened needs a new final snapshot.
        proposal.votes_frozen_at = None
        proposal.save(update_fields=['proposal_status', 'votes_frozen_at'])
        sync_proposal_queue_slot(proposal)
        task_update_proposal_results.delay(proposal.id, True)


def _expire_stale_slotless_discussion_proposals(now) -> int:
    expired_period = now - settings.EXPIRED_TIME
    return classic_proposals().filter(
        hide=False,
        draft=False,
        action=Proposal.NONE,
        proposal_status=Proposal.DISCUSSION,
        last_updated_at__lte=expired_period,
        queue_slot__isnull=True,
    ).update(proposal_status=Proposal.EXPIRED, action=Proposal.NONE)


def _mark_stale_in_progress_onchain_executions_for_review() -> None:
    cutoff = timezone.now() - timedelta(seconds=settings.ONCHAIN_EXECUTION_LEASE_SECONDS)
    stale_ids = list(
        classic_proposals().filter(
            proposal_status=Proposal.VOTED,
            onchain_execution_status=Proposal.ONCHAIN_EXECUTION_IN_PROGRESS,
            onchain_execution_tx_hash__isnull=True,
            onchain_execution_started_at__isnull=False,
            onchain_execution_started_at__lt=cutoff,
        ).values_list('id', flat=True),
    )
    if not stale_ids:
        return

    classic_proposals().filter(id__in=stale_ids).update(
        onchain_execution_status=Proposal.ONCHAIN_EXECUTION_REQUIRES_REVIEW,
    )
    logger.error(
        'Marked stale IN_PROGRESS onchain executions for review: proposals=%s',
        stale_ids,
    )


@celery_app.task(ignore_result=True)
def task_sync_proposal_statuses_by_time():
    now = timezone.now()
    _finish_due_voting_proposals(now)
    _expire_stale_slotless_discussion_proposals(now)
    _start_due_scheduled_proposals(now)


@celery_app.task(ignore_result=True)
def task_update_active_proposals():
    """
    Update active proposals.
    """
    now = timezone.now()
    active_proposals = classic_proposals().filter(
        proposal_status=Proposal.VOTING, start_at__lte=now, end_at__gte=now,
    )

    for proposal in active_proposals:
        task_update_proposal_results.delay(proposal.id)


@celery_app.task(ignore_result=True)
def task_check_expired_proposals():
    """
    Check expired proposals.
    """
    _expire_stale_slotless_discussion_proposals(timezone.now())


@celery_app.task(ignore_result=True)
def task_check_pending_proposal_payments():
    if settings.DAO_VOTING_ENABLED:
        return
    if not _try_acquire_payment_sweep_lock():
        logger.info('Payment sweep already running; skipping this tick.')
        return

    try:
        # A row whose pending hash is the one already terminally rejected can never
        # resolve differently, so it is filtered out in SQL rather than re-asked of
        # Horizon every minute.  The F comparison is NULL for a row that was never
        # rejected, and Django's NOT (...) keeps such a row in the sweep.  A pending hash
        # Horizon has not found for the whole timeout leaves the sweep the same way; the
        # owner's /check_payment/ call still asks Horizon about it.  An unpaid draft leaves
        # after the same timeout whether or not a run has reached it, counted from
        # last_updated_at: its creation, renewed by a re-arm and by a found payment that
        # waits for a conflicting proposal.
        proposals = (
            classic_proposals().filter(hide=False)
            .exclude(action=Proposal.NONE)
            .exclude(
                action=Proposal.TO_CREATE,
                transaction_hash=F('payment_check_rejected_hash'),
            )
            .exclude(
                ~Q(action=Proposal.TO_CREATE),
                new_transaction_hash=F('payment_check_rejected_hash'),
            )
            .exclude(
                payment_not_found_since__lte=timezone.now() - settings.PROPOSAL_PAYMENT_NOT_FOUND_TIMEOUT,
            )
            .exclude(
                draft=True,
                last_updated_at__lte=timezone.now() - settings.PROPOSAL_PAYMENT_NOT_FOUND_TIMEOUT,
            )
        )
        # Staged changes of existing proposals are checked first, in id order.  Unpaid drafts
        # follow, newest first and at most PROPOSAL_PAYMENT_SWEEP_MAX_DRAFTS of them, so the
        # number of drafts bounds neither the length of a run nor the wait of a paid proposal.
        staged_changes = proposals.filter(draft=False).order_by('id')
        drafts = proposals.filter(draft=True).order_by('-id')[:settings.PROPOSAL_PAYMENT_SWEEP_MAX_DRAFTS]
        for proposal in chain(staged_changes, drafts):
            try:
                proposal_transactions.check_transaction(proposal)
            except Exception:
                # One unconfirmable row must not stop the rows queued behind it: a
                # rejected claim, a deadlock and every programming error now reach
                # here, where the old blanket catch in payments.py used to hide them.
                logger.exception(
                    'Pending payment check failed.',
                    extra={'proposal_id': proposal.id},
                )
    finally:
        if not _release_payment_sweep_lock():
            # A session-level lock the release did not own stays held for the life of that
            # database session, and every later tick then logs the benign-looking overlap
            # line instead.  Say so once, loudly, so the two states are distinguishable.
            logger.warning('Payment sweep advisory lock was not released; later ticks may be skipped.')


@celery_app.task(bind=True, ignore_result=True)
def task_update_proposal_results(self, proposal_id: int, freezing_amount: bool = False):
    if settings.DAO_VOTING_ENABLED or not classic_proposals().filter(pk=proposal_id).exists():
        return
    if task_update_votes(proposal_id, freezing_amount) is False:
        if freezing_amount and classic_proposals().filter(
            pk=proposal_id,
            proposal_type=Proposal.PROPOSAL_TYPE_GENERAL,
            proposal_status=Proposal.VOTED,
        ).exists():
            raise self.retry(exc=IncompleteVoteSnapshot(
                f'Proposal {proposal_id} final vote snapshot failed.',
            ))
        return
    update_proposal_final_results(proposal_id)


def _hold_incomplete_vote_snapshot(proposal_id: int, cause: str) -> None:
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().filter(
            pk=proposal_id, proposal_status=Proposal.VOTED,
            proposal_type__in=Proposal.ASSET_PROPOSAL_TYPES,
            onchain_execution_status__in=[
                Proposal.ONCHAIN_EXECUTION_PENDING, Proposal.ONCHAIN_EXECUTION_FAILED,
                Proposal.ONCHAIN_EXECUTION_SKIPPED,
            ],
            onchain_execution_tx_hash__isnull=True,
            onchain_execution_started_at__isnull=True,
            onchain_execution_submitted_at__isnull=True,
            onchain_execution_poll_count=0,
        ).first()
        if proposal is None:
            return
        classic_proposals().filter(pk=proposal.pk).update(
            onchain_execution_status=Proposal.ONCHAIN_EXECUTION_REQUIRES_REVIEW,
        )
        if proposal.asset_token_id:
            AssetToken.objects.filter(pk=proposal.asset_token_id, contract_sync_tx_hash__isnull=True).update(
                contract_sync_status=AssetToken.CONTRACT_SYNC_REQUIRES_REVIEW,
                contract_sync_error=f'Proposal {proposal.pk} vote snapshot failed ({cause}); review required.',
                contract_sync_updated_at=timezone.now(),
            )


@celery_app.task(ignore_result=True)
def task_update_votes(proposal_id: Optional[int] = None, freezing_amount: bool = False):
    """
    Update votes for proposal.
    """
    if proposal_id is None:
        # Accept historical bulk-update tasks already queued before their schedule was removed.
        return True

    proposals = classic_proposals().filter(id=proposal_id)
    horizon_server = Server(settings.HORIZON_URL)
    complete = True

    for proposal in proposals:
        try:
            update_proposal_votes_snapshot(
                proposal=proposal,
                horizon_server=horizon_server,
                freezing_amount=freezing_amount,
            )
        except IncompleteVoteSnapshot:
            complete = False
            logger.exception('Skip finalization of proposal %s: incomplete original vote metadata.', proposal.pk)
            _hold_incomplete_vote_snapshot(proposal.pk, 'incomplete original vote metadata')
        except Exception as error:  # noqa: B902
            if not freezing_amount:
                raise
            # A freeze that did not complete leaves voted_amount unset; finalizing would count current amounts.
            complete = False
            logger.exception('Skip finalization of proposal %s: final vote snapshot failed.', proposal.pk)
            # Class name only: the field is shown in admin and must not carry exception details.
            _hold_incomplete_vote_snapshot(proposal.pk, type(error).__name__)
    return complete


@celery_app.task(ignore_result=True)
def task_execute_onchain_action_send(proposal_id: int):
    if settings.DAO_VOTING_ENABLED:
        return
    claimed = classic_proposals().filter(
        id=proposal_id,
        proposal_status=Proposal.VOTED,
        onchain_execution_status=Proposal.ONCHAIN_EXECUTION_PENDING,
        onchain_execution_tx_hash__isnull=True,
    ).update(
        onchain_execution_status=Proposal.ONCHAIN_EXECUTION_IN_PROGRESS,
        onchain_execution_started_at=timezone.now(),
        onchain_execution_submitted_at=None,
        onchain_execution_poll_count=0,
    )
    if not claimed:
        return

    proposal = Proposal.objects.get(id=proposal_id)

    try:
        tx_hash = execute_onchain_action(proposal)
        if not tx_hash:
            raise ValueError('Onchain hook returned empty transaction hash')
    except Exception:
        logger.exception(
            'Onchain send failed for proposal %s (action=%s).',
            proposal.id,
            proposal.onchain_action_type,
        )
        classic_proposals().filter(id=proposal_id).update(
            onchain_execution_status=Proposal.ONCHAIN_EXECUTION_FAILED,
            onchain_execution_tx_hash=None,
            onchain_execution_submitted_at=None,
            onchain_execution_poll_count=0,
        )
        # Mark AssetToken contract sync as FAILED but do NOT revert whitelisted.
        if proposal.is_asset_proposal and proposal.asset_token_id:
            AssetToken.objects.filter(pk=proposal.asset_token_id).update(
                contract_sync_status=AssetToken.CONTRACT_SYNC_FAILED,
                contract_sync_error='Onchain send failed',
                contract_sync_updated_at=timezone.now(),
            )
        return

    classic_proposals().filter(id=proposal_id).update(
        onchain_execution_status=Proposal.ONCHAIN_EXECUTION_SUBMITTED,
        onchain_execution_tx_hash=tx_hash,
        onchain_execution_submitted_at=timezone.now(),
        onchain_execution_poll_count=0,
    )

    # Record the submitted tx hash on AssetToken so the admin/UI can track it.
    if proposal.is_asset_proposal and proposal.asset_token_id:
        AssetToken.objects.filter(pk=proposal.asset_token_id).update(
            contract_sync_tx_hash=tx_hash,
            contract_sync_updated_at=timezone.now(),
        )


def _sync_asset_token_on_success(proposal_id: int) -> None:
    """
    Called after Soroban confirms SUCCESS for an on-chain execution.

    Since the DB whitelisted flag was already updated during finalization
    (via ``apply_asset_proposal_result_to_token``), this function only needs
    to mark the on-chain sync status as SYNCED and record the confirmation
    timestamp.
    """
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(id=proposal_id)
        if proposal.onchain_execution_status != Proposal.ONCHAIN_EXECUTION_SUBMITTED:
            return

        if proposal.is_asset_proposal and proposal.asset_token_id:
            AssetToken.objects.filter(pk=proposal.asset_token_id).update(
                contract_sync_status=AssetToken.CONTRACT_SYNC_SYNCED,
                contract_sync_updated_at=timezone.now(),
                contract_sync_error=None,
            )

        proposal.onchain_execution_status = Proposal.ONCHAIN_EXECUTION_SUCCESS
        proposal.save(update_fields=['onchain_execution_status'])


@celery_app.task(ignore_result=True)
def task_poll_submitted_onchain_executions():
    proposals = classic_proposals().filter(
        proposal_status=Proposal.VOTED,
        onchain_execution_status=Proposal.ONCHAIN_EXECUTION_SUBMITTED,
    ).exclude(onchain_execution_tx_hash__isnull=True)

    for proposal in proposals:
        try:
            result = get_soroban_transaction(proposal.onchain_execution_tx_hash)
        except Exception:
            logger.exception(
                'Failed to fetch Soroban transaction status for proposal %s tx=%s.',
                proposal.id,
                proposal.onchain_execution_tx_hash,
            )
            next_poll_count = proposal.onchain_execution_poll_count + 1
            update_kwargs = {'onchain_execution_poll_count': next_poll_count}
            if next_poll_count >= settings.ONCHAIN_TX_MAX_POLLS:
                update_kwargs['onchain_execution_status'] = Proposal.ONCHAIN_EXECUTION_REQUIRES_REVIEW
                logger.error(
                    'Soroban transaction polling failed for proposal %s tx=%s after %s attempts; '
                    'manual review required.',
                    proposal.id,
                    proposal.onchain_execution_tx_hash,
                    next_poll_count,
                )
            classic_proposals().filter(id=proposal.id).update(**update_kwargs)
            if next_poll_count >= settings.ONCHAIN_TX_MAX_POLLS and proposal.is_asset_proposal and proposal.asset_token_id:
                AssetToken.objects.filter(pk=proposal.asset_token_id).update(
                    contract_sync_status=AssetToken.CONTRACT_SYNC_REQUIRES_REVIEW,
                    contract_sync_error=(
                        f'Polling exhausted after {next_poll_count} attempts: '
                        f'tx={proposal.onchain_execution_tx_hash}'
                    ),
                    contract_sync_updated_at=timezone.now(),
                )
            continue

        if result.status == GetTransactionStatus.SUCCESS:
            try:
                _sync_asset_token_on_success(proposal.id)
            except Exception:
                logger.exception(
                    'Failed to sync AssetToken after Soroban success for proposal %s tx=%s.',
                    proposal.id,
                    proposal.onchain_execution_tx_hash,
                )
                next_poll_count = proposal.onchain_execution_poll_count + 1
                update_kwargs = {'onchain_execution_poll_count': next_poll_count}
                if next_poll_count >= settings.ONCHAIN_TX_MAX_POLLS:
                    update_kwargs['onchain_execution_status'] = Proposal.ONCHAIN_EXECUTION_REQUIRES_REVIEW
                classic_proposals().filter(id=proposal.id).update(**update_kwargs)
                if next_poll_count >= settings.ONCHAIN_TX_MAX_POLLS and proposal.is_asset_proposal and proposal.asset_token_id:
                    AssetToken.objects.filter(pk=proposal.asset_token_id).update(
                        contract_sync_status=AssetToken.CONTRACT_SYNC_REQUIRES_REVIEW,
                        contract_sync_error=(
                            'Sync failed after Soroban SUCCESS: '
                            f'tx={proposal.onchain_execution_tx_hash}'
                        ),
                        contract_sync_updated_at=timezone.now(),
                    )
            continue

        if result.status == GetTransactionStatus.FAILED:
            logger.error(
                'Soroban transaction failed for proposal %s tx=%s result_xdr=%s',
                proposal.id,
                proposal.onchain_execution_tx_hash,
                getattr(result, 'result_xdr', None),
            )
            next_poll_count = proposal.onchain_execution_poll_count + 1
            classic_proposals().filter(id=proposal.id).update(
                onchain_execution_status=Proposal.ONCHAIN_EXECUTION_FAILED,
                onchain_execution_poll_count=next_poll_count,
            )
            # Mark AssetToken contract sync as FAILED but do NOT revert whitelisted.
            if proposal.is_asset_proposal and proposal.asset_token_id:
                AssetToken.objects.filter(pk=proposal.asset_token_id).update(
                    contract_sync_status=AssetToken.CONTRACT_SYNC_FAILED,
                    contract_sync_error=(
                        f'Soroban transaction FAILED: tx={proposal.onchain_execution_tx_hash}'
                    ),
                    contract_sync_updated_at=timezone.now(),
                )
            continue

        next_poll_count = proposal.onchain_execution_poll_count + 1
        update_kwargs = {'onchain_execution_poll_count': next_poll_count}
        if next_poll_count >= settings.ONCHAIN_TX_MAX_POLLS:
            update_kwargs['onchain_execution_status'] = Proposal.ONCHAIN_EXECUTION_REQUIRES_REVIEW
            logger.error(
                'Soroban transaction remained NOT_FOUND for proposal %s tx=%s after %s polls; '
                'manual review required.',
                proposal.id,
                proposal.onchain_execution_tx_hash,
                next_poll_count,
            )
        classic_proposals().filter(id=proposal.id).update(**update_kwargs)
        if next_poll_count >= settings.ONCHAIN_TX_MAX_POLLS and proposal.is_asset_proposal and proposal.asset_token_id:
            AssetToken.objects.filter(pk=proposal.asset_token_id).update(
                contract_sync_status=AssetToken.CONTRACT_SYNC_REQUIRES_REVIEW,
                contract_sync_error=(
                    f'Polling NOT_FOUND exhausted after {next_poll_count} attempts: '
                    f'tx={proposal.onchain_execution_tx_hash}'
                ),
                contract_sync_updated_at=timezone.now(),
            )


def _requeue_lost_final_snapshots(now) -> None:
    unfrozen = Proposal.objects.filter(
        hide=False,
        draft=False,
        proposal_status=Proposal.VOTED,
        votes_frozen_at__isnull=True,
        end_at__lte=now - LOST_FINAL_SNAPSHOT_DELAY,
    )
    stale_ids = list(
        unfrozen.filter(end_at__lt=now - LOST_FINAL_SNAPSHOT_RETRY_WINDOW).order_by('id').values_list('id', flat=True),
    )
    if stale_ids:
        logger.error('Proposals %s have no final vote snapshot a day after their end; not queued again.', stale_ids)
    for proposal_id in unfrozen.filter(end_at__gte=now - LOST_FINAL_SNAPSHOT_RETRY_WINDOW).values_list('id', flat=True):
        logger.warning('Proposal %s has no final vote snapshot; queue it again.', proposal_id)
        task_update_proposal_results.delay(proposal_id, True)


def _complete_lost_general_tallies(now) -> None:
    """Save the final results of a frozen GENERAL proposal whose saved results differ from its frozen votes.

    Within a day of the freeze only, like a lost final snapshot.  An error on one proposal is
    logged and the next proposal is checked, so the rest of the retry task still runs.
    """
    frozen = Proposal.objects.filter(
        hide=False,
        draft=False,
        proposal_status=Proposal.VOTED,
        proposal_type=Proposal.PROPOSAL_TYPE_GENERAL,
        votes_frozen_at__lte=now - LOST_FINAL_SNAPSHOT_DELAY,
        votes_frozen_at__gte=now - LOST_FINAL_SNAPSHOT_RETRY_WINDOW,
    ).order_by('id')
    for proposal in frozen:
        saved = {
            LogVote.VOTE_FOR: proposal.vote_for_result,
            LogVote.VOTE_AGAINST: proposal.vote_against_result,
            LogVote.VOTE_ABSTAIN: proposal.vote_abstain_result,
        }
        try:
            if all(as_decimal(value) == _sum_votes_for_proposal(proposal, choice) for choice, value in saved.items()):
                continue
            logger.warning('Proposal %s votes are frozen but its final results were not saved; save them.', proposal.id)
            update_proposal_final_results(proposal.id)
        except SoftTimeLimitExceeded:
            raise
        except Exception:  # noqa: B902
            logger.exception('Saving the final results of proposal %s failed.', proposal.id)


@celery_app.task(ignore_result=True)
def task_retry_failed_onchain_executions():
    if settings.DAO_VOTING_ENABLED:
        return
    _mark_stale_in_progress_onchain_executions_for_review()
    _requeue_lost_final_snapshots(timezone.now())
    _complete_lost_general_tallies(timezone.now())

    proposals = classic_proposals().filter(
        proposal_status=Proposal.VOTED,
        proposal_type__in=Proposal.ASSET_PROPOSAL_TYPES,
        onchain_execution_status__in=[
            Proposal.ONCHAIN_EXECUTION_FAILED,
            Proposal.ONCHAIN_EXECUTION_PENDING,
        ],
        # A proposal is VOTED and PENDING before its final snapshot runs; finalizing then would
        # decide on weights that are not frozen yet.
        votes_frozen_at__isnull=False,
    ).order_by('-id')

    for proposal in proposals:
        # Recompute final results from already-frozen data and re-attempt
        # onchain execution.  Do NOT call task_update_proposal_results()
        # (which would re-index/re-freeze claimable balances) because the
        # proposal is already VOTED and its voted_amount snapshots must
        # not be overwritten by current (possibly melted/claimed) balances.
        update_proposal_final_results(proposal.id)


@celery_app.task(ignore_result=True)
def task_sync_dao_governance():
    if settings.DAO_CONTRACT_ID:
        indexer.sync()


@celery_app.task(ignore_result=True)
def task_settle_dao_governance():
    keeper.tick()
