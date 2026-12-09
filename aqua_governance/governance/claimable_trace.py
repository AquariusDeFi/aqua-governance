from __future__ import annotations

import logging
from typing import Any, Collection, Optional

from stellar_sdk import Server

logger = logging.getLogger(__name__)


def find_origin_claimable_balance_id(
    horizon_server: Server,
    start_balance_id: str,
    *,
    max_depth: int = 120,
    per_call_limit: int = 200,
    stop_balance_ids: Collection[str] = (),
) -> Optional[str]:
    """
    Trace claimable-balance replacement chain backwards to the balance it started from, or
    to a balance in ``stop_balance_ids``, the start balance included.

    A balance is a replacement when the operation before its create, in the same
    transaction, claws back a balance of the same asset for the same claimant destinations.
    Only the issuer of an asset can claw it back, so the asset is compared: anyone can claw
    back a balance of an asset they issue.  The chain starts at the first balance created
    otherwise, whoever sponsored it.  A balance in ``stop_balance_ids`` is returned as soon
    as the walk reaches it, without that comparison.

    Returns that balance id, or None when Horizon does not show the chain.
    """
    if not start_balance_id:
        logger.warning("Origin trace skipped: empty start_balance_id")
        return None
    if max_depth < 1 or per_call_limit < 1:
        logger.warning(
            "Origin trace skipped for %s: invalid limits (max_depth=%s per_call_limit=%s)",
            start_balance_id,
            max_depth,
            per_call_limit,
        )
        return None

    logger.info(
        "Origin trace started for balance_id=%s (max_depth=%s per_call_limit=%s)",
        start_balance_id,
        max_depth,
        per_call_limit,
    )

    current_balance_id = start_balance_id
    # The balance the walk stepped back from, with its asset and claimant destinations.
    stepped_from: Optional[tuple[str, Any, frozenset[str]]] = None
    for depth in range(max_depth):
        if current_balance_id in stop_balance_ids:
            logger.info(
                "Origin trace stopped for start=%s at a known balance=%s depth=%s",
                start_balance_id,
                current_balance_id,
                depth,
            )
            return current_balance_id
        logger.debug(
            "Origin trace depth=%s balance_id=%s: loading claimable-balance operations",
            depth,
            current_balance_id,
        )
        balance_ops = (
            horizon_server.operations()
            .for_claimable_balance(current_balance_id)
            .limit(per_call_limit)
            .order(False)
            .call()
        )
        records = _extract_records(balance_ops)
        logger.debug(
            "Origin trace depth=%s balance_id=%s: loaded operations=%s",
            depth,
            current_balance_id,
            len(records),
        )
        if not records:
            logger.warning(
                "Origin trace stopped for start=%s at depth=%s: no operations for balance_id=%s",
                start_balance_id,
                depth,
                current_balance_id,
            )
            return None

        create_op = _extract_single_create_op(records)
        if create_op is None:
            logger.warning(
                "Origin trace stopped for start=%s at depth=%s: create operation not found or ambiguous "
                "(balance_id=%s operations=%s)",
                start_balance_id,
                depth,
                current_balance_id,
                len(records),
            )
            return None

        if stepped_from is not None and _asset_and_destinations(create_op) != stepped_from[1:]:
            logger.info(
                'Origin trace found origin for start=%s: origin=%s depth=%s (the clawed-back balance '
                'has another asset or other claimants)',
                start_balance_id,
                stepped_from[0],
                depth,
            )
            return stepped_from[0]

        if _sponsor_in_claimant_destinations(create_op):
            logger.info(
                "Origin trace found origin for start=%s: origin=%s depth=%s",
                start_balance_id,
                current_balance_id,
                depth,
            )
            return current_balance_id

        transaction_hash = create_op.get("transaction_hash")
        create_operation_id = create_op.get("id")
        if transaction_hash is None or create_operation_id is None:
            logger.warning(
                "Origin trace stopped for start=%s at depth=%s: create operation missing tx metadata "
                "(balance_id=%s tx_hash=%s op_id=%s)",
                start_balance_id,
                depth,
                current_balance_id,
                transaction_hash,
                create_operation_id,
            )
            return None

        logger.debug(
            "Origin trace depth=%s balance_id=%s: loading tx operations tx_hash=%s",
            depth,
            current_balance_id,
            transaction_hash,
        )
        tx_ops = (
            horizon_server.operations()
            .for_transaction(str(transaction_hash))
            .limit(per_call_limit)
            .order(False)
            .call()
        )
        tx_records = _extract_records(tx_ops)
        logger.debug(
            "Origin trace depth=%s balance_id=%s: loaded tx operations=%s",
            depth,
            current_balance_id,
            len(tx_records),
        )
        create_index = _operation_index(tx_records, str(create_operation_id))
        if create_index is None:
            logger.warning(
                'Origin trace stopped for start=%s at depth=%s: create operation not in its transaction '
                '(balance_id=%s tx_hash=%s create_op_id=%s)',
                start_balance_id,
                depth,
                current_balance_id,
                transaction_hash,
                create_operation_id,
            )
            return None

        previous_operation = tx_records[create_index - 1] if create_index > 0 else None
        if previous_operation is None or previous_operation.get('type') != 'clawback_claimable_balance':
            logger.info(
                'Origin trace found origin for start=%s: origin=%s depth=%s (created without a clawback)',
                start_balance_id,
                current_balance_id,
                depth,
            )
            return current_balance_id

        previous_balance_id = previous_operation.get('balance_id')
        if previous_balance_id is None:
            logger.warning(
                'Origin trace stopped for start=%s at depth=%s: clawback without a balance id '
                "(balance_id=%s tx_hash=%s create_op_id=%s)",
                start_balance_id,
                depth,
                current_balance_id,
                transaction_hash,
                create_operation_id,
            )
            return None

        logger.debug(
            "Origin trace depth=%s start=%s: step back %s -> %s",
            depth,
            start_balance_id,
            current_balance_id,
            previous_balance_id,
        )
        stepped_from = (current_balance_id, *_asset_and_destinations(create_op))
        current_balance_id = str(previous_balance_id)

    logger.warning(
        "Origin trace stopped for start=%s: max_depth=%s reached",
        start_balance_id,
        max_depth,
    )
    return None


def _extract_records(response: dict[str, Any]) -> list[dict[str, Any]]:
    return list(response.get("_embedded", {}).get("records", []))


def _extract_single_create_op(records: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    create_ops = [operation for operation in records if operation.get("type") == "create_claimable_balance"]
    if len(create_ops) != 1:
        return None
    return create_ops[0]


def _operation_index(tx_records: list[dict[str, Any]], operation_id: str) -> Optional[int]:
    for index, operation in enumerate(tx_records):
        if str(operation.get('id')) == operation_id:
            return index
    return None


def _asset_and_destinations(create_operation: dict[str, Any]) -> tuple[Any, frozenset[str]]:
    destinations = frozenset(claimant.get('destination') for claimant in create_operation.get('claimants') or [])
    return create_operation.get('asset'), destinations


def _sponsor_in_claimant_destinations(create_operation: dict[str, Any]) -> bool:
    sponsor = create_operation.get("sponsor")
    if not sponsor:
        return False

    for claimant in create_operation.get("claimants", []):
        if claimant.get("destination") == sponsor:
            return True

    return False
