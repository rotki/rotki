from __future__ import annotations

import json
import logging
import os
from itertools import batched
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, get_args

import requests
import rsqlite
from packaging import version as pversion
from packaging.version import InvalidVersion, Version
from sqlcipher3 import dbapi2 as sqlcipher  # pylint: disable=no-name-in-module

from rotkehlchen.api.websockets.typedefs import UserMessageRecord, WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.spam_assets import update_spam_assets
from rotkehlchen.chain.evm.types import NodeName
from rotkehlchen.concurrency import checkpoint
from rotkehlchen.db.accounting_rules import DBAccountingRules
from rotkehlchen.db.addressbook import DBAddressbook
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.settings import CachedSettings
from rotkehlchen.db.unresolved_conflicts import DBRemoteConflicts, build_rule_from_remote_data
from rotkehlchen.errors.asset import UnknownAsset
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError, cause_for_undecodable_body
from rotkehlchen.errors.serialization import ConversionError, DeserializationError
from rotkehlchen.fval import FVal
from rotkehlchen.globaldb.handler import GlobalDBHandler
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.catalog import deserialize_builtin_location
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.serialization.deserialize import deserialize_evm_address
from rotkehlchen.types import (
    CHAINS_WITH_NODES,
    AddressbookEntry,
    AddressbookType,
    ConnectorAssetMappingDeleteEntry,
    ConnectorAssetMappingUpdateEntry,
    CounterpartyAssetMappingDeleteEntry,
    CounterpartyAssetMappingUpdateEntry,
    OptionalChainAddress,
    SupportedBlockchain,
)
from rotkehlchen.user_messages import BadData, NetworkFailure
from rotkehlchen.utils.misc import is_production, ts_now
from rotkehlchen.utils.network import query_file
from rotkehlchen.utils.version_check import get_current_version

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rotkehlchen.accounting.accountant import Accountant
    from rotkehlchen.chain.aggregator import ChainsAggregator
    from rotkehlchen.chain.evm.accounting.structures import BaseEventSettings
    from rotkehlchen.db.dbhandler import DBCursor, DBHandler
    from rotkehlchen.user_messages import MessagesAggregator

from .constants import (
    LINKABLE_ACCOUNTING_PROPERTIES,
    LINKABLE_ACCOUNTING_SETTINGS_NAME,
    NO_ACCOUNTING_COUNTERPARTY,
    ConflictType,
    UpdateType,
)

logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)

# Errors a single category of remote updates can fail with. They all originate either from
# bad/incomplete remote data, from the data repo not being reachable, or from a problem writing
# to either of the two DB drivers. Each category is isolated with them so that a broken update
# for one of them is reported, leaves its version pending for a later retry and does not stop
# the other, independent categories.
REMOTE_UPDATE_ERRORS: Final = (
    RemoteError,
    DeserializationError,
    ConversionError,
    InputError,
    UnknownAsset,
    InvalidVersion,
    KeyError,
    TypeError,
    sqlcipher.Error,  # pylint: disable=no-member
    rsqlite.Error,  # pylint: disable=no-member
)
PENDING_RPC_NODES_UPDATE: Final = 'pending_rpc_nodes_update'
SPAM_ASSETS_UPDATE_BATCH_SIZE: Final = 10


class _RemoteRule(NamedTuple):
    event_type: HistoryEventType
    event_subtype: HistoryEventSubType
    counterparty: str
    settings: BaseEventSettings
    data: dict[str, Any]

    @property
    def properties(self) -> tuple[Any, ...]:
        """Compare stored flags and links separately from their effective setting values."""
        return (*self.settings.serialize_for_db(), self.data.get('links', {}))


def _accounting_rules_by_key(
        data: list[dict[str, Any]],
) -> dict[tuple[str, str, str], _RemoteRule]:
    """The last published definition of each type-level rule wins."""
    if not isinstance(data, list):
        raise RemoteError('Invalid accounting rules list', cause=FailureCause.BAD_DATA)

    rules = {}
    for entry in data:
        checkpoint()
        try:
            if (
                not isinstance(entry, dict) or
                not isinstance(entry['counterparty'], str | None) or
                not isinstance(links := entry.get('links', {}), dict) or
                any(not isinstance(entry[prop], bool) for prop in get_args(LINKABLE_ACCOUNTING_PROPERTIES)) or  # noqa: E501
                any(
                    prop not in get_args(LINKABLE_ACCOUNTING_PROPERTIES) or
                    name not in get_args(LINKABLE_ACCOUNTING_SETTINGS_NAME)
                    for prop, name in links.items()
                )
            ):
                raise DeserializationError('Invalid accounting rule properties')

            rule = _RemoteRule(
                event_type=HistoryEventType.deserialize(entry['event_type']),
                event_subtype=HistoryEventSubType.deserialize(entry['event_subtype']),
                counterparty=entry['counterparty'] if entry['counterparty'] is not None else NO_ACCOUNTING_COUNTERPARTY,  # noqa: E501
                settings=build_rule_from_remote_data(entry),
                data=entry,
            )
        except (KeyError, DeserializationError) as e:
            # Missing definitions could make an older default look authoritative.
            raise RemoteError(
                f'Failed to read remote accounting rule due to {e!s}', cause=FailureCause.BAD_DATA,
            ) from e

        rules[
            rule.event_type.serialize(), rule.event_subtype.serialize(), rule.counterparty,
        ] = rule

    return rules


class RotkiDataUpdater:
    """
    Handle updates from the rotki repository related to data that needs to be provided to
    the users. It includes:
    - Spam assets
    - RPC nodes
    - Contracts
    """

    def __init__(
            self,
            msg_aggregator: MessagesAggregator,
            user_db: DBHandler,
            chains_aggregator: ChainsAggregator | None = None,
            accountant: Accountant | None = None,
    ) -> None:
        self.msg_aggregator = msg_aggregator
        self.user_db = user_db
        self.chains_aggregator = chains_aggregator
        self.accountant = accountant  # its cached accounting rule statuses go stale on updates
        # an empty base ref is what the CI gives when the run is not triggered by a PR
        self.branch = os.getenv('GITHUB_BASE_REF') or 'develop'
        if is_production() or self.branch == 'master':
            self.branch = 'main'
        self.update_type_mappings = {  # better than dynamic getattr. More explicit, negligible memory overhead if any  # noqa: E501
            UpdateType.SPAM_ASSETS: self.update_spam_assets,
            UpdateType.RPC_NODES: self.update_rpc_nodes,
            UpdateType.CONTRACTS: self.update_contracts,
            UpdateType.GLOBAL_ADDRESSBOOK: self.update_global_addressbook,
            UpdateType.ACCOUNTING_RULES: self.update_accounting_rules,
            UpdateType.LOCATION_ASSET_MAPPINGS: self.update_location_asset_mappings,
            UpdateType.COUNTERPARTY_ASSET_MAPPINGS: self.update_counterparty_asset_mappings,
        }  # If we ever change this also change tests/unit/test_data_updates::reset_update_type_mappings  # noqa: E501
        self.version = get_current_version().our_version
        if __debug__ or self.version.is_devrelease:  # Use next higher version so updates intended for the next release are applied during release testing.  # noqa: E501
            if self.branch == 'bugfixes':
                self.version = Version(f'{self.version.major}.{self.version.minor}.{self.version.micro + 1}')  # noqa: E501
            else:  # develop & master
                self.version = Version(f'{self.version.major}.{self.version.minor + 1}.0')

    def update_single(
            self,
            update_type: UpdateType,
            from_version: int,
            to_version: int,
            limits: dict[str, dict],
    ) -> bool:
        """Common code to update a single type of data

        Check the updates in the inclusive range [from_version + 1, to_version] and apply
        the needed updates if any. Also save latest applied update type in the DB.

        A version is remembered only once its update function completed successfully. If
        downloading it, its payload or applying it fails the error is logged and this type of
        data stops being updated, so the failed version is left pending and retried by the next
        update check. Later versions of the same type are not applied on top of a missing one
        since they can depend on it.
        """
        for update_version in range(from_version + 1, to_version + 1):
            checkpoint()
            version_info = limits.get(str(update_version), {})  # json treats keys as string
            if not isinstance(version_info, dict):
                raise DeserializationError(
                    f'Invalid {update_type.value} limits for v{update_version}',
                )
            min_version = version_info.get('min_version', None)
            if min_version is not None:
                if not isinstance(min_version, str):
                    raise DeserializationError(f'Invalid min_version for {update_type.value} v{update_version}')  # noqa: E501
                p_min_version = pversion.parse(min_version)
                if p_min_version > self.version:
                    log.warning(f'Not updating {update_type.value} to {update_version=} due to {min_version=} and {self.version=}')  # noqa: E501
                    break  # stop iteration since all next versions will also hit this. User needs to update  # noqa: E501

            max_version = version_info.get('max_version', None)
            if max_version is not None:
                if not isinstance(max_version, str):
                    raise DeserializationError(f'Invalid max_version for {update_type.value} v{update_version}')  # noqa: E501
                p_max_version = pversion.parse(max_version)
                if p_max_version < self.version:
                    log.warning(f'Not updating {update_type.value} to {update_version=} due to {max_version=} and {self.version=}')  # noqa: E501
                    continue  # probably can never apply this update. Check next one

            file_url = f'https://raw.githubusercontent.com/rotki/data/{self.branch}/updates/{update_type.value}/v{update_version}.json'
            try:
                updates = query_file(file_url, True)
            except RemoteError as e:
                log.error(
                    'Failed to download %s update v%s due to %s. Leaving it unapplied so it is '
                    'retried by the next update check',
                    update_type.value,
                    update_version,
                    e,
                )
                return False

            updated_data = updates.get(update_type.value) if isinstance(updates, dict) else None
            if updated_data is None:
                log.error(
                    'Remote update %s does not contain %s key. Leaving it unapplied so it is '
                    'retried by the next update check',
                    file_url,
                    update_type.value,
                )
                return False

            # At this point we can apply the update. Type ignore is due to different sigs of data
            checkpoint()
            try:
                if update_type == UpdateType.ACCOUNTING_RULES and from_version > 0:
                    self._seed_accounting_defaults(from_version, limits)

                self.update_type_mappings[update_type](updated_data, update_version)  # type: ignore
            except REMOTE_UPDATE_ERRORS:
                log.exception(
                    'Failed to apply %s update v%s. Leaving it unapplied so it is '
                    'retried by the next update check',
                    update_type.value,
                    update_version,
                )
                return False

            checkpoint()
            with self.user_db.conn.write_ctx() as write_cursor:
                write_cursor.execute(  # this was the last update to be applied for this data type, so remember it  # noqa: E501
                    'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
                    (update_type.serialize(), update_version),
                )
                if update_type == UpdateType.RPC_NODES:
                    write_cursor.execute(
                        'DELETE FROM key_value_cache WHERE name=?',
                        (PENDING_RPC_NODES_UPDATE,),
                    )
        return True

    def _get_remote_info_json(self) -> dict[str, Any]:
        """Retrieve remote file with information for different updates

        May raise RemoteError if anything is wrong contacting github
        """
        url = f'https://raw.githubusercontent.com/rotki/data/{self.branch}/updates/info.json'
        try:
            response = requests.get(url=url, timeout=CachedSettings().get_timeout_tuple())
        except requests.exceptions.RequestException as e:
            raise RemoteError(
                f'Failed to query {url} during assets update: {e!s}',
                cause=FailureCause.NETWORK,
            ) from e

        try:
            json_data = response.json()
        except json.decoder.JSONDecodeError as e:
            raise RemoteError(
                f'Could not parse update info from {url} as json: {response.text}',
                cause=cause_for_undecodable_body(response.status_code),
            ) from e

        return json_data

    def update_spam_assets(self, data: list[dict[str, Any]], version: int) -> None:
        """
        Spam assets update code. Assets are also added to the globaldb if they don't exist
        locally
        """
        log.info(f'Applying update for spam assets to v{version}. {len(data)} tokens to add')
        for batch in batched(data, SPAM_ASSETS_UPDATE_BATCH_SIZE, strict=False):
            checkpoint()
            update_spam_assets(db=self.user_db, assets_info=list(batch))

    def update_rpc_nodes(self, data: list[dict[str, Any]], version: int) -> None:
        """RPC nodes update code. It also updates the user db with these default nodes."""
        log.info(f'Applying update for rpc nodes to v{version}')
        try:
            new_default_nodes: list[tuple[Any, ...]] = [
                (
                    node['name'],
                    node['endpoint'],
                    node['owned'],
                    node['active'],
                    str(FVal(node['weight'])),
                    node['blockchain'],
                )
                for node in data
            ]
        except (KeyError, TypeError, ValueError) as e:
            raise DeserializationError(f'Invalid RPC nodes update: {e}') from e

        with self.user_db.conn.read_ctx() as cursor:
            pending = cursor.execute(
                'SELECT value FROM key_value_cache WHERE name=?',
                (PENDING_RPC_NODES_UPDATE,),
            ).fetchone()
        if pending is not None and (saved := json.loads(pending[0]))['version'] == version:
            existing_default_nodes = saved['nodes']
            initial_user_nodes = saved['user_nodes']
        else:
            with GlobalDBHandler().conn.read_ctx() as cursor:
                existing_default_nodes = cursor.execute(
                    'SELECT * FROM default_rpc_nodes',
                ).fetchall()
            with self.user_db.conn.read_ctx() as cursor:
                initial_user_nodes = cursor.execute(
                    'SELECT name, endpoint, owned, blockchain FROM rpc_nodes',
                ).fetchall()
            # Save both snapshots before changing the user DB. A retry needs to distinguish
            # nodes inserted by this update from nodes the user had already added.
            with self.user_db.conn.write_ctx() as cursor:
                cursor.execute(
                    'INSERT OR REPLACE INTO key_value_cache(name, value) VALUES (?, ?)',
                    (PENDING_RPC_NODES_UPDATE, json.dumps({
                        'version': version,
                        'nodes': existing_default_nodes,
                        'user_nodes': initial_user_nodes,
                    })),
                )

        checkpoint()
        added, removed = self._update_user_nodes(
            existing_default_nodes=existing_default_nodes,
            new_default_nodes=new_default_nodes,
            initial_user_nodes=initial_user_nodes,
        )
        if self.chains_aggregator is not None:
            for manager in self.chains_aggregator.iterate_chain_managers_with_nodes():
                checkpoint()
                inquirer = manager.node_inquirer
                chain_added = {node for node in added if node.blockchain == inquirer.blockchain}
                chain_removed = {
                    node for node in removed if node.blockchain == inquirer.blockchain
                }
                if chain_added or chain_removed:
                    inquirer.refresh_nodes(added=chain_added, removed=chain_removed)
                    inquirer.connect_to_multiple_nodes([
                        node for node in self.user_db.get_rpc_nodes(
                            blockchain=inquirer.blockchain, only_active=True,
                        ) if node.node_info in chain_added
                    ])

        checkpoint()
        with GlobalDBHandler().conn.write_ctx() as cursor:
            cursor.execute('DELETE FROM default_rpc_nodes')
            cursor.executemany(
                'INSERT OR IGNORE INTO default_rpc_nodes(name, endpoint, owned, active, weight, blockchain) '  # noqa: E501
                'VALUES (?, ?, ?, ?, ?, ?)',
                new_default_nodes,
            )

    def _seed_accounting_defaults(self, version: int, limits: dict[str, dict]) -> None:
        """For profiles predating the cache, recover published defaults once before updating.
        Never assume that the rules currently stored by the user are the original defaults.
        """
        with self.user_db.conn.read_ctx() as cursor:
            if self.user_db.get_static_cache(cursor, DBCacheStatic.ACCOUNTING_RULE_DEFAULTS) is not None:  # noqa: E501
                return

        _, previous = self._fetch_accounting_rules(version, limits)
        with self.user_db.conn.write_ctx() as cursor:
            cursor.execute(
                'INSERT OR IGNORE INTO key_value_cache(name, value) VALUES (?, ?)',
                (
                    DBCacheStatic.ACCOUNTING_RULE_DEFAULTS.value,
                    json.dumps([rule.data for rule in previous.values()]),
                ),
            )

    def update_accounting_rules(
            self,
            data: list[dict[str, Any]],
            version: int,
            force_updates: bool = False,
    ) -> None:
        """Advance untouched defaults and offer conflicting updates for review."""
        log.info('Applying update for accounting rules to v%s', version)
        rules_db = DBAccountingRules(self.user_db)
        serialized_type = ConflictType.ACCOUNTING_RULE.serialize_for_db()
        conflicts = []
        incoming = _accounting_rules_by_key(data)
        with self.user_db.user_write() as cursor:
            defaults = _accounting_rules_by_key(json.loads(self.user_db.get_static_cache(
                cursor, DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
            ) or '[]'))
            for key, remote in incoming.items():
                checkpoint()
                row = cursor.execute(
                    'SELECT identifier, taxable, count_entire_amount_spend, count_cost_basis_pnl, '
                    'accounting_treatment, (SELECT json_group_object(property_name, setting_name) '
                    'FROM linked_rules_properties WHERE accounting_rule=a.identifier) '
                    'FROM accounting_rules AS a WHERE type=? AND subtype=? AND counterparty=? '
                    'AND is_event_specific=0', key,
                ).fetchone()
                if row is None:
                    rules_db.add_accounting_rule(
                        write_cursor=cursor, event_type=remote.event_type,
                        event_subtype=remote.event_subtype, counterparty=remote.counterparty,
                        rule=remote.settings, links=remote.data.get('links', {}),
                    )
                    continue

                local = (*row[1:5], json.loads(row[5]))
                previous = defaults.get(key)
                if (
                    not force_updates and local != remote.properties and
                    previous is not None and previous.properties == remote.properties
                ):
                    continue  # Keep a pending conflict or a decision to retain the local rule.

                cursor.execute(
                    'DELETE FROM unresolved_remote_conflicts WHERE type=? AND local_id=?',
                    (serialized_type, row[0]),
                )
                if local == remote.properties:
                    continue

                if not force_updates and (previous is None or local != previous.properties):
                    conflicts.append((row[0], json.dumps(remote.data), serialized_type))
                    continue

                rules_db.update_accounting_rule(
                    cursor=cursor, identifier=row[0], event_type=remote.event_type,
                    event_subtype=remote.event_subtype, counterparty=remote.counterparty,
                    rule=remote.settings, links=remote.data.get('links', {}),
                )

            if conflicts:
                DBRemoteConflicts.save_conflicts(cursor, conflicts)

            defaults.update(incoming)
            self.user_db.set_static_cache(
                write_cursor=cursor, name=DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
                value=json.dumps([rule.data for rule in defaults.values()]),
            )

        self._clear_cached_accounting_rule_statuses()
        if conflicts:
            self.msg_aggregator.add_message(
                message_type=WSMessageType.ACCOUNTING_RULE_CONFLICT,
                data={'num_of_conflicts': len(conflicts)},
            )

    def _clear_cached_accounting_rule_statuses(self) -> None:
        if self.accountant is not None:
            self.accountant.clear_processable_events_cache()

    def _fetch_accounting_rules(
            self,
            latest_version: int,
            limits: dict[str, dict],
    ) -> tuple[int, dict[tuple[str, str, str], _RemoteRule]]:
        """Fetch all applicable rules before acquiring the write lock."""
        applied_version, rules_data = 0, []
        for update_version in range(1, latest_version + 1):  # replay every applicable version
            checkpoint()
            if not isinstance(version_info := limits.get(str(update_version), {}), dict):
                raise RemoteError(
                    f'Invalid accounting rule limits for v{update_version}',
                    cause=FailureCause.BAD_DATA,
                )
            try:
                if (
                    (min_version := version_info.get('min_version')) is not None and
                    pversion.parse(min_version) > self.version
                ):
                    break  # all later versions are also unavailable for this rotki version
                if (
                    (max_version := version_info.get('max_version')) is not None and
                    pversion.parse(max_version) < self.version
                ):
                    continue
            except (TypeError, InvalidVersion) as e:
                raise RemoteError(
                    f'Invalid accounting rule limits for v{update_version}: {e!s}',
                    cause=FailureCause.BAD_DATA,
                ) from e

            file_url = f'https://raw.githubusercontent.com/rotki/data/{self.branch}/updates/{UpdateType.ACCOUNTING_RULES.value}/v{update_version}.json'
            remote = query_file(file_url, True)  # RemoteError here aborts before any DB change
            if not isinstance(remote, dict) or not isinstance(
                data := remote.get(UpdateType.ACCOUNTING_RULES.value), list,
            ):
                raise RemoteError(
                    f'Invalid accounting rules in {file_url}', cause=FailureCause.BAD_DATA,
                )

            rules_data.extend(data)
            applied_version = update_version

        if len(rules_data) == 0:  # do not wipe the user's rules if we got nothing to restore
            raise RemoteError(
                'Did not receive any accounting rules from the data repo',
                cause=FailureCause.BAD_DATA,
            )

        return applied_version, _accounting_rules_by_key(rules_data)

    def reset_accounting_rules(self) -> None:
        """Reset all of the user's accounting rules to rotki's current defaults.

        This is the same set of rules a fresh user gets for their rotki version. Every applicable
        remote update is fetched into memory first and only once everything has been fetched
        successfully are the user's rules wiped and the defaults applied, in a single transaction.
        This is destructive: all user customizations, event-specific rules and any unresolved
        accounting rule conflicts are removed.

        May raise:
        - RemoteError: if the rotki data repo could not be reached or returned no rules. The
        user's existing rules are left untouched in that case.
        """
        if (
            not isinstance(metadata := self._get_remote_info_json(), dict) or
            not isinstance(info := metadata.get(UpdateType.ACCOUNTING_RULES.value), dict) or
            type(info.get('latest')) is not int or
            not isinstance(limits := info.get('limits', {}), dict)
        ):
            raise RemoteError('Invalid accounting rule metadata', cause=FailureCause.BAD_DATA)

        applied_version, defaults = self._fetch_accounting_rules(info['latest'], limits)

        checkpoint()
        rules_db = DBAccountingRules(self.user_db)
        with self.user_db.conn.write_ctx() as write_cursor:
            write_cursor.execute('DELETE FROM linked_rules_properties')
            write_cursor.execute(
                'DELETE FROM unresolved_remote_conflicts WHERE type=?',
                (ConflictType.ACCOUNTING_RULE.serialize_for_db(),),
            )
            write_cursor.execute('DELETE FROM accounting_rules')  # cascades accounting_rule_events
            rules_db.mark_cost_basis_stale(write_cursor=write_cursor)
            write_cursor.execute(
                'INSERT OR REPLACE INTO settings(name, value) VALUES (?, ?)',
                (UpdateType.ACCOUNTING_RULES.serialize(), applied_version),
            )
            for remote in defaults.values():
                rules_db.add_accounting_rule(
                    write_cursor=write_cursor,
                    event_type=remote.event_type,
                    event_subtype=remote.event_subtype,
                    counterparty=remote.counterparty,
                    rule=remote.settings,
                    links=remote.data.get('links', {}),
                )
            self.user_db.set_static_cache(
                write_cursor=write_cursor, name=DBCacheStatic.ACCOUNTING_RULE_DEFAULTS,
                value=json.dumps([rule.data for rule in defaults.values()]),
            )

        self._clear_cached_accounting_rule_statuses()

    def update_contracts(self, data: dict[str, Any], version: int) -> None:
        """
        Updates evm contracts and ABIs in globaldb.
        If an ABI already exists in the db, it is reused.
        If a contract (address + chain id) exists, it is replaced by the remote counterpart.
        """
        log.info(f'Applying update for contracts to v{version}')
        remote_id_to_local_id = {}
        for single_abi_data in data['abis_data']:
            checkpoint()
            # store a mapping of the virtual id to the id in the user's globaldb
            abi_id = GlobalDBHandler.get_or_write_abi(
                serialized_abi=single_abi_data['value'],
                abi_name=single_abi_data.get('name'),
            )
            remote_id_to_local_id[single_abi_data['id']] = abi_id

        new_contracts_data = []
        for single_contract_data in data['contracts_data']:
            checkpoint()
            if single_contract_data['abi'] not in remote_id_to_local_id:
                self.msg_aggregator.add_error(
                    f'ABI with id {single_contract_data["abi"]} was missing in a contracts '
                    f'update. Please report it to the rotki team.',
                    classification=BadData(
                        record=UserMessageRecord.DATA_UPDATE,
                        error='Contract ABI missing',
                    ),
                )
                continue
            new_contracts_data.append((
                single_contract_data['address'],
                single_contract_data['chain_id'],
                remote_id_to_local_id[single_contract_data['abi']],
                single_contract_data['deployed_block'],
            ))

        checkpoint()
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO contract_data(address, chain_id, abi, deployed_block) VALUES(?, ?, ?, ?)',  # noqa: E501
                new_contracts_data,
            )

    def update_global_addressbook(self, data: list[dict[str, Any]], version: int) -> None:
        """Applies global addressbook updates"""
        log.info(f'Applying update for addressbook to v{version}')
        db_addressbook = DBAddressbook(self.user_db)
        entries_to_add = []
        for raw_entry in data:
            checkpoint()
            try:
                address = deserialize_evm_address(raw_entry['address'])
                blockchain = SupportedBlockchain.deserialize(raw_entry['blockchain']) if raw_entry['blockchain'] else None  # noqa: E501
            except DeserializationError as e:
                self.msg_aggregator.add_error(
                    f'Could not deserialize address {raw_entry["address"]} or blockchain '
                    f'{raw_entry["blockchain"]} that was seen in a global addressbook update. '
                    f'Please report it to the rotki team. {e!s}',
                    classification=BadData(record=UserMessageRecord.DATA_UPDATE, error=str(e)),
                )
                continue

            entry = AddressbookEntry(
                address=address,
                name=raw_entry['new_name'],
                blockchain=blockchain,
            )
            existing_name = db_addressbook.get_addressbook_entry_name(
                book_type=AddressbookType.GLOBAL,
                chain_address=OptionalChainAddress(
                    address=address,
                    blockchain=blockchain,
                ),
            )
            if existing_name is None:
                entries_to_add.append(entry)
            elif raw_entry.get('old_name') is not None and existing_name == raw_entry['old_name']:
                # If old_name is specified, replace the entry with the old name.
                db_addressbook.delete_addressbook_entries(
                    book_type=AddressbookType.GLOBAL,
                    chain_addresses=[OptionalChainAddress(
                        address=address,
                        blockchain=blockchain,
                    )],
                )
                entries_to_add.append(entry)
            else:
                log.debug(
                    f'Global address book entry for address {address} and blockchain '
                    f'{blockchain} already exists (probably was input by the user). '
                    f'Update for this entry will not be applied.',
                )
                continue

        checkpoint()
        with GlobalDBHandler().conn.write_ctx() as write_cursor:
            db_addressbook.add_or_update_addressbook_entries(
                write_cursor=write_cursor,
                entries=entries_to_add,
            )

    def update_location_asset_mappings(self, data: dict[str, list[dict[str, Any]]], version: int) -> None:  # noqa: E501
        """Applies connector asset mappings updates in the global DB. The update type and the
        data repo keep the old names: the connector is `location` and its symbol
        `location_symbol`."""
        remote_names = {'location': 'connector', 'location_symbol': 'connector_symbol'}
        self._process_mapping_updates(
            data={
                kind: [{remote_names.get(key, key): value for key, value in entry.items()} for entry in entries]  # noqa: E501
                for kind, entries in data.items()
            },
            mapping_type='connector',
            update_functions=(
                (GlobalDBHandler.delete_connector_asset_mappings, ConnectorAssetMappingDeleteEntry, 'deletions'),  # noqa: E501
                (GlobalDBHandler.update_connector_asset_mappings, ConnectorAssetMappingUpdateEntry, 'updates'),  # noqa: E501
                (GlobalDBHandler.add_connector_asset_mappings, ConnectorAssetMappingUpdateEntry, 'additions'),  # noqa: E501
            ),
            version=version,
        )

    def update_counterparty_asset_mappings(self, data: dict[str, list[dict[str, Any]]], version: int) -> None:  # noqa: E501
        """Applies counterparty asset mappings updates in the global DB"""
        self._process_mapping_updates(
            data=data,
            mapping_type='counterparty',
            update_functions=(
                (GlobalDBHandler.delete_counterparty_asset_mappings, CounterpartyAssetMappingDeleteEntry, 'deletions'),  # noqa: E501
                (GlobalDBHandler.update_counterparty_asset_mappings, CounterpartyAssetMappingUpdateEntry, 'updates'),  # noqa: E501
                (GlobalDBHandler.add_counterparty_asset_mappings, CounterpartyAssetMappingUpdateEntry, 'additions'),  # noqa: E501
            ),
            version=version,
        )

    def _process_mapping_updates(
            self,
            data: dict[str, list[dict[str, Any]]],
            mapping_type: Literal['connector', 'counterparty'],
            update_functions: tuple[tuple[Callable, type, str], ...],
            version: int,
    ) -> None:
        """Common implementation for processing both connector and counterparty asset mapping updates"""  # noqa: E501
        log.info(f'Applying update for {mapping_type} asset mappings to v{version}')
        for update_function, entry_type, raw_data_key in update_functions:
            checkpoint()
            entries, raw_data = [], data.get(raw_data_key)
            if raw_data is None:
                continue  # no data to update

            for raw_entry in raw_data:
                checkpoint()
                try:
                    if (asset_id := raw_entry.get('asset')) is not None:
                        raw_entry['asset'] = Asset(asset_id)
                    if (raw_connector := raw_entry.get('connector')) is not None:
                        raw_entry['connector'] = deserialize_builtin_location(raw_connector)
                    entries.append(entry_type.deserialize(raw_entry))  # type: ignore[attr-defined]  # they all implement deserialize()
                except DeserializationError as e:
                    log.error(f'Could not deserialize {entry_type.__name__} {raw_entry!s}: {e!s}')

            checkpoint()
            update_function(entries=entries, skip_errors=True)

    def check_for_updates(self, updates: Sequence[UpdateType] = tuple(UpdateType)) -> None:
        """Retrieve the information about the latest available update

        Each type of data is updated independently of the others. A failure to update one of them
        is reported and leaves its versions pending for the next update check while the rest are
        still applied.
        """
        log.debug('Checking for remote updates')
        failed = False
        with self.user_db.conn.read_ctx() as cursor:
            warn_on_failure = cursor.execute(
                'SELECT 1 FROM key_value_cache WHERE name=?',
                (DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS.value,),
            ).fetchone() is None
        checkpoint()
        try:
            remote_information = self._get_remote_info_json()
        except RemoteError as e:
            log.error(f'Could not retrieve json update information due to {e!s}')
            failed = True
        else:
            for update_type in updates:
                checkpoint()
                try:
                    if not isinstance(remote_information, dict):
                        raise DeserializationError('Remote update info is not an object')
                    info = remote_information[update_type.value]
                    if not isinstance(info, dict):
                        raise DeserializationError(f'Invalid {update_type.value} update info')
                    latest_version = info['latest']
                    if type(latest_version) is not int or latest_version < 0:
                        raise DeserializationError(
                            f'Invalid latest version for {update_type.value}',
                        )
                    limits = info.get('limits', {})
                    if not isinstance(limits, dict):
                        raise DeserializationError(f'Invalid limits for {update_type.value}')

                    with self.user_db.conn.read_ctx() as cursor:
                        local_version = self._check_for_last_version(
                            cursor=cursor,
                            update_type=update_type,
                        )
                    log.debug(
                        'For update_type=%s we have local_version=%s and latest_version=%s',
                        update_type,
                        local_version,
                        latest_version,
                    )
                    if local_version < latest_version and not self.update_single(
                            update_type=update_type,
                            from_version=local_version,
                            to_version=latest_version,
                            limits=limits,
                    ):
                        failed = True
                        if warn_on_failure:
                            self.msg_aggregator.add_warning(
                                f'Failed to update {update_type.value.replace("_", " ")}. It will be retried later.',  # noqa: E501
                                classification=NetworkFailure(
                                    record=UserMessageRecord.DATA_UPDATE,
                                    error=f'{update_type.value} update not applied',
                                ),
                            )
                except REMOTE_UPDATE_ERRORS as e:
                    failed = True
                    log.exception(
                        'Failed to update %s. Continuing with the rest of the updates',
                        update_type.value,
                    )
                    if warn_on_failure:
                        self.msg_aggregator.add_warning(
                            f'Failed to update {update_type.value.replace("_", " ")}. It will be retried later.',  # noqa: E501
                            classification=NetworkFailure(
                                record=UserMessageRecord.DATA_UPDATE,
                                error=str(e),
                            ),
                        )

        if set(updates) != set(UpdateType):
            return  # partial migration checks must not change the full check's retry schedule

        checkpoint()
        with self.user_db.user_write() as cursor:
            cursor.execute(
                'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                (DBCacheStatic.LAST_DATA_UPDATES_TS.value, str(now := ts_now())),
            )
            if failed:
                cursor.execute(
                    'INSERT OR REPLACE INTO key_value_cache (name, value) VALUES (?, ?)',
                    (DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS.value, str(now)),
                )
            else:
                cursor.execute(
                    'DELETE FROM key_value_cache WHERE name=?',
                    (DBCacheStatic.LAST_DATA_UPDATES_FAILED_TS.value,),
                )

    @staticmethod
    def _check_for_last_version(cursor: DBCursor, update_type: UpdateType) -> int:
        """This method checks the database for the last local version of `update_type`"""
        found_version = cursor.execute(
            'SELECT value FROM settings WHERE name=?',
            (update_type.serialize(),),
        ).fetchone()
        if found_version is None:
            return 0
        try:
            return int(found_version[0])
        except ValueError as e:
            raise DeserializationError(f'Invalid local version for {update_type.value}') from e

    def _update_user_nodes(
            self,
            existing_default_nodes: list[tuple[Any, ...]],
            new_default_nodes: list[tuple[Any, ...]],
            initial_user_nodes: list[tuple[Any, ...]],
    ) -> tuple[set[NodeName], set[NodeName]]:
        """Updates the user nodes using the default nodes from the global db.

        This function does the following:
        1. Compares the previous default rpc nodes to the new ones,
        and the difference is deleted from the user db.
        2. Adds the new default rpc nodes to the user db.

        Returns added and removed identities for supported chains only. Unsupported nodes in
        the new defaults are stored, and absent unsupported defaults are deleted as usual.

        indexes 1 & 2 -> endpoint of node
        indexes 5 & 6 -> blockchain of node
        """
        with self.user_db.conn.read_ctx() as cursor:
            current_user_nodes = {
                (node[1], node[3]): node for node in cursor.execute(
                    'SELECT name, endpoint, owned, blockchain FROM rpc_nodes',
                )
            }
        user_rpc_nodes = set(current_user_nodes)

        # check for nodes to delete for the user
        nodes_to_delete = (
            {(node[2], node[6]) for node in existing_default_nodes} -
            {(node[1], node[5]) for node in new_default_nodes}
        ) & user_rpc_nodes
        # determine the nodes to add to the user db by checking if they are already present.
        nodes_to_add = [
            node_to_add
            for node_to_add in new_default_nodes
            if (node_to_add[1], node_to_add[5]) not in user_rpc_nodes
        ]
        with self.user_db.user_write() as write_cursor:
            if nodes_to_delete:
                log.debug('Deleting %s nodes from user database...', nodes_to_delete)
                write_cursor.executemany(
                    'DELETE FROM rpc_nodes WHERE endpoint=? AND blockchain=?',
                    list(nodes_to_delete),
                )
            log.debug('Adding %s nodes to the user database...', nodes_to_add)
            write_cursor.executemany(
                'INSERT INTO rpc_nodes(name, endpoint, owned, active, weight, blockchain) '
                'VALUES(?, ?, ?, ?, ?, ?)',
                nodes_to_add,
            )
        node_chains = {chain.value: chain for chain in CHAINS_WITH_NODES}
        old_keys = {(node[2], node[6]) for node in existing_default_nodes}
        new_keys = {(node[1], node[5]) for node in new_default_nodes}
        initial_user_keys = {(node[1], node[3]) for node in initial_user_nodes}
        available_keys = user_rpc_nodes | {(node[1], node[5]) for node in nodes_to_add}
        return (
            {NodeName(
                name=node[0], endpoint=node[1], owned=bool(node[2]),
                blockchain=node_chains[node[5]],
            ) for node in new_default_nodes
                if node[5] in node_chains and (node[1], node[5]) not in initial_user_keys and
                (node[1], node[5]) not in old_keys and
                (node[1], node[5]) in available_keys},
            {NodeName(
                name=current[0], endpoint=current[1], owned=bool(current[2]),
                blockchain=node_chains[current[3]],
            ) for node in initial_user_nodes
                if node[3] in node_chains and (node[1], node[3]) in old_keys - new_keys
                for current in (current_user_nodes.get((node[1], node[3]), node),)},
        )
