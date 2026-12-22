import logging
from contextlib import contextmanager
from functools import lru_cache

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.validators import UniqueValidator

from aqua_governance.governance.asset_payload import validate_asset_payload
from aqua_governance.governance.asset_tokens import (
    derive_asset_contract_address,
    find_active_asset_proposal_conflict,
    normalize_asset_value,
    serialize_asset_proposal_conflict,
)
from aqua_governance.governance.dao.api import ProposalDataSerializer, ProposalRepresentation
from aqua_governance.governance.db_locks import acquire_proposal_transition_lock
from aqua_governance.governance.exceptions import AssetProposalConflictError, ASSET_PROPOSAL_CONFLICT_DETAIL
from aqua_governance.governance.models import (
    AssetToken,
    ConsumedTransaction,
    Proposal,
    HistoryProposal,
    ProposalQueueSlot,
)
from aqua_governance.governance.proposal_queue import validate_weekly_queue_slot
from aqua_governance.governance.proposal_queue_slots import is_queue_slot_available
from aqua_governance.governance.serializer_fields import QuillField, TransactionHashField
from aqua_governance.governance.serializers import HistoryProposalSerializer, LogVoteSerializer
from aqua_governance.utils.memo import PURPOSE_CREATE, PURPOSE_SUBMIT, PURPOSE_UPDATE, build_memo_expectation
from aqua_governance.utils.payments import inspect_envelope, normalize_account_id

logger = logging.getLogger(__name__)
# PostgreSQL's SQLSTATE for a unique violation.
UNIQUE_VIOLATION = '23505'

# ---------------------------------------------------------------------------
# Asset field constants (shared by validation helpers)
# ---------------------------------------------------------------------------
ASSET_REQUIRED_TEXT_FIELDS = (
    "asset_issuer_information",
    "asset_token_description",
    "asset_holder_distribution",
    "asset_liquidity",
    "asset_trading_volume",
    "asset_audit_info",
    "asset_stellar_flags",
    "asset_related_projects",
    "asset_community_references",
    "asset_aquarius_traction",
    "asset_issuer_commitments",
)
ASSET_IDENTIFIER_FIELDS = (
    "asset_code",
    "asset_issuer",
    "asset_contract_address",
)
ASSET_FIELDS = ASSET_IDENTIFIER_FIELDS + ASSET_REQUIRED_TEXT_FIELDS


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _value_is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def validate_no_matching_pending_create(attrs):
    """Reject creation if a pending proposal with the same owner/title/type already exists."""
    pending = Proposal.objects.filter(
        proposed_by=attrs.get("proposed_by"),
        title=attrs.get("title"),
        proposal_type=attrs.get("proposal_type", Proposal.PROPOSAL_TYPE_GENERAL),
        draft=True,
        hide=False,
        action=Proposal.TO_CREATE,
        payment_status=Proposal.FINE,
    ).first()
    if pending:
        raise ValidationError(
            {
                "proposal_id": pending.id,
                "non_field_errors": "Please wait a few minutes while the pending proposal payment is checked.",
            }
        )


def _hash_unique_validator():
    """The ``UniqueValidator`` DRF attaches to an undeclared model field, rebuilt by hand.

    Declaring a field short-circuits ``ModelSerializer.get_fields``, so the validator DRF
    would have derived from ``unique=True`` never arrives; without this, today's clean 400
    on a duplicate hash becomes an ``IntegrityError``.  ``iexact`` because the two hash
    columns are bare ``CharField``s written verbatim from client input since 2021 and
    PostgreSQL compares ``varchar`` case-sensitively.
    """
    return UniqueValidator(queryset=Proposal.objects.all(), lookup='iexact')


@contextmanager
def _hash_staged_meanwhile_is_a_400(field_name):
    """The 400 of the uniqueness check, for the same hash written to ``field_name`` after it ran.

    The check is a read, so two requests carrying the same hash can both pass it; the
    second write then breaks the unique constraint of the column.  Only that violation is
    answered with the 400; any other integrity error of the write is raised as it is.
    """
    try:
        with transaction.atomic():
            yield
    except IntegrityError as error:
        if not _is_unique_violation_of(error, field_name):
            raise
        logger.warning('Staging write refused: %s is already held by another proposal.', field_name)
        raise ValidationError({field_name: 'This transaction is already staged on another proposal.'})


def _is_unique_violation_of(error, field_name):
    cause = error.__cause__
    if getattr(cause, 'pgcode', None) != UNIQUE_VIOLATION:
        return False
    return getattr(cause.diag, 'constraint_name', None) in _unique_constraint_names(field_name)


@lru_cache(maxsize=None)
def _unique_constraint_names(field_name):
    """The names of the unique constraints on exactly the column of ``field_name``."""
    column = Proposal._meta.get_field(field_name).column
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, Proposal._meta.db_table)
    return frozenset(
        name for name, constraint in constraints.items()
        if constraint['unique'] and constraint['columns'] == [column]
    )


def _reject_hash_already_seen(value, *, other_column):
    """Reject a hash already staged elsewhere or already spent on a past transition.

    A read, so it cannot squat: both frontends stage before signing, so the owner's row -
    and its claim on the hash - always exists before the payment is broadcast, and a squat
    therefore costs the victim a pre-payment 400 rather than funds.  Proposal payment
    hashes are fully precomputable; nothing here relies on them being secret.

    The lookup spans every row including this one: a proposal's own confirmed
    ``transaction_hash`` is a spent payment, and re-presenting it as the payment for a new
    transition is a replay whichever proposal it came from.  Re-staging the *same* pending
    hash stays legal - that comparison is the ``UniqueValidator``'s, and it excludes the
    instance being updated.
    """
    if Proposal.objects.filter(**{'{0}__iexact'.format(other_column): value}).exists():
        raise ValidationError('This transaction is already staged on another proposal.')

    if ConsumedTransaction.objects.filter(transaction_hash__iexact=value).exists():
        raise ValidationError('This transaction has already been used for a proposal transition.')

    return value


def _is_open_for_staging(proposal) -> bool:
    """Whether a staging write may change ``proposal``, read under its row lock.

    The same conditions the view applies when it selects the proposal, applied to the
    locked row.
    """
    return proposal.proposal_status == Proposal.DISCUSSION and not proposal.draft and not proposal.hide


def _reject_unusable_account(value):
    """Reject a ``proposed_by`` that is not a Stellar account id.

    The value is stored as sent.  The column holds 56 characters, so a muxed ``M…`` never
    reaches this check, and a ``G…`` that decodes is already its own normalised form.
    """
    try:
        normalize_account_id(value)
    except ValueError as exc:
        raise ValidationError('Enter a valid Stellar account id.') from exc

    return value


def validate_asset_payload_fields(attrs):
    """Validate asset-proposal-specific payload fields (reused by multiple serializers)."""
    asset_code = attrs.get("asset_code")
    asset_issuer = attrs.get("asset_issuer")
    contract_address = attrs.get("asset_contract_address")
    has_classic_asset = not _value_is_blank(asset_code) and not _value_is_blank(asset_issuer)
    has_contract_asset = not _value_is_blank(contract_address)
    if not has_classic_asset and not has_contract_asset:
        raise ValidationError(
            {
                "asset_code": "Provide asset_code + asset_issuer, or asset_contract_address.",
                "asset_contract_address": "Provide asset_code + asset_issuer, or asset_contract_address.",
            }
        )

    errors = {}
    for field_name in ASSET_REQUIRED_TEXT_FIELDS:
        if _value_is_blank(attrs.get(field_name)):
            errors[field_name] = "This field is required for asset proposal."
    if errors:
        raise ValidationError(errors)

    try:
        validate_asset_payload(
            asset_code=asset_code,
            asset_issuer=asset_issuer,
            asset_contract_address=contract_address,
            require_onchain_verification=True,
        )
    except ValueError as exc:
        raise ValidationError(_map_asset_validation_error(str(exc))) from exc


def _asset_proposal_conflict_validation_error(conflict) -> ValidationError:
    return ValidationError(
        {
            'proposal_id': conflict.proposal.id,
            'non_field_errors': ASSET_PROPOSAL_CONFLICT_DETAIL,
        }
    )


def _raise_asset_proposal_conflict(conflict) -> None:
    raise AssetProposalConflictError(
        canonical_asset_contract_address=conflict.canonical_asset_contract_address,
        conflict=serialize_asset_proposal_conflict(conflict),
    )


def _map_asset_validation_error(message: str):
    if "Provide both asset_code and asset_issuer together." in message:
        return {
            "asset_code": message,
            "asset_issuer": message,
        }
    if "Provide asset_code + asset_issuer, or asset_contract_address." in message:
        return {
            "asset_code": message,
            "asset_issuer": message,
            "asset_contract_address": message,
        }
    if "asset_issuer" in message:
        return {"asset_issuer": message}
    if "asset_contract_address" in message or "Soroban RPC" in message:
        return {"asset_contract_address": message}
    if "Horizon" in message or "contract_id" in message:
        return {
            "asset_code": message,
            "asset_issuer": message,
        }
    return {"proposal_type": message}


# ---------------------------------------------------------------------------
# List / Detail serializers (flat, keep Proposal.asset_* fields)
# ---------------------------------------------------------------------------
class ProposalListSerializer(ProposalRepresentation, serializers.ModelSerializer):
    dao = ProposalDataSerializer(read_only=True)
    text = QuillField()
    logvote_set = LogVoteSerializer(many=True)
    payment_verification_status = serializers.SerializerMethodField()

    class Meta:
        model = Proposal
        fields = [
            "id",
            'dao',
            "proposed_by",
            "title",
            "text",
            "start_at",
            "end_at",
            "vote_for_result",
            "vote_against_result",
            "is_simple_proposal",
            "aqua_circulating_supply",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "discord_channel_url",
            "discord_channel_name",
            "discord_username",
            "last_updated_at",
            "created_at",
            "logvote_set",
            "percent_for_quorum",
            "ice_circulating_supply",
            "separate_side_quorum",
            "vote_for_issuer",
            "vote_against_issuer",
            "abstain_issuer",
            "vote_abstain_result",
            "proposal_type",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
            "asset_code",
            "asset_issuer",
            "asset_contract_address",
            "asset_issuer_information",
            "asset_token_description",
            "asset_holder_distribution",
            "asset_liquidity",
            "asset_trading_volume",
            "asset_audit_info",
            "asset_stellar_flags",
            "asset_related_projects",
            "asset_community_references",
            "asset_aquarius_traction",
            "asset_issuer_commitments",
        ]
        read_only_fields = [
            "separate_side_quorum",
        ]

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status


class ProposalDetailSerializer(ProposalRepresentation, serializers.ModelSerializer):
    dao = ProposalDataSerializer(read_only=True)
    text = QuillField()
    history_proposal = HistoryProposalSerializer(read_only=True, many=True)
    payment_verification_status = serializers.SerializerMethodField()

    class Meta:
        model = Proposal
        fields = [
            "id",
            'dao',
            "version",
            "proposed_by",
            "title",
            "text",
            "start_at",
            "end_at",
            "is_simple_proposal",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "last_updated_at",
            "vote_for_issuer",
            "vote_against_issuer",
            "vote_for_result",
            "vote_against_result",
            "aqua_circulating_supply",
            "discord_channel_url",
            "discord_channel_name",
            "discord_username",
            "history_proposal",
            "created_at",
            "percent_for_quorum",
            "ice_circulating_supply",
            "separate_side_quorum",
            "abstain_issuer",
            "vote_abstain_result",
            "proposal_type",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
            "asset_code",
            "asset_issuer",
            "asset_contract_address",
            "asset_issuer_information",
            "asset_token_description",
            "asset_holder_distribution",
            "asset_liquidity",
            "asset_trading_volume",
            "asset_audit_info",
            "asset_stellar_flags",
            "asset_related_projects",
            "asset_community_references",
            "asset_aquarius_traction",
            "asset_issuer_commitments",
        ]
        read_only_fields = [
            "separate_side_quorum",
        ]

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status


# The fields of ProposalDetailSerializer that carry what a proposal says or who wrote it, and
# the value each takes in an answer about a row the public endpoints do not serve.  The other
# fields describe the state of the payment and of the vote, and keep their values.
UNPUBLISHED_CONTENT_EMPTY_VALUES = {
    'proposed_by': '',
    'title': '',
    'text': '',
    'discord_channel_url': None,
    'discord_channel_name': None,
    'discord_username': None,
    'history_proposal': [],
    'onchain_action_args': [],
    **dict.fromkeys(ASSET_FIELDS, None),
}


def without_unpublished_content(data):
    """A ProposalDetailSerializer answer with every content field empty and every key kept."""
    return {**data, **UNPUBLISHED_CONTENT_EMPTY_VALUES}


# ---------------------------------------------------------------------------
# Create serializer — GENERAL only
# ---------------------------------------------------------------------------
class ProposalCreateSerializer(serializers.ModelSerializer):
    text = QuillField()
    title = serializers.CharField(max_length=256, trim_whitespace=False)
    transaction_hash = TransactionHashField(required=True, validators=[_hash_unique_validator()])
    discord_username = serializers.CharField(required=True, allow_null=True, max_length=64)
    payment_verification_status = serializers.SerializerMethodField()

    class Meta:
        model = Proposal
        fields = [
            "id",
            "proposed_by",
            "title",
            "text",
            "start_at",
            "end_at",
            "transaction_hash",
            "discord_channel_name",
            "discord_username",
            "envelope_xdr",
            "discord_channel_url",
            "proposal_type",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "draft",
            "last_updated_at",
            "created_at",
        ]
        read_only_fields = [
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "draft",
            "start_at",
            "end_at",
            "last_updated_at",
            "created_at",
            "discord_channel_name",
            "discord_channel_url",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
        ]
        extra_kwargs = {
            "envelope_xdr": {"required": True},
        }

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status

    def validate_transaction_hash(self, value):
        return _reject_hash_already_seen(value, other_column="new_transaction_hash")

    def validate_proposed_by(self, value):
        return _reject_unusable_account(value)

    def validate(self, attrs):
        proposal_type = attrs.get("proposal_type", Proposal.PROPOSAL_TYPE_GENERAL)


        if proposal_type != Proposal.PROPOSAL_TYPE_GENERAL:
            raise ValidationError(
                {"proposal_type": "Only GENERAL proposals are allowed via this endpoint."}
            )

        self._validate_general_payload(attrs)
        validate_no_matching_pending_create(attrs)
        return attrs

    def _validate_general_payload(self, attrs):
        """Reject any asset-related field that is present and non-blank."""
        errors = {}
        for field_name in ASSET_FIELDS:
            if not _value_is_blank(self.initial_data.get(field_name)):
                errors[field_name] = "General proposal does not support asset fields."
        if errors:
            raise ValidationError(errors)

    def create(self, validated_data):
        validated_data["draft"] = True
        validated_data["action"] = Proposal.TO_CREATE
        validated_data["proposal_type"] = Proposal.PROPOSAL_TYPE_GENERAL
        validated_data["onchain_execution_status"] = Proposal.ONCHAIN_EXECUTION_NOT_REQUIRED

        # Advisory only: the envelope is unsigned and client-supplied. Authorization happens
        # in proposal_transactions.check_transaction against Horizon.
        status = inspect_envelope(
            envelope_xdr=validated_data["envelope_xdr"],
            expected_payer=validated_data["proposed_by"],
            memo_expectation=build_memo_expectation(
                PURPOSE_CREATE,
                proposed_by=validated_data["proposed_by"],
                proposal_type=Proposal.PROPOSAL_TYPE_GENERAL,
                title=validated_data["title"],
                text_html=validated_data["text"].html,
            ),
            payment_amount=settings.PROPOSAL_CREATE_OR_UPDATE_COST,
        )
        validated_data["payment_status"] = status

        with _hash_staged_meanwhile_is_a_400('transaction_hash'):
            return super().create(validated_data)


# ---------------------------------------------------------------------------
# Create serializer — ASSET proposals only  (ADD_ASSET / REMOVE_ASSET)
# ---------------------------------------------------------------------------
class AssetProposalCreateSerializer(serializers.ModelSerializer):
    payment_verification_status = serializers.SerializerMethodField()
    text = QuillField()
    title = serializers.CharField(max_length=256, trim_whitespace=False)
    transaction_hash = TransactionHashField(required=True, validators=[_hash_unique_validator()])
    discord_username = serializers.CharField(required=True, allow_null=True, max_length=64)

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status

    def validate_transaction_hash(self, value):
        return _reject_hash_already_seen(value, other_column="new_transaction_hash")

    def validate_proposed_by(self, value):
        return _reject_unusable_account(value)

    class Meta:
        model = Proposal
        fields = [
            "id",
            "proposed_by",
            "title",
            "text",
            "start_at",
            "end_at",
            "transaction_hash",
            "discord_channel_name",
            "discord_username",
            "envelope_xdr",
            "discord_channel_url",
            "proposal_type",
            "asset_code",
            "asset_issuer",
            "asset_contract_address",
            "asset_issuer_information",
            "asset_token_description",
            "asset_holder_distribution",
            "asset_liquidity",
            "asset_trading_volume",
            "asset_audit_info",
            "asset_stellar_flags",
            "asset_related_projects",
            "asset_community_references",
            "asset_aquarius_traction",
            "asset_issuer_commitments",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "draft",
            "last_updated_at",
            "created_at",
        ]
        read_only_fields = [
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "draft",
            "start_at",
            "end_at",
            "last_updated_at",
            "created_at",
            "discord_channel_name",
            "discord_channel_url",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
        ]
        extra_kwargs = {
            "envelope_xdr": {"required": True},
            "proposal_type": {"required": True},
        }

    def validate_proposal_type(self, value):
        if value not in (Proposal.PROPOSAL_TYPE_ADD_ASSET, Proposal.PROPOSAL_TYPE_REMOVE_ASSET):
            raise ValidationError("Asset proposal type must be ADD_ASSET or REMOVE_ASSET.")
        return value

    def validate(self, attrs):
        if attrs.get("proposal_type") not in Proposal.ASSET_PROPOSAL_TYPES:
            raise ValidationError({"proposal_type": "Asset proposal type must be ADD_ASSET or REMOVE_ASSET."})
        validate_asset_payload_fields(attrs)
        conflict = find_active_asset_proposal_conflict(
            proposal_type=attrs["proposal_type"],
            asset_code=attrs.get("asset_code"),
            asset_issuer=attrs.get("asset_issuer"),
            asset_contract_address=attrs.get("asset_contract_address"),
        )
        if conflict is not None:
            raise _asset_proposal_conflict_validation_error(conflict)
        validate_no_matching_pending_create(attrs)
        return attrs

    def create(self, validated_data):
        validated_data["draft"] = True
        validated_data["action"] = Proposal.TO_CREATE
        validated_data["onchain_execution_status"] = Proposal.ONCHAIN_EXECUTION_PENDING

        # Advisory only: the envelope is unsigned and client-supplied. Authorization happens
        # in proposal_transactions.check_transaction against Horizon.
        status = inspect_envelope(
            envelope_xdr=validated_data["envelope_xdr"],
            expected_payer=validated_data["proposed_by"],
            memo_expectation=build_memo_expectation(
                PURPOSE_CREATE,
                proposed_by=validated_data["proposed_by"],
                proposal_type=validated_data["proposal_type"],
                title=validated_data["title"],
                text_html=validated_data["text"].html,
            ),
            payment_amount=settings.PROPOSAL_CREATE_OR_UPDATE_COST,
        )
        validated_data["payment_status"] = status

        # Set before the insert: the address is immutable once the row exists.
        if not normalize_asset_value(validated_data.get("asset_contract_address")):
            validated_data["asset_contract_address"] = derive_asset_contract_address(
                asset_code=validated_data.get("asset_code"),
                asset_issuer=validated_data.get("asset_issuer"),
                asset_contract_address=None,
            )

        with _hash_staged_meanwhile_is_a_400('transaction_hash'):
            return super().create(validated_data)


# ---------------------------------------------------------------------------
# Update / Submit serializers
# ---------------------------------------------------------------------------
class ProposalUpdateSerializer(serializers.ModelSerializer):  # think about joining with create serializer
    text = QuillField(read_only=True)
    new_text = QuillField()
    new_title = serializers.CharField(max_length=256, trim_whitespace=False)
    new_transaction_hash = TransactionHashField(required=True, validators=[_hash_unique_validator()])
    payment_verification_status = serializers.SerializerMethodField()

    class Meta:
        model = Proposal
        fields = [
            "id",
            "version",
            "proposed_by",
            "title",
            "text",
            "start_at",
            "end_at",
            "discord_channel_url",
            "discord_channel_name",
            "discord_username",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "last_updated_at",
            "created_at",
            "proposal_type",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
            "new_envelope_xdr",
            "new_transaction_hash",
            "new_title",
            "new_text",
        ]
        read_only_fields = [
            "id",
            "proposed_by",
            "start_at",
            "end_at",
            "version",
            "title",
            "text",
            "discord_channel_url",
            "discord_channel_name",
            "discord_username",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "last_updated_at",
            "created_at",
            "proposal_type",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
        ]
        extra_kwargs = {
            "new_text": {"required": True},
            "new_envelope_xdr": {"required": True},
        }

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status

    def validate_new_transaction_hash(self, value):
        return _reject_hash_already_seen(value, other_column="transaction_hash")

    def update(self, instance, validated_data):
        validated_data["action"] = Proposal.TO_UPDATE

        # Advisory only: the envelope is unsigned and client-supplied. Authorization happens
        # in proposal_transactions.check_transaction against Horizon.
        status = inspect_envelope(
            envelope_xdr=validated_data["new_envelope_xdr"],
            expected_payer=instance.proposed_by,
            memo_expectation=build_memo_expectation(
                PURPOSE_UPDATE,
                proposal_id=instance.id,
                title=validated_data["new_title"],
                text_html=validated_data["new_text"].html,
            ),
            payment_amount=settings.PROPOSAL_CREATE_OR_UPDATE_COST,
        )
        validated_data["payment_status"] = status
        # Any staging write re-arms the beat sweep: the marker records the hash whose
        # verdict was terminal, and re-staging the same hash with corrected content is the
        # normal recovery from a memo or payer mismatch.  The not-found clock restarts too.
        validated_data["payment_check_rejected_hash"] = None
        validated_data["payment_not_found_since"] = None
        validated_data["payment_retry_alerted"] = None

        with transaction.atomic():
            locked_instance = Proposal.objects.select_for_update().get(id=instance.id)
            if not _is_open_for_staging(locked_instance):
                raise NotFound()
            with _hash_staged_meanwhile_is_a_400('new_transaction_hash'):
                return super().update(locked_instance, validated_data)


class SubmitSerializer(serializers.ModelSerializer):
    payment_verification_status = serializers.SerializerMethodField()
    text = QuillField(read_only=True)
    new_transaction_hash = TransactionHashField(required=True, validators=[_hash_unique_validator()])

    start_at = serializers.DateTimeField(source='new_start_at')
    end_at = serializers.DateTimeField(source='new_end_at')

    class Meta:
        model = Proposal
        fields = [
            "id",
            "proposed_by",
            "title",
            "text",
            "start_at",
            "end_at",
            "discord_channel_url",
            "discord_channel_name",
            "discord_username",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "last_updated_at",
            "created_at",
            "proposal_type",
            "asset_code",
            "asset_issuer",
            "asset_contract_address",
            "asset_issuer_information",
            "asset_token_description",
            "asset_holder_distribution",
            "asset_liquidity",
            "asset_trading_volume",
            "asset_audit_info",
            "asset_stellar_flags",
            "asset_related_projects",
            "asset_community_references",
            "asset_aquarius_traction",
            "asset_issuer_commitments",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
            "new_envelope_xdr",
            "new_transaction_hash",
        ]
        read_only_fields = [
            "id",
            "proposed_by",
            "title",
            "text",
            "discord_channel_url",
            "discord_channel_name",
            "discord_username",
            "proposal_status",
            "payment_status",
            "payment_verification_status",
            "last_updated_at",
            "created_at",
            "proposal_type",
            "asset_code",
            "asset_issuer",
            "asset_contract_address",
            "asset_issuer_information",
            "asset_token_description",
            "asset_holder_distribution",
            "asset_liquidity",
            "asset_trading_volume",
            "asset_audit_info",
            "asset_stellar_flags",
            "asset_related_projects",
            "asset_community_references",
            "asset_aquarius_traction",
            "asset_issuer_commitments",
            "onchain_action_type",
            "onchain_action_args",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "onchain_execution_started_at",
            "onchain_execution_submitted_at",
            "onchain_execution_poll_count",
        ]
        extra_kwargs = {
            "start_at": {"required": True},
            "end_at": {"required": True},
            "new_envelope_xdr": {"required": True},
        }

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status

    def validate_new_transaction_hash(self, value):
        return _reject_hash_already_seen(value, other_column="transaction_hash")

    def validate(self, attrs):
        new_start_at = attrs["new_start_at"]
        new_end_at = attrs["new_end_at"]
        validate_weekly_queue_slot(new_start_at, new_end_at)

        if self.instance.is_asset_proposal:
            conflict = find_active_asset_proposal_conflict(proposal=self.instance)
            if conflict is not None:
                _raise_asset_proposal_conflict(conflict)

        if not self._is_queue_slot_available(new_start_at, new_end_at, self.instance.id):
            raise self._queue_slot_conflict_error()
        return attrs

    @staticmethod
    def _is_queue_slot_available(new_start_at, new_end_at, current_proposal_id: int) -> bool:
        return is_queue_slot_available(
            start_at=new_start_at,
            end_at=new_end_at,
            exclude_proposal_id=current_proposal_id,
        )

    @staticmethod
    def _queue_slot_conflict_error() -> ValidationError:
        return ValidationError(
            {
                "start_at": "The selected queue slot is already occupied by another proposal.",
                "end_at": "The selected queue slot is already occupied by another proposal.",
            }
        )

    def update(self, instance, validated_data):
        validated_data["action"] = Proposal.TO_SUBMIT

        # Advisory only: the envelope is unsigned and client-supplied. Authorization happens
        # in proposal_transactions.check_transaction against Horizon.
        status = inspect_envelope(
            envelope_xdr=validated_data["new_envelope_xdr"],
            expected_payer=instance.proposed_by,
            memo_expectation=build_memo_expectation(
                PURPOSE_SUBMIT,
                proposal_id=instance.id,
                start_at=validated_data["new_start_at"],
                end_at=validated_data["new_end_at"],
                legacy_text_html=instance.text.html,
            ),
            payment_amount=settings.PROPOSAL_SUBMIT_COST,
        )
        validated_data["payment_status"] = status
        # Any staging write re-arms the beat sweep: the marker records the hash whose
        # verdict was terminal, and re-staging the same hash with corrected content is the
        # normal recovery from a memo or payer mismatch.  The not-found clock restarts too.
        validated_data["payment_check_rejected_hash"] = None
        validated_data["payment_not_found_since"] = None
        validated_data["payment_retry_alerted"] = None

        with transaction.atomic():
            acquire_proposal_transition_lock()
            locked_instance = Proposal.objects.select_for_update().get(id=instance.id)
            discussed = (
                locked_instance.action == Proposal.TO_SUBMIT
                or locked_instance.last_updated_at <= timezone.now() - settings.DISCUSSION_TIME
            )
            if not _is_open_for_staging(locked_instance) or not discussed:
                raise NotFound()
            if locked_instance.is_asset_proposal:
                conflict = find_active_asset_proposal_conflict(proposal=locked_instance)
                if conflict is not None:
                    _raise_asset_proposal_conflict(conflict)
            if not self._is_queue_slot_available(
                validated_data["new_start_at"],
                validated_data["new_end_at"],
                locked_instance.id,
            ):
                raise self._queue_slot_conflict_error()
            with _hash_staged_meanwhile_is_a_400('new_transaction_hash'):
                return super().update(locked_instance, validated_data)


# ---------------------------------------------------------------------------
# Asset-token serializers
# ---------------------------------------------------------------------------
class AssetTokenProposalSerializer(serializers.ModelSerializer):
    payment_verification_status = serializers.SerializerMethodField()

    class Meta:
        model = Proposal
        fields = [
            "id",
            "proposal_type",
            "proposal_status",
            "payment_verification_status",
            "title",
            "start_at",
            "end_at",
            "new_start_at",
            "new_end_at",
            "vote_for_result",
            "vote_against_result",
            "vote_abstain_result",
            "percent_for_quorum",
            "ice_circulating_supply",
            "aqua_circulating_supply",
            "separate_side_quorum",
            "onchain_execution_status",
            "onchain_execution_tx_hash",
            "created_at",
            "last_updated_at",
        ]
        read_only_fields = [
            "percent_for_quorum",
            "ice_circulating_supply",
            "aqua_circulating_supply",
            "separate_side_quorum",
        ]

    def get_payment_verification_status(self, obj):
        return obj.payment_verification_status


# ---------------------------------------------------------------------------
# Proposal Queue serializers
# ---------------------------------------------------------------------------
class ProposalQueueSlotSerializer(serializers.ModelSerializer):
    proposal = serializers.IntegerField(source='proposal_id', read_only=True)
    proposal_title = serializers.CharField(source='proposal.title', read_only=True)
    proposal_status = serializers.CharField(source='proposal.proposal_status', read_only=True)

    class Meta:
        model = ProposalQueueSlot
        fields = [
            "proposal",
            "proposal_title",
            "proposal_status",
            "start_at",
            "end_at",
            "occupied_at",
        ]


class AssetTokenSerializer(serializers.ModelSerializer):
    asset_code = serializers.CharField(source="classic_code", allow_null=True, read_only=True)
    asset_issuer = serializers.CharField(source="classic_issuer", allow_null=True, read_only=True)
    asset_contract_address = serializers.CharField(source="contract_address", read_only=True)
    proposals = AssetTokenProposalSerializer(
        many=True, read_only=True, source="visible_proposals"
    )

    class Meta:
        model = AssetToken
        fields = [
            "asset_code",
            "asset_issuer",
            "asset_contract_address",
            "whitelisted",
            "proposals",
        ]
