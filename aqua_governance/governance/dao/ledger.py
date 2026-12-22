"""Decode committed DAO storage and events from a protocol 30 ledger close."""

import hashlib
from dataclasses import dataclass

from stellar_sdk import Address, StrKey, scval, xdr


TALLY_VERSION = 1
TALLY_FIELDS = ('votes_for', 'votes_against', 'votes_abstain', 'added_supply')
TALLY_SIZE = 1 + 16 * len(TALLY_FIELDS)


def decode_tally(value):
    """Decode a stored ProposalTally: a version byte, then each field as a big-endian u128."""
    if not isinstance(value, bytes) or len(value) != TALLY_SIZE or value[0] != TALLY_VERSION:
        raise ValueError('Unsupported ProposalTally record.')
    return {
        name: int.from_bytes(value[1 + 16 * i:17 + 16 * i], 'big')
        for i, name in enumerate(TALLY_FIELDS)
    }


@dataclass
class Operation:
    transaction_hash: str
    changes: list
    events: list
    deployed: bool = False


def operations(meta, contract):
    for tx in meta.tx_processing:
        if tx.result.result.result.code not in (
            xdr.TransactionResultCode.txSUCCESS,
            xdr.TransactionResultCode.txFEE_BUMP_INNER_SUCCESS,
        ):
            continue
        tx_meta = tx.tx_apply_processing
        if tx_meta.v != 4:
            raise ValueError(f'Unsupported transaction meta v{tx_meta.v}.')
        for op in tx_meta.v4.operations:
            changes, events = [], []
            deployed = False
            for change in op.changes.ledger_entry_changes:
                entry = change.created or change.updated or getattr(change, 'restored', None)
                if entry is None or entry.data.contract_data is None:
                    continue
                data = entry.data.contract_data
                if Address.from_xdr_sc_address(data.contract).address != contract:
                    continue
                if data.key.type == xdr.SCValType.SCV_LEDGER_KEY_CONTRACT_INSTANCE:
                    if change.created and data.val.type == xdr.SCValType.SCV_CONTRACT_INSTANCE:
                        deployed = True
                    continue
                key = scval.to_native(data.key)
                if isinstance(key, list) and key[0] in ('Proposal', 'ProposalTally', 'ProposalActions'):
                    value = scval.to_native(data.val)
                    if key[0] == 'ProposalTally':
                        value = decode_tally(value)
                    changes.append((key[0], key[1], value))
            for event in op.events:
                if (
                    event.type == xdr.ContractEventType.CONTRACT
                    and event.contract_id
                    and StrKey.encode_contract(event.contract_id.contract_id.hash) == contract
                ):
                    topic = [scval.to_native(v) for v in event.body.v0.topics]
                    events.append((topic, scval.to_native(event.body.v0.data)))
            if changes or events or deployed:
                yield Operation(tx.result.transaction_hash.hash.hex(), changes, events, deployed)


def decode(row):
    close = xdr.LedgerCloseMeta.from_xdr(row.metadata_xdr)
    if close.v != 2:
        raise ValueError(f'Unsupported ledger close meta v{close.v}.')
    entry = close.v2.ledger_header
    header = entry.header
    digest = hashlib.sha256(header.to_xdr_bytes()).hexdigest()
    if digest != entry.hash.hash.hex() or digest != row.hash or header.ledger_seq.uint32 != row.sequence:
        raise ValueError('Ledger header does not match the RPC sequence and hash.')
    return close.v2, header.previous_ledger_hash.hash.hex(), header.scp_value.close_time.time_point.uint64
