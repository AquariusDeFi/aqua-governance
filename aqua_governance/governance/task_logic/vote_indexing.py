import logging
import sys
from decimal import Decimal
from time import monotonic
from typing import Any, Optional

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from celery.exceptions import SoftTimeLimitExceeded
from dateutil.parser import parse as date_parse
from requests.exceptions import RequestException
from stellar_sdk import Server
from stellar_sdk.exceptions import BaseRequestError, NotFoundError

from aqua_governance.governance.claimable_trace import find_origin_claimable_balance_id
from aqua_governance.governance.exceptions import ClaimableBalanceParsingError, GenerateGrouKeyException
from aqua_governance.governance.models import LogVote, Proposal
from aqua_governance.governance.parser import generate_vote_key, is_supported_vote_asset, parse_vote
from aqua_governance.governance.task_logic.unlock_rules import (
    extract_abs_before_values,
    get_expected_unlock_timestamp,
    is_valid_vote_balance,
)
from aqua_governance.utils.requests import load_all_records


logger = logging.getLogger()

GROUP_UPDATE_NEW_VOTE = "new_vote"
GROUP_UPDATE_MELTING = "melting"
GROUP_UPDATE_UNCHANGED = "unchanged"
GROUP_UPDATE_AMBIGUOUS = "ambiguous"

CLOSING_OPERATION_TYPES = ('claim_claimable_balance', 'clawback_claimable_balance')
# Upper bound on the replacement steps followed for one vote.
MAX_REPLACEMENT_HOPS = 20
# Keeps the final snapshot, listing included, well inside a one-minute task time limit.
CLOSING_LOOKUP_BUDGET_SECONDS = 20


class IncompleteVoteSnapshot(RuntimeError):
    pass


def update_proposal_votes_snapshot(
    proposal: Proposal,
    horizon_server: Server,
    freezing_amount: bool = False,
) -> None:
    with transaction.atomic():
        if freezing_amount:
            # A second final snapshot waits here for the first one and then leaves the votes as frozen.
            frozen_at = Proposal.objects.select_for_update().values_list('votes_frozen_at', flat=True).get(
                pk=proposal.pk,
            )
            if frozen_at is not None:
                logger.info('Proposal %s votes were frozen at %s; keep them.', proposal.pk, frozen_at)
                return
        expected_unlock_timestamp = get_expected_unlock_timestamp(proposal)
        request_builders = _build_request_builders(proposal, horizon_server)

        all_votes = proposal.logvote_set.filter(hide=False)
        # A replacement chain is walked back only to the first balance a row already holds;
        # that row carries the vote's original date and amount.
        stored_vote_metadata = {
            vote.claimable_balance_id: (vote.created_at, str(vote.original_amount))
            for vote in all_votes
            if vote.claimable_balance_id and vote.created_at is not None and vote.original_amount is not None
        }
        raw_vote_groups = _build_raw_vote_groups(
            proposal=proposal,
            request_builders=request_builders,
            expected_unlock_timestamp=expected_unlock_timestamp,
        )
        new_log_vote: list[LogVote] = []
        update_log_vote: list[LogVote] = []
        processed_vote_ids: set[int] = set()
        incomplete_balance_ids: set[str] = set()
        origin_cache: dict[str, Optional[str]] = {}

        logger.info("Proposal %s has %s vote groups", proposal.id, len(raw_vote_groups))

        for vote_key, raw_vote_group in raw_vote_groups.items():
            votes = list(all_votes.filter(key=vote_key))
            group_update_type = classify_vote_group_update(votes, raw_vote_group)
            logger.info(
                "Proposal %s vote_key %s classified as %s (active_votes=%s, current_group_size=%s)",
                proposal.id,
                vote_key,
                group_update_type,
                len(votes),
                len(raw_vote_group),
            )
            group_new_votes, group_updated_votes, group_processed_vote_ids = reconcile_vote_group(
                vote_key=vote_key,
                raw_vote_group=raw_vote_group,
                existing_votes=votes,
                all_votes=all_votes,
                proposal=proposal,
                freezing_amount=freezing_amount,
                horizon_server=horizon_server,
                origin_cache=origin_cache,
                incomplete_balance_ids=incomplete_balance_ids,
                stored_vote_metadata=stored_vote_metadata,
            )
            new_log_vote.extend(group_new_votes)
            update_log_vote.extend(group_updated_votes)
            processed_vote_ids.update(group_processed_vote_ids)

        if incomplete_balance_ids:
            message = f'Proposal {proposal.pk} has unresolved original vote metadata: {sorted(incomplete_balance_ids)}'
            if freezing_amount or proposal.end_at is None or timezone.now() >= proposal.end_at:
                raise IncompleteVoteSnapshot(message)
            # Before the deadline the groups with unresolved votes are left as they are and
            # the other groups are saved; a later run retries them.
            logger.warning('%s; the other vote groups are saved.', message)

        stale_vote_ids = [
            vote.id for vote in all_votes
            if vote.id is not None and vote.id not in processed_vote_ids and not vote.claimed
        ]
        if stale_vote_ids:
            LogVote.objects.filter(id__in=stale_vote_ids).update(claimed=True)

        LogVote.objects.bulk_create(new_log_vote)
        update_fields = ['group_index', 'claimable_balance_id', 'amount', 'transaction_link', 'claimed']
        # Only the freeze writes voted_amount; a non-freezing run holds a value read before it started
        # and must not overwrite a freeze committed in the meantime.
        if freezing_amount:
            update_fields.append('voted_amount')
        LogVote.objects.bulk_update(update_log_vote, update_fields)

        if freezing_amount:
            _zero_votes_closed_by_deadline(proposal, all_votes, horizon_server)
            Proposal.objects.filter(pk=proposal.pk).update(votes_frozen_at=timezone.now())
        elif proposal.end_at is not None and timezone.now() < proposal.end_at:
            # Weights are frozen only at the deadline. Before it, a vote whose balance is already
            # gone weighs nothing, and a live vote has no frozen weight yet.
            all_votes.filter(claimed=True).exclude(voted_amount=0).update(voted_amount=0)
            all_votes.filter(claimed=False, voted_amount__isnull=False).update(voted_amount=None)


def _zero_votes_closed_by_deadline(proposal: Proposal, all_votes, horizon_server: Server) -> None:
    """At the final snapshot, a vote gone from the listing weighs 0 if it ended at or before ``end_at``.

    Only rows without a weight yet are looked up. Rows whose closing time cannot be read, and rows
    left when the lookup budget is used up, are left unchanged.
    """
    if proposal.end_at is None:
        return
    gone_votes = list(
        all_votes.filter(
            claimed=True, voted_amount__isnull=True, created_at__lte=proposal.end_at,
        ).order_by('id').values_list('id', 'claimable_balance_id'),
    )
    budget_ends_at = monotonic() + CLOSING_LOOKUP_BUDGET_SECONDS
    ended_vote_ids = []
    for index, (vote_id, balance_id) in enumerate(gone_votes):
        if monotonic() >= budget_ends_at:
            logger.warning(
                'Proposal %s: closing-time lookups used their %s s budget; %s rows left unchanged.',
                proposal.id,
                CLOSING_LOOKUP_BUDGET_SECONDS,
                len(gone_votes) - index,
            )
            break
        try:
            if _vote_ended_by(horizon_server, balance_id, proposal.end_at, all_votes):
                ended_vote_ids.append(vote_id)
        except SoftTimeLimitExceeded:
            raise
        except Exception:  # noqa: B902
            logger.warning(
                'Proposal %s: closing time of vote balance %s is unknown; the row is left unchanged.',
                proposal.id,
                balance_id,
                exc_info=True,
            )
    LogVote.objects.filter(id__in=ended_vote_ids).update(voted_amount=0)


def _vote_ended_by(horizon_server: Server, balance_id: str, end_at, all_votes) -> bool:
    """Whether the vote held in ``balance_id`` ended at or before ``end_at``.

    A clawback followed in its transaction by a balance with the same claimants moves the vote
    to that replacement: the vote then ends with the replacement, or is counted through the
    replacement's own row. Raises ``LookupError`` when Horizon does not show how the vote ended.
    """
    for _ in range(MAX_REPLACEMENT_HOPS):
        operations = _load_records(
            horizon_server.operations().for_claimable_balance(balance_id).order(desc=False).limit(200),
        )
        closing = _single_record(operations, CLOSING_OPERATION_TYPES, balance_id)
        replacement_id = None
        if closing['type'] == 'clawback_claimable_balance':
            create = _single_record(operations, ('create_claimable_balance',), balance_id)
            replacement_id = _load_replacement_balance_id(horizon_server, closing, create['claimants'])
            if replacement_id is not None and all_votes.filter(claimable_balance_id=replacement_id).exists():
                return True
        if date_parse(closing['created_at']) > end_at:
            return False
        if replacement_id is None:
            return True
        balance_id = replacement_id
    raise LookupError(f'Vote of balance {balance_id} moved more than {MAX_REPLACEMENT_HOPS} times')


def _load_replacement_balance_id(horizon_server: Server, clawback: dict, claimants: list) -> Optional[str]:
    """The balance created right after ``clawback`` in its transaction for the same claimants, if any."""
    operations = _load_records(
        horizon_server.operations().for_transaction(clawback['transaction_hash']).order(desc=False).limit(200),
    )
    operation_ids = [str(operation.get('id')) for operation in operations]
    following = operations[operation_ids.index(str(clawback['id'])) + 1:]
    if not following or following[0].get('type') != 'create_claimable_balance':
        return None
    if _claimant_destinations(following[0]['claimants']) != _claimant_destinations(claimants):
        return None
    effects = _load_records(horizon_server.effects().for_operation(following[0]['id']).limit(200))
    return _single_record(effects, ('claimable_balance_created',), following[0]['id'])['balance_id']


def _load_records(request_builder) -> list[dict[str, Any]]:
    return request_builder.call()['_embedded']['records']


def _single_record(records: list[dict[str, Any]], record_types: tuple[str, ...], subject: str) -> dict[str, Any]:
    found = [record for record in records if record.get('type') in record_types]
    if len(found) != 1:
        raise LookupError(f'{subject} has {len(found)} records of types {record_types}')
    return found[0]


def _claimant_destinations(claimants: list) -> set[str]:
    return {claimant['destination'] for claimant in claimants}


def _build_request_builders(proposal: Proposal, horizon_server: Server):
    request_builders = (
        (
            horizon_server.claimable_balances().for_claimant(proposal.vote_for_issuer).order(desc=False),
            LogVote.VOTE_FOR,
        ),
        (
            horizon_server.claimable_balances().for_claimant(proposal.vote_against_issuer).order(desc=False),
            LogVote.VOTE_AGAINST,
        ),
    )
    if proposal.abstain_issuer:
        request_builders = request_builders + (
            (
                horizon_server.claimable_balances().for_claimant(proposal.abstain_issuer).order(desc=False),
                LogVote.VOTE_ABSTAIN,
            ),
        )
    return request_builders


def _build_raw_vote_groups(
    proposal: Proposal,
    request_builders,
    expected_unlock_timestamp: int,
) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    raw_vote_groups: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    choice_issuers = {
        LogVote.VOTE_FOR: proposal.vote_for_issuer,
        LogVote.VOTE_AGAINST: proposal.vote_against_issuer,
        LogVote.VOTE_ABSTAIN: proposal.abstain_issuer,
    }
    all_choice_issuers = {issuer for issuer in choice_issuers.values() if issuer}
    # A balance becomes at most one vote: a second LogVote for it would break the
    # (hide, claimable_balance_id) uniqueness and roll back the whole snapshot.
    seen_balance_ids: set[str] = set()

    for request_builder, vote_choice in request_builders:
        for claimable_balance in load_all_records(request_builder):
            if not is_supported_vote_asset(claimable_balance['asset']):
                continue
            if not is_valid_vote_balance(
                claimable_balance,
                choice_issuers[vote_choice],
                all_choice_issuers,
                expected_unlock_timestamp,
            ):
                logger.warning(
                    'Skip claimable balance %s for proposal %s: claimants do not form a valid vote '
                    '(abs_before values: %s)',
                    claimable_balance.get('id'),
                    proposal.id,
                    extract_abs_before_values(claimable_balance),
                )
                continue
            balance_id = claimable_balance.get('id')
            if balance_id in seen_balance_ids:
                logger.warning('Skip repeated claimable balance %s for proposal %s', balance_id, proposal.id)
                continue
            seen_balance_ids.add(balance_id)
            try:
                vote_key = generate_vote_key(claimable_balance, proposal, vote_choice)
                raw_vote_groups.setdefault(vote_key, []).append((vote_choice, claimable_balance))
            except GenerateGrouKeyException:
                logger.warning("Error generating vote_key", exc_info=sys.exc_info())

    return raw_vote_groups


def _is_self_sponsored_claimable_balance(claimable_balance: dict[str, Any]) -> bool:
    sponsor = claimable_balance.get("sponsor")
    if not sponsor:
        return False

    for claimant in claimable_balance.get("claimants", []):
        if claimant.get("destination") == sponsor:
            return True

    return False


def classify_vote_group_update(
    existing_votes: list[LogVote],
    raw_vote_group: list[tuple[str, dict[str, Any]]],
) -> str:
    existing_balance_ids = {
        vote.claimable_balance_id for vote in existing_votes if vote.claimable_balance_id
    }
    raw_votes_by_id = {
        claimable_balance.get("id"): claimable_balance
        for _, claimable_balance in raw_vote_group
        if claimable_balance.get("id")
    }
    current_balance_ids = set(raw_votes_by_id.keys())
    new_balance_ids = current_balance_ids - existing_balance_ids

    if not existing_votes and raw_vote_group:
        return GROUP_UPDATE_NEW_VOTE

    if not new_balance_ids and len(raw_vote_group) == len(existing_votes):
        return GROUP_UPDATE_UNCHANGED

    has_self_sponsored_new_vote = any(
        _is_self_sponsored_claimable_balance(raw_votes_by_id[balance_id]) for balance_id in new_balance_ids
    )
    has_only_service_sponsored_new_balances = bool(new_balance_ids) and all(
        not _is_self_sponsored_claimable_balance(raw_votes_by_id[balance_id]) for balance_id in new_balance_ids
    )

    if len(raw_vote_group) > len(existing_votes) and has_self_sponsored_new_vote:
        return GROUP_UPDATE_NEW_VOTE

    if len(raw_vote_group) <= len(existing_votes) and has_only_service_sponsored_new_balances:
        return GROUP_UPDATE_MELTING

    return GROUP_UPDATE_AMBIGUOUS


def reconcile_vote_group(
    vote_key: str,
    raw_vote_group: list[tuple[str, dict[str, Any]]],
    existing_votes: list[LogVote],
    all_votes,
    proposal: Proposal,
    freezing_amount: bool,
    horizon_server: Optional[Server] = None,
    origin_cache: Optional[dict[str, Optional[str]]] = None,
    incomplete_balance_ids: Optional[set[str]] = None,
    stored_vote_metadata: Optional[dict[str, tuple]] = None,
) -> tuple[list[LogVote], list[LogVote], set[int]]:
    new_log_vote: list[LogVote] = []
    update_log_vote: list[LogVote] = []
    processed_vote_ids: set[int] = set()
    sorted_raw_vote_group = sorted(raw_vote_group, key=lambda item: Decimal(item[1]['amount']), reverse=True)
    if origin_cache is None:
        origin_cache = {}

    raw_items: list[dict[str, Any]] = []
    for raw_index, (vote_choice, raw_vote) in enumerate(sorted_raw_vote_group):
        raw_items.append(
            {
                "index": raw_index,
                "vote_choice": vote_choice,
                "vote": raw_vote,
                "balance_id": raw_vote.get("id"),
                "self_sponsored": _is_self_sponsored_claimable_balance(raw_vote),
            }
        )

    existing_by_balance_id = {
        vote.claimable_balance_id: vote
        for vote in existing_votes
        if vote.claimable_balance_id is not None
    }
    if proposal.end_at is not None:
        eligible_raw_items = []
        for raw_item in raw_items:
            existing_vote = existing_by_balance_id.get(raw_item['balance_id'])
            if existing_vote is not None:
                if existing_vote.created_at is None or existing_vote.created_at > proposal.end_at:
                    if existing_vote.created_at is None and incomplete_balance_ids is not None:
                        incomplete_balance_ids.add(raw_item['balance_id'])
                    _mark_votes_as_processed([existing_vote], processed_vote_ids)
                    continue
            else:
                metadata = _load_original_metadata(
                    horizon_server, raw_item['balance_id'], not raw_item['self_sponsored'], origin_cache,
                    stored_vote_metadata,
                )
                if metadata is None:
                    if incomplete_balance_ids is not None:
                        incomplete_balance_ids.add(raw_item['balance_id'])
                    if not raw_item['self_sponsored']:
                        # An unresolved replacement may belong to any old row in
                        # this group. Retry without claiming or changing them.
                        _mark_votes_as_processed(existing_votes, processed_vote_ids)
                        return [], [], processed_vote_ids
                    continue
                if metadata[0] > proposal.end_at:
                    continue
                raw_item['original_metadata'] = metadata
                balance_id = raw_item['balance_id']
                if not raw_item['self_sponsored'] and origin_cache.get(balance_id) == balance_id:
                    # No clawback created it, so it replaces no stored vote: a vote of its own,
                    # dated by its own create like a self-sponsored one.
                    raw_item['self_sponsored'] = True
            eligible_raw_items.append(raw_item)
        raw_items = eligible_raw_items
        existing_votes = [
            vote for vote in existing_votes
            if vote.created_at is not None and vote.created_at <= proposal.end_at
        ]
        existing_by_balance_id = {vote.claimable_balance_id: vote for vote in existing_votes}
    matched_existing_ids: set[int] = set()
    matched_raw_indexes: set[int] = set()

    def _apply_update(existing_vote: LogVote, raw_item: dict[str, Any]) -> None:
        update_vote = _make_updated_vote(
            existing_vote,
            raw_item["index"],
            raw_item["vote"],
            freezing_amount,
        )
        if update_vote:
            update_log_vote.append(update_vote)
            if update_vote.id is not None:
                processed_vote_ids.add(update_vote.id)
        else:
            logger.warning("Error updating vote for %s, %s", vote_key, raw_item["index"])

    for raw_item in raw_items:
        balance_id = raw_item["balance_id"]
        existing_vote = existing_by_balance_id.get(balance_id)
        if existing_vote is None:
            continue
        if existing_vote.id is None or existing_vote.id in matched_existing_ids:
            continue
        _apply_update(existing_vote, raw_item)
        matched_existing_ids.add(existing_vote.id)
        matched_raw_indexes.add(raw_item["index"])

    remaining_existing = [
        vote
        for vote in existing_votes
        if vote.id is not None and vote.id not in matched_existing_ids
    ]
    remaining_raw = [raw_item for raw_item in raw_items if raw_item["index"] not in matched_raw_indexes]
    service_raw = [raw_item for raw_item in remaining_raw if not raw_item["self_sponsored"]]
    if service_raw and remaining_existing and horizon_server is not None:
        origin_matches = _match_unresolved_service_replacements_by_origin(
            horizon_server=horizon_server,
            vote_key=vote_key,
            proposal_id=proposal.id,
            remaining_existing=remaining_existing,
            unresolved_service_raw=service_raw,
            origin_cache=origin_cache,
            stored_vote_metadata=stored_vote_metadata,
        )
        for existing_vote, raw_item in origin_matches:
            _apply_update(existing_vote, raw_item)
            if existing_vote.id is not None:
                matched_existing_ids.add(existing_vote.id)
            matched_raw_indexes.add(raw_item["index"])

    remaining_existing = [
        vote
        for vote in existing_votes
        if vote.id is not None and vote.id not in matched_existing_ids
    ]
    remaining_raw = [raw_item for raw_item in raw_items if raw_item["index"] not in matched_raw_indexes]
    service_raw = [raw_item for raw_item in remaining_raw if not raw_item["self_sponsored"]]
    if service_raw and remaining_existing:
        remaining_existing.sort(key=lambda vote: vote.group_index)
        service_raw.sort(key=lambda raw_item: raw_item["index"])
        pair_count = min(len(remaining_existing), len(service_raw))

        for index in range(pair_count):
            existing_vote = remaining_existing[index]
            raw_item = service_raw[index]
            _apply_update(existing_vote, raw_item)
            if existing_vote.id is not None:
                matched_existing_ids.add(existing_vote.id)
            matched_raw_indexes.add(raw_item["index"])

    remaining_existing = [
        vote
        for vote in existing_votes
        if vote.id is not None and vote.id not in matched_existing_ids
    ]
    remaining_raw = [raw_item for raw_item in raw_items if raw_item["index"] not in matched_raw_indexes]
    unresolved_service_raw = [raw_item for raw_item in remaining_raw if not raw_item["self_sponsored"]]
    if unresolved_service_raw and remaining_existing:
        logger.warning(
            "Proposal %s vote_key %s unresolved service-sponsored replacements (%s items). "
            "Keep existing votes and skip destructive reconciliation for this group.",
            proposal.id,
            vote_key,
            len(unresolved_service_raw),
        )
        _mark_votes_as_processed(existing_votes, processed_vote_ids)
        return new_log_vote, update_log_vote, processed_vote_ids

    for raw_item in remaining_raw:
        try:
            new_vote = _make_new_vote(
                vote_key=vote_key,
                vote_group_index=raw_item["index"],
                claimable_balance=raw_item["vote"],
                proposal=proposal,
                vote_choice=raw_item["vote_choice"],
                freezing_amount=freezing_amount,
                horizon_server=horizon_server,
                origin_cache=origin_cache,
                restore_from_origin=not raw_item["self_sponsored"],
                original_metadata=raw_item.get('original_metadata'),
            )
            if new_vote is None:
                logger.warning("Error create vote for %s, %s", vote_key, raw_item["index"])
                continue

            old_vote = all_votes.filter(claimable_balance_id=new_vote.claimable_balance_id).first()
            if old_vote is not None:
                update_vote = _make_updated_vote(old_vote, raw_item["index"], raw_item["vote"], freezing_amount)
                if update_vote and update_vote.id is not None:
                    update_log_vote.append(update_vote)
                    processed_vote_ids.add(update_vote.id)
                else:
                    logger.warning("Error updating vote for %s, %s", vote_key, raw_item["index"])
                continue

            new_log_vote.append(new_vote)
        except ClaimableBalanceParsingError:
            logger.warning('Balance info skipped.', exc_info=sys.exc_info())

    return new_log_vote, update_log_vote, processed_vote_ids


def _resolve_origin_balance_id(
    horizon_server: Server,
    balance_id: Optional[str],
    origin_cache: dict[str, Optional[str]],
    stored_vote_metadata: Optional[dict[str, tuple]] = None,
) -> Optional[str]:
    """The origin of ``balance_id``, or the first balance on its chain that a vote row holds."""
    if not balance_id:
        return None
    if balance_id in origin_cache:
        return origin_cache[balance_id]
    try:
        origin_balance_id = find_origin_claimable_balance_id(
            horizon_server, balance_id, stop_balance_ids=stored_vote_metadata or (),
        )
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        origin_balance_id = None
    origin_cache[balance_id] = origin_balance_id
    return origin_balance_id


def _match_unresolved_service_replacements_by_origin(
    horizon_server: Server,
    vote_key: str,
    proposal_id: int,
    remaining_existing: list[LogVote],
    unresolved_service_raw: list[dict[str, Any]],
    origin_cache: dict[str, Optional[str]],
    stored_vote_metadata: Optional[dict[str, tuple]] = None,
) -> list[tuple[LogVote, dict[str, Any]]]:
    existing_by_origin: dict[str, list[LogVote]] = {}
    for existing_vote in remaining_existing:
        origin_balance_id = _resolve_origin_balance_id(
            horizon_server=horizon_server,
            balance_id=existing_vote.claimable_balance_id,
            origin_cache=origin_cache,
            stored_vote_metadata=stored_vote_metadata,
        )
        if origin_balance_id is None:
            continue
        existing_by_origin.setdefault(origin_balance_id, []).append(existing_vote)

    raw_by_origin: dict[str, list[dict[str, Any]]] = {}
    for raw_item in unresolved_service_raw:
        origin_balance_id = _resolve_origin_balance_id(
            horizon_server=horizon_server,
            balance_id=raw_item.get("balance_id"),
            origin_cache=origin_cache,
            stored_vote_metadata=stored_vote_metadata,
        )
        if origin_balance_id is None:
            continue
        raw_by_origin.setdefault(origin_balance_id, []).append(raw_item)

    matched_pairs: list[tuple[LogVote, dict[str, Any]]] = []
    for origin_balance_id, raw_items in raw_by_origin.items():
        existing_items = existing_by_origin.get(origin_balance_id, [])
        if len(raw_items) == 1 and len(existing_items) == 1:
            matched_pairs.append((existing_items[0], raw_items[0]))
            continue
        if raw_items and existing_items:
            logger.warning(
                "Proposal %s vote_key %s ambiguous origin-based match for origin_balance_id=%s "
                "(existing=%s raw=%s)",
                proposal_id,
                vote_key,
                origin_balance_id,
                len(existing_items),
                len(raw_items),
            )

    if matched_pairs:
        logger.info(
            "Proposal %s vote_key %s origin-based matched replacements=%s",
            proposal_id,
            vote_key,
            len(matched_pairs),
        )

    return matched_pairs


def _mark_votes_as_processed(votes: list[LogVote], processed_vote_ids: set[int]) -> None:
    for vote in votes:
        if vote.id is not None:
            processed_vote_ids.add(vote.id)


def _load_original_metadata(horizon_server, balance_id, restore_from_origin, origin_cache, stored_vote_metadata=None):
    """Require one dated create operation on the original balance, never a fallback.

    A replacement whose chain reaches a balance a vote row holds takes that row's date and amount.
    """
    if horizon_server is None or not balance_id:
        return None
    metadata_balance_id = balance_id
    if restore_from_origin:
        metadata_balance_id = _resolve_origin_balance_id(horizon_server, balance_id, origin_cache, stored_vote_metadata)
        if metadata_balance_id is None:
            return None
        if stored_vote_metadata and metadata_balance_id in stored_vote_metadata:
            return stored_vote_metadata[metadata_balance_id]
    try:
        response = (
            horizon_server.operations().for_claimable_balance(metadata_balance_id).order(desc=False).limit(200).call()
        )
        create_ops = [
            record for record in response['_embedded']['records']
            if record.get('type') == 'create_claimable_balance'
        ]
        if len(create_ops) != 1:
            return None
        created_at = date_parse(create_ops[0]['created_at'])
        original_amount = Decimal(create_ops[0]['amount'])
        if timezone.is_naive(created_at) or not original_amount.is_finite() or original_amount < 0:
            return None
        return created_at, str(original_amount)
    except (BaseRequestError, RequestException, KeyError, TypeError, ValueError, ArithmeticError):
        logger.warning('Unresolved original vote metadata for balance %s; retry later.', balance_id, exc_info=True)
        return None


def _make_new_vote(
    vote_key: str,
    vote_group_index: int,
    claimable_balance: dict,
    proposal: Proposal,
    vote_choice: str,
    freezing_amount: bool,
    horizon_server: Optional[Server] = None,
    origin_cache: Optional[dict[str, Optional[str]]] = None,
    restore_from_origin: bool = False,
    original_metadata=None,
):
    balance_id = claimable_balance['id']
    original_amount = None
    created_at = None
    metadata_balance_id = balance_id
    server = horizon_server if horizon_server is not None else Server(settings.HORIZON_URL)

    if proposal.end_at is not None:
        metadata = original_metadata or _load_original_metadata(
            server, balance_id, restore_from_origin, origin_cache if origin_cache is not None else {},
        )
        if metadata is None or metadata[0] > proposal.end_at:
            return None
        return parse_vote(
            vote_key=vote_key,
            vote_group_index=vote_group_index,
            claimable_balance=claimable_balance,
            proposal=proposal,
            vote_choice=vote_choice,
            created_at=metadata[0],
            original_amount=metadata[1],
            vote_id=None,
            freezing_amount=freezing_amount,
        )

    if restore_from_origin and horizon_server is not None:
        if origin_cache is None:
            origin_cache = {}
        origin_balance_id = _resolve_origin_balance_id(
            horizon_server=horizon_server,
            balance_id=balance_id,
            origin_cache=origin_cache,
        )
        if origin_balance_id:
            metadata_balance_id = origin_balance_id

    try:
        ops = server.operations().for_claimable_balance(metadata_balance_id).order(desc=False).limit(50).call()
        for record in ops["_embedded"]["records"]:
            if record['type'] == 'create_claimable_balance':
                created_at = str(date_parse(record["created_at"]))
                original_amount = str(record["amount"])
    except NotFoundError:
        if metadata_balance_id == balance_id:
            created_at = claimable_balance['last_modified_time']
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.warning(
            "Error loading create_claimable_balance metadata for balance %s (metadata source %s)",
            balance_id,
            metadata_balance_id,
            exc_info=sys.exc_info(),
        )

    # Fallback to current balance metadata if origin lookup has no create op.
    if (created_at is None or original_amount is None) and metadata_balance_id != balance_id:
        try:
            ops = server.operations().for_claimable_balance(balance_id).order(desc=False).limit(50).call()
            for record in ops["_embedded"]["records"]:
                if record['type'] == 'create_claimable_balance':
                    created_at = created_at or str(date_parse(record["created_at"]))
                    original_amount = original_amount or str(record["amount"])
        except NotFoundError:
            created_at = created_at or claimable_balance['last_modified_time']
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.warning(
                "Error loading fallback create_claimable_balance metadata for balance %s",
                balance_id,
                exc_info=sys.exc_info(),
            )

    if created_at is None:
        created_at = str(proposal.created_at)

    if original_amount is None:
        original_amount = claimable_balance['amount']

    return parse_vote(
        vote_key=vote_key,
        vote_group_index=vote_group_index,
        claimable_balance=claimable_balance,
        proposal=proposal,
        vote_choice=vote_choice,
        created_at=created_at,
        original_amount=original_amount,
        vote_id=None,
        freezing_amount=freezing_amount,
    )


def _make_updated_vote(vote: LogVote, vote_group_index: int, claimable_balance: dict, freezing_amount: bool):
    created_at = str(vote.created_at)
    original_amount = str(vote.original_amount)

    return parse_vote(
        vote_key=vote.key,
        vote_group_index=vote_group_index,
        claimable_balance=claimable_balance,
        proposal=vote.proposal,
        vote_choice=vote.vote_choice,
        created_at=created_at,
        original_amount=original_amount,
        vote_id=vote.id,
        freezing_amount=freezing_amount,
        original_voted_amount=vote.voted_amount
    )
