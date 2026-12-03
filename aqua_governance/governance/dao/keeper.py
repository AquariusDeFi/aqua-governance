from django.conf import settings
from django.db import transaction
from django.db.models import Q

from stellar_sdk import Keypair, TransactionBuilder, TransactionEnvelope, scval
from stellar_sdk.exceptions import SdkError
from stellar_sdk.soroban_rpc import GetTransactionStatus, SendTransactionStatus

from aqua_governance.governance.dao.indexer import checked_rpc, cursor
from aqua_governance.governance.dao.projection import timestamp
from aqua_governance.governance.models import DaoCursor, DaoProposal, DaoSubmission


def pending(row):
    return 'execute_proposal' if row.status == 5 else 'finalize_proposal'


@transaction.atomic
def prepare(server, now, tip):
    # All keeper workers use one sequence stream. Persist the prepared envelope before submission.
    state = DaoCursor.objects.select_for_update().get(pk=cursor().pk)
    submission = DaoSubmission.objects.filter(pk=1).first()
    if submission or state.ledger < tip - settings.DAO_MAX_LAG_LEDGERS:
        return submission
    row = (
        DaoProposal.objects.filter(
            Q(status=5) | Q(status=1, proposal__end_at__lt=timestamp(now)),
        )
        .order_by('last_keeper_attempt', 'contract_id')
        .first()
    )
    if not row:
        return None
    row.last_keeper_attempt = now
    row.save(update_fields=['last_keeper_attempt'])
    try:
        signer = Keypair.from_secret(settings.DAO_KEEPER_SECRET)
        expires = now + settings.ONCHAIN_SOROBAN_TIMEOUT
        tx = (
            TransactionBuilder(
                server.load_account(signer.public_key),
                settings.NETWORK_PASSPHRASE,
                settings.ONCHAIN_SOROBAN_BASE_FEE,
            )
            .add_time_bounds(0, expires)
            .append_invoke_contract_function_op(
                settings.DAO_CONTRACT_ID,
                pending(row),
                [scval.to_uint32(row.contract_id)],
            )
            .build()
        )
        tx = server.prepare_transaction(tx)
        tx.sign(signer)
    except (SdkError, ValueError) as exc:
        # Keep the attempt timestamp, so an unavailable asset registry cannot starve other proposals.
        return exc
    return DaoSubmission.objects.create(
        pk=1, proposal=row, method=pending(row), envelope=tx.to_xdr(), tx_hash=tx.hash_hex(), expires_at=expires,
    )


def tick():
    if not settings.DAO_VOTING_ENABLED or not settings.DAO_KEEPER_SECRET:
        return
    server = checked_rpc(settings.SOROBAN_RPC_URL)
    latest = server.get_latest_ledger()
    header = server.get_ledgers(start_ledger=latest.sequence, limit=1).ledgers[0]
    now = header.ledger_close_time
    tx = prepare(server, now, latest.sequence)
    if isinstance(tx, Exception):
        raise tx
    if tx is None:
        return
    recorded = DaoSubmission.objects.filter(pk=tx.pk, tx_hash=tx.tx_hash)
    result = server.get_transaction(tx.tx_hash)
    if result.status == GetTransactionStatus.SUCCESS:
        if cursor().ledger >= result.ledger:
            recorded.delete()
        return
    if result.status == GetTransactionStatus.FAILED or now > tx.expires_at:
        recorded.delete()
        return
    envelope = TransactionEnvelope.from_xdr(tx.envelope, settings.NETWORK_PASSPHRASE)
    response = server.send_transaction(envelope)
    if response.status == SendTransactionStatus.ERROR:
        raise ValueError(f'DAO keeper transaction {tx.tx_hash} rejected by RPC.')
