import contextlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.cost_basis.multi_trade import multi_trades
from rotkehlchen.accounting.cost_basis.swap_lookahead import (
    IgnoredAwarePairLookup,
    is_digixdao_refund,
)
from rotkehlchen.accounting.cost_basis.uniswap import NFT_POOLS
from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.chain.ethereum.modules.compound.constants import CPT_COMPOUND
from rotkehlchen.chain.evm.accounting.structures import (
    BaseEventSettings,
    TxAccountingTreatment,
)
from rotkehlchen.chain.evm.decoding.thegraph.constants import CPT_THEGRAPH
from rotkehlchen.db.cache import mark_stale_from_ts
from rotkehlchen.db.constants import (
    LINKABLE_ACCOUNTING_PROPERTIES,
    LINKABLE_ACCOUNTING_SETTINGS_NAME,
    NO_ACCOUNTING_COUNTERPARTY,
    ConflictType,
)
from rotkehlchen.db.filtering import AccountingRulesFilterQuery, HistoryEventFilterQuery
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.db.settings import DEFAULT_INCLUDE_CRYPTO2CRYPTO, DEFAULT_INCLUDE_GAS_COSTS
from rotkehlchen.db.utils import get_query_chunks
from rotkehlchen.errors.misc import InputError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.exchanges.margin import margin_position_rule
from rotkehlchen.history.events.structures.eth2 import EthStakingEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.tasks.historical_balances import STAKING_REWARD_PROTOCOLS
from rotkehlchen.utils.misc import get_chunks

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.db.drivers.sqlite import DBCursor
    from rotkehlchen.history.events.structures.base import HistoryBaseEntry


logger = logging.getLogger(__name__)
log = RotkehlchenLogsAdapter(logger)


@dataclass(init=True, repr=True, eq=True, order=False, unsafe_hash=False, frozen=False)
class RuleInformation:
    """
    Represent a rule and the events it applies to.

    For type-based rules, event_ids is None and the rule applies to all events matching
    the type/subtype/counterparty combination.
    For event-specific rules, event_ids lists the linked events, or is None if none remain.

    links contains the properties in rule that have been linked to an accounting setting.
    """
    identifier: int
    is_event_specific: bool
    event_ids: list[int] | None
    event_key: tuple[HistoryEventType, HistoryEventSubType, str | None]
    rule: BaseEventSettings
    links: dict[str, str]


class DBAccountingRules:

    def __init__(self, db_handler: DBHandler) -> None:
        self.db = db_handler

    @staticmethod
    def mark_cost_basis_stale(
            write_cursor: DBCursor,
            event_ids: Sequence[int] | None = None,
            event_keys: Sequence[tuple[HistoryEventType, HistoryEventSubType]] = (),
    ) -> None:
        """Mark the materialized cost basis as stale from the first event a rule change affects.

        A rule affects the events linked to it, and a rule of a type the events of that type
        and subtype, including exits that use a reward or position rule indirectly.
        The rule also decides whether the event pairs with a later one. Without either argument, as
        for an import or reset, everything is stale. The balances are not affected by the rules.
        """

        if event_ids is None and len(event_keys) == 0:
            from_ts = 0
        else:
            timestamps = [
                row[0] for chunk, placeholders in get_query_chunks(event_ids or [])
                if (row := write_cursor.execute(
                    f'SELECT MIN(timestamp) FROM history_events WHERE identifier IN ({placeholders})',  # noqa: E501
                    chunk,
                ).fetchone()) is not None
            ] + [
                row[0] for event_type, event_subtype in event_keys
                if (row := write_cursor.execute(
                    'SELECT MIN(timestamp) FROM history_events WHERE type=? AND subtype=?',
                    (event_type.serialize(), event_subtype.serialize()),
                ).fetchone()) is not None
            ]
            if (HistoryEventType.RECEIVE, HistoryEventSubType.REWARD) in event_keys:
                # Stake exits and Graph migrations can include a reward without a reward event.
                placeholders = ','.join('?' * len(STAKING_REWARD_PROTOCOLS))
                timestamps.append(write_cursor.execute(
                    'SELECT MIN(H.timestamp) FROM chain_events_info C '
                    'JOIN history_events H ON H.identifier=C.identifier '
                    f'WHERE (C.counterparty IN ({placeholders}) AND H.type=? AND H.subtype=?) '
                    'OR (C.counterparty=? AND H.type=? AND H.subtype=?)',
                    (
                        *STAKING_REWARD_PROTOCOLS, HistoryEventType.STAKING.serialize(),
                        HistoryEventSubType.REMOVE_ASSET.serialize(),
                        CPT_THEGRAPH, HistoryEventType.INFORMATIONAL.serialize(),
                        HistoryEventSubType.NONE.serialize(),
                    ),
                ).fetchone()[0])
            if (HistoryEventType.SPEND, HistoryEventSubType.RETURN_WRAPPED) in event_keys:
                # Partial withdrawals use the exit rule while the NFT stays in the wallet.
                placeholders = ','.join('?' * len(NFT_POOLS))
                timestamps.append(write_cursor.execute(
                    'SELECT MIN(H.timestamp) FROM chain_events_info C '
                    'JOIN history_events H ON H.identifier=C.identifier '
                    f'WHERE C.counterparty IN ({placeholders}) AND H.type=? AND H.subtype=?',
                    (
                        *NFT_POOLS, HistoryEventType.WITHDRAWAL.serialize(),
                        HistoryEventSubType.WITHDRAW_FROM_PROTOCOL.serialize(),
                    ),
                ).fetchone()[0])
            if (min_ts := min((ts for ts in timestamps if ts is not None), default=None)) is None:
                return  # no event is affected
            from_ts = min_ts

        mark_stale_from_ts(write_cursor=write_cursor, from_ts=from_ts, include_balances=False)

    @classmethod
    def _rule_for_string(
            cls,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            event_ids: list[int] | None = None,
    ) -> str:
        base_rule = f'Rule for ({event_type.serialize()}, {event_subtype.serialize()}, {counterparty})'  # noqa: E501
        if event_ids is not None:
            return f'{base_rule} with event ids {event_ids}'
        return base_rule

    def add_accounting_rule(
            self,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
            force_update: bool = False,
            event_ids: list[int] | None = None,
            write_cursor: DBCursor | None = None,
    ) -> int:
        """
        Adds a single accounting rule to the database and returns the identifier
        of the created rule.

        For event-specific rules (when event_ids is provided), removes the event IDs from any existing rules.
        Then either adds them to an existing event-specific rule with identical settings
        (type/subtype/counterparty and all rule properties) or creates a new event-specific rule.

        A write_cursor can be passed when the caller already holds an open write transaction
        (e.g. when adding many rules atomically) so we reuse it instead of opening a nested one.

        May raise:
        - InputError: If the combination of type, subtype and counterparty already exists
        and we are not force updating.
        """  # noqa: E501
        if write_cursor is not None:
            return self._add_accounting_rule(
                write_cursor=write_cursor,
                event_type=event_type,
                event_subtype=event_subtype,
                counterparty=counterparty,
                rule=rule,
                links=links,
                force_update=force_update,
                event_ids=event_ids,
            )

        with self.db.conn.write_ctx() as cursor:
            return self._add_accounting_rule(
                write_cursor=cursor,
                event_type=event_type,
                event_subtype=event_subtype,
                counterparty=counterparty,
                rule=rule,
                links=links,
                force_update=force_update,
                event_ids=event_ids,
            )

    def _add_accounting_rule(
            self,
            write_cursor: DBCursor,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
            force_update: bool,
            event_ids: list[int] | None,
    ) -> int:
        """Add a single rule with the provided write cursor. See add_accounting_rule."""
        if event_ids is not None and len(event_ids) > 0:
            self.mark_cost_basis_stale(write_cursor=write_cursor, event_ids=event_ids)
        else:
            self.mark_cost_basis_stale(
                write_cursor=write_cursor,
                event_keys=[(event_type, event_subtype)],
            )
        if event_ids is not None and len(event_ids) > 0:
            write_cursor.executemany(  # remove event IDs from any existing rules first
                'DELETE FROM accounting_rule_events WHERE event_id=?',
                [(event_id,) for event_id in event_ids],
            )

            # Linked properties take their value from settings, even if the stored flags agree.
            for rule_id, stored_links in write_cursor.execute(
                'SELECT identifier, (SELECT json_group_object(property_name, setting_name) '
                'FROM linked_rules_properties WHERE accounting_rule=accounting_rules.identifier) '
                'FROM accounting_rules '
                'WHERE type=? AND subtype=? AND counterparty=? AND is_event_specific=1 '
                'AND taxable=? AND count_entire_amount_spend=? AND count_cost_basis_pnl=? '
                'AND accounting_treatment IS ?',
                (
                    event_type.serialize(),
                    event_subtype.serialize(),
                    counterparty if counterparty is not None else NO_ACCOUNTING_COUNTERPARTY,
                    *rule.serialize_for_db(),
                ),
            ):
                if json.loads(stored_links) != links:
                    continue

                write_cursor.executemany(
                    'INSERT INTO accounting_rule_events(rule_id, event_id) VALUES (?, ?)',
                    ((rule_id, event_id) for event_id in event_ids),
                )
                return rule_id

        verb = 'INSERT OR REPLACE' if force_update else 'INSERT'
        try:
            write_cursor.execute(
                f'{verb} INTO accounting_rules(type, subtype, counterparty, taxable, '
                'count_entire_amount_spend, count_cost_basis_pnl, '
                'accounting_treatment, is_event_specific) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING identifier',  # noqa: E501
                (
                    event_type.serialize(),
                    event_subtype.serialize(),
                    counterparty if counterparty is not None else NO_ACCOUNTING_COUNTERPARTY,
                    *rule.serialize_for_db(),
                    event_ids is not None and len(event_ids) > 0,
                ),
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'{self._rule_for_string(event_type=event_type, event_subtype=event_subtype, counterparty=counterparty, event_ids=event_ids)} already exists',  # noqa: E501
            ) from e

        inserted_rule_id = write_cursor.fetchone()[0]
        if event_ids is not None:
            write_cursor.executemany(
                'INSERT OR REPLACE INTO accounting_rule_events(rule_id, event_id) VALUES (?, ?)',
                ((inserted_rule_id, event_id) for event_id in event_ids),
            )

        for property_name, setting_name in links.items():
            self.add_linked_setting(
                write_cursor=write_cursor,
                rule_identifier=inserted_rule_id,
                rule_property=property_name,
                setting_name=setting_name,
            )

        return inserted_rule_id

    def remove_accounting_rule(self, rule_id: int) -> tuple[list[int] | None, HistoryEventType, HistoryEventSubType, str | None]:  # noqa: E501
        """
        Delete an accounting using its identifier. Returns the event identifiers and other info for the rule.
        May raise:
        - InputError if the rule doesn't exist
        """  # noqa: E501
        with self.db.conn.write_ctx() as write_cursor:
            write_cursor.execute(
                'SELECT type, subtype, counterparty, is_event_specific FROM accounting_rules '
                'WHERE identifier=?',
                (rule_id,),
            )
            if (entry := write_cursor.fetchone()) is None:
                raise InputError(f'Rule with id {rule_id} does not exist')

            event_type = HistoryEventType.deserialize(entry[0])
            event_subtype = HistoryEventSubType.deserialize(entry[1])
            counterparty = None if entry[2] == NO_ACCOUNTING_COUNTERPARTY else entry[2]

            # get event IDs associated with this rule before deletion
            event_ids = event_ids if len(event_ids := [row[0] for row in write_cursor.execute(
                'SELECT event_id FROM accounting_rule_events WHERE rule_id=?',
                (rule_id,),
            )]) > 0 else None
            if entry[3]:
                self.mark_cost_basis_stale(write_cursor=write_cursor, event_ids=event_ids or [])
            else:
                self.mark_cost_basis_stale(
                    write_cursor=write_cursor,
                    event_keys=[(event_type, event_subtype)],
                )

            write_cursor.execute(
                'DELETE FROM linked_rules_properties WHERE accounting_rule=?',
                (rule_id,))
            write_cursor.execute(
                'DELETE FROM unresolved_remote_conflicts WHERE type=? AND local_id=?',
                (ConflictType.ACCOUNTING_RULE.serialize_for_db(), rule_id),
            )
            write_cursor.execute(
                'DELETE FROM accounting_rules WHERE identifier=?',
                (rule_id,),
            )
            # accounting_rule_events entries are automatically deleted via CASCADE
            if write_cursor.rowcount != 1:
                # we know that at max there is one due to the primary key in the table
                raise InputError(f'Rule with id {rule_id} does not exist')

            return event_ids, event_type, event_subtype, counterparty

    def update_accounting_rule(
            self,
            event_type: HistoryEventType,
            event_subtype: HistoryEventSubType,
            counterparty: str | None,
            rule: BaseEventSettings,
            links: dict[LINKABLE_ACCOUNTING_PROPERTIES, LINKABLE_ACCOUNTING_SETTINGS_NAME],
            identifier: int,
            event_ids: list[int] | None = None,
            cursor: DBCursor | None = None,
    ) -> None:
        """
        Edit accounting rule properties (type, subtype, counterparty) for the rule with the
        provided identifier
        May raise:
        - InputError: if no event gets updated
        """
        cursor_ctx = (
            contextlib.nullcontext(cursor) if cursor is not None else self.db.conn.write_ctx()
        )
        key = (
            event_type.serialize(),
            event_subtype.serialize(),
            counterparty if counterparty is not None else NO_ACCOUNTING_COUNTERPARTY,
        )
        with cursor_ctx as write_cursor:
            if (previous := write_cursor.execute(
                'SELECT type, subtype, counterparty, is_event_specific FROM accounting_rules '
                'WHERE identifier=?',
                (identifier,),
            ).fetchone()) is not None and not previous[3]:
                self.mark_cost_basis_stale(write_cursor=write_cursor, event_keys=[
                    (HistoryEventType.deserialize(previous[0]), HistoryEventSubType.deserialize(previous[1])),  # noqa: E501
                    (event_type, event_subtype),
                ])
                if previous[:3] != key:  # The old remote choice no longer applies to this rule.
                    write_cursor.execute(
                        'DELETE FROM unresolved_remote_conflicts WHERE type=? AND local_id=?',
                        (ConflictType.ACCOUNTING_RULE.serialize_for_db(), identifier),
                    )
            try:
                write_cursor.execute(
                    'UPDATE accounting_rules SET type=?, subtype=?, counterparty=?, taxable=?, '
                    'count_entire_amount_spend=?, count_cost_basis_pnl=?, '
                    'accounting_treatment=? WHERE identifier=?',
                    (*key, *rule.serialize_for_db(), identifier),
                )
            except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
                raise InputError(
                    f'Accounting rule for {self._rule_for_string(event_type=event_type, event_subtype=event_subtype, counterparty=counterparty, event_ids=event_ids)}'  # noqa: E501
                    ' already exists in the database',
                ) from e

            if write_cursor.rowcount != 1:
                raise InputError(
                    f'Tried to update accounting {self._rule_for_string(event_type=event_type, event_subtype=event_subtype, counterparty=counterparty, event_ids=event_ids)}'  # noqa: E501
                    ' but it was not found',
                )

            if event_ids is not None:
                write_cursor.executemany(
                    'INSERT OR REPLACE INTO accounting_rule_events(rule_id, event_id) VALUES (?, ?)',  # noqa: E501
                    ((identifier, event_id) for event_id in event_ids),
                )
            if previous is not None and previous[3]:
                self.mark_cost_basis_stale(write_cursor=write_cursor, event_ids=[
                    row[0] for row in write_cursor.execute(
                        'SELECT event_id FROM accounting_rule_events WHERE rule_id=?',
                        (identifier,),
                    )
                ])

            # update links. First delete them for this rule and re-add them
            write_cursor.execute(
                'DELETE FROM linked_rules_properties WHERE accounting_rule=?',
                (identifier,),
            )
            for rule_property, setting_name in links.items():
                self.add_linked_setting(
                    write_cursor=write_cursor,
                    rule_identifier=identifier,
                    rule_property=rule_property,
                    setting_name=setting_name,
                )

    def add_linked_setting(
            self,
            write_cursor: DBCursor,
            rule_identifier: int,
            rule_property: LINKABLE_ACCOUNTING_PROPERTIES,
            setting_name: LINKABLE_ACCOUNTING_SETTINGS_NAME,
    ) -> None:
        """
        Store in the database a rule linked property that links it to a setting in the
        settings table.
        May raise: InputError
        """
        try:
            # when a setting has not been modified by the user it takes a default value that is
            # not persisted in the settings table. To avoid issues in the foreign key relations
            # we do a insert or ignore of the default value. Another option that might be reviewed
            # in the future would be to create a db upgrade inserting the missing settings and
            # add the settings related to accounting for new users in the database.
            if setting_name == 'include_crypto2crypto':
                default_value = DEFAULT_INCLUDE_CRYPTO2CRYPTO
            else:
                default_value = DEFAULT_INCLUDE_GAS_COSTS
            write_cursor.execute(
                'INSERT OR IGNORE INTO settings(name, value) VALUES (?, ?)',
                (setting_name, str(default_value)),
            )

            write_cursor.execute(
                'INSERT INTO linked_rules_properties(accounting_rule, property_name, '
                'setting_name) VALUES (?, ?, ?)',
                (rule_identifier, rule_property, setting_name),
            )
        except sqlcipher.IntegrityError as e:  # pylint: disable=no-member
            raise InputError(
                f'Link of rule for {rule_property} to setting {setting_name} already exists',
            ) from e

    def fetch_accounting_rules_from_db(
            self,
            filter_query_str: str,
            bindings: Sequence[Any],
            cursor: DBCursor | None = None,
    ) -> dict[int, RuleInformation]:
        """Query the accounting rules from the database using the provided filter.
        Returns a dict of identifier -> accounting rules."""
        query = (
            'SELECT accounting_rules.identifier, type, subtype, counterparty, taxable, '
            'count_entire_amount_spend, count_cost_basis_pnl, accounting_treatment, '
            'is_event_specific '
            'FROM accounting_rules '
        )
        rules: dict[int, RuleInformation] = {}
        cursor_ctx = (
            contextlib.nullcontext(cursor) if cursor is not None else self.db.conn.read_ctx()
        )
        with cursor_ctx as read_cursor:
            read_cursor.execute(query + filter_query_str, bindings)
            for entry in read_cursor:
                rule_id = entry[0]
                rules[rule_id] = RuleInformation(
                    identifier=rule_id,
                    is_event_specific=bool(entry[8]),
                    event_ids=None,  # populated later
                    event_key=(
                        HistoryEventType.deserialize(entry[1]),
                        HistoryEventSubType.deserialize(entry[2]),
                        None if entry[3] == NO_ACCOUNTING_COUNTERPARTY else entry[3],
                    ),
                    rule=BaseEventSettings.deserialize_from_db(entry[4:8]),
                    links={},
                )

            if len(rules) == 0:
                return rules

            for chunk, placeholders in get_query_chunks(list(rules)):
                read_cursor.execute(
                    f'SELECT rule_id, event_id FROM accounting_rule_events '
                    f'WHERE rule_id IN ({placeholders})',
                    chunk,
                )
                for rule_id, event_id in read_cursor:
                    if rules[rule_id].event_ids is None:
                        rules[rule_id].event_ids = [event_id]
                    else:
                        rules[rule_id].event_ids.append(event_id)  # type: ignore[union-attr]  # cannot be None due to check above.

        return rules

    def query_rules(
            self,
            filter_query: AccountingRulesFilterQuery,
            cursor: DBCursor | None = None,
    ) -> tuple[list[RuleInformation], int]:
        """
        Query rules in the database using the provided filter along with their property settings.
        It returns the list of rules and the total amount of rules matching the filter
        without pagination."""
        filter_query_str, bindings = filter_query.prepare()
        rules = self.fetch_accounting_rules_from_db(filter_query_str, bindings, cursor=cursor)

        cursor_ctx = (
            contextlib.nullcontext(cursor) if cursor is not None else self.db.conn.read_ctx()
        )
        with cursor_ctx as read_cursor:
            query, bindings = filter_query.prepare(with_pagination=False)
            query = 'SELECT COUNT(*) from accounting_rules ' + query
            total_found_result = read_cursor.execute(query, bindings).fetchone()[0]

            # check the settings linked to the rule using the defined filter
            settings = self.db.get_settings(read_cursor).for_cost_basis()
            read_cursor.execute(
                'SELECT accounting_rule, property_name, setting_name FROM '
                'linked_rules_properties WHERE accounting_rule IN (SELECT accounting_rules.identifier FROM '  # noqa: E501
                f'accounting_rules {filter_query_str})',
                bindings,
            )
            for (accounting_rule_id, property_name, setting_name) in read_cursor:
                setting_value = getattr(settings, setting_name, None)
                if setting_value is None:
                    log.error(
                        f'Failed to read setting value for {setting_name} in '
                        'links for accounting rules',
                    )
                    continue

                if property_name == 'count_entire_amount_spend':
                    rules[accounting_rule_id].rule.count_entire_amount_spend = setting_value
                elif property_name == 'count_cost_basis_pnl':
                    rules[accounting_rule_id].rule.count_cost_basis_pnl = setting_value
                elif property_name == 'taxable':
                    rules[accounting_rule_id].rule.taxable = setting_value
                else:
                    log.error(f'Unknown accounting rule property {property_name}')
                    continue

                rules[accounting_rule_id].links[property_name] = setting_name

        return list(rules.values()), total_found_result

    def query_rules_and_serialize(
            self,
            filter_query: AccountingRulesFilterQuery,
    ) -> tuple[list[dict[str, Any]], int]:
        """Query rules in the database using the provided filter. It returns the list of rules
        serialized and the total amount of rules matching the filter without pagination.
        """
        rules_raw, total_found_result = self.query_rules(filter_query=filter_query)
        entries = []
        for entry in rules_raw:
            # serialize the rule and add information about the key to what it applies
            data = entry.rule.serialize()
            data['identifier'] = entry.identifier
            data['event_ids'] = entry.event_ids
            data['event_type'] = entry.event_key[0].serialize()
            data['event_subtype'] = entry.event_key[1].serialize()
            data['counterparty'] = entry.event_key[2] if entry.event_key[2] != NO_ACCOUNTING_COUNTERPARTY else None  # noqa: E501
            for linked_property, setting_name in entry.links.items():
                data[linked_property]['linked_setting'] = setting_name
            entries.append(data)
        return entries, total_found_result

    def get_accounting_rules_and_properties(self) -> dict[str, dict]:
        """Returns all the accounting rules and linked properties from the database."""
        accounting_rules = {
            identifier: {
                'event_ids': rule_info.event_ids,
                'event_type': rule_info.event_key[0].serialize(),
                'event_subtype': rule_info.event_key[1].serialize(),
                'counterparty': rule_info.event_key[2] if rule_info.event_key[2] != NO_ACCOUNTING_COUNTERPARTY else None,  # noqa: E501
                'rule': rule_info.rule.serialize(),
            }
            for identifier, rule_info in self.fetch_accounting_rules_from_db('', []).items()
        }

        with self.db.conn.read_ctx() as cursor:
            linked_properties = {
                entry[0]: {
                    'accounting_rule': entry[1],
                    'property_name': entry[2],
                    'setting_name': entry[3],
                }
                for entry in cursor.execute(
                    'SELECT identifier, accounting_rule, property_name, setting_name FROM '
                    'linked_rules_properties;',
                )
            }

        return {
            'accounting_rules': accounting_rules,
            'linked_properties': linked_properties,
        }

    def import_accounting_rules(
            self,
            accounting_rules: dict,
            linked_properties: dict,
    ) -> tuple[bool, str]:
        """Import the given accounting rules and linked properties into the database. It overwrites
        the existing rules if the same rule already exists. Returns a tuple with a boolean
        indicating success or failure and an error message."""
        import_section = 'accounting rules'
        try:
            with self.db.conn.write_ctx() as write_cursor:
                self.mark_cost_basis_stale(write_cursor)
                # Imports can reuse identifiers or renumber a rule via the unique type-level key.
                pending = list(write_cursor.execute(
                    'SELECT c.identifier, a.type, a.subtype, a.counterparty '
                    'FROM unresolved_remote_conflicts c LEFT JOIN accounting_rules a '
                    'ON a.identifier=c.local_id AND a.is_event_specific=0 WHERE c.type=?',
                    (ConflictType.ACCOUNTING_RULE.serialize_for_db(),),
                ))
                write_cursor.executemany(
                    'INSERT OR REPLACE INTO accounting_rules(identifier, type, subtype, '
                    'counterparty, taxable, count_entire_amount_spend, count_cost_basis_pnl, '
                    'accounting_treatment, is_event_specific) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);',
                    [
                        (
                            identifier,
                            rule_info['event_type'],
                            rule_info['event_subtype'],
                            rule_info['counterparty'] if rule_info['counterparty'] is not None else NO_ACCOUNTING_COUNTERPARTY,  # noqa: E501
                            *BaseEventSettings.deserialize(rule_info['rule']).serialize_for_db(),
                            rule_info['event_ids'] is not None and len(rule_info['event_ids']) > 0,
                        )
                        for identifier, rule_info in accounting_rules.items()
                    ],
                )

                for conflict_id, *key in pending:
                    if (row := write_cursor.execute(
                        'SELECT identifier FROM accounting_rules WHERE type=? AND subtype=? '
                        'AND counterparty=? AND is_event_specific=0', key,
                    ).fetchone()) is None:
                        write_cursor.execute(
                            'DELETE FROM unresolved_remote_conflicts WHERE identifier=?',
                            (conflict_id,),
                        )
                    else:
                        write_cursor.execute(
                            'UPDATE unresolved_remote_conflicts SET local_id=? WHERE identifier=?',
                            (row[0], conflict_id),
                        )

                event_entries: list[tuple[int, int]] = []
                for identifier, rule_info in accounting_rules.items():
                    if rule_info['event_ids'] is not None:
                        event_entries.extend((identifier, event_id) for event_id in rule_info['event_ids'])  # noqa: E501

                if len(event_entries) > 0:
                    write_cursor.executemany(
                        'INSERT OR REPLACE INTO accounting_rule_events(rule_id, event_id) VALUES (?, ?)',  # noqa: E501
                        event_entries,
                    )

                import_section = 'linked properties'
                write_cursor.executemany(
                    'INSERT OR REPLACE INTO linked_rules_properties(identifier, accounting_rule, '
                    'property_name, setting_name) VALUES (?, ?, ?, ?)',
                    [
                        (
                            identifier,
                            linked_property['accounting_rule'],
                            linked_property['property_name'],
                            linked_property['setting_name'],
                        )
                        for identifier, linked_property in linked_properties.items()
                    ],
                )
        except (sqlcipher.IntegrityError, DeserializationError) as e:  # pylint: disable=no-member
            return False, f'Failed to import {import_section} due to: {e!s}'

        return True, ''


def _status_without_stored_rule(event: HistoryBaseEntry) -> EventAccountingRuleStatus:
    if margin_position_rule(
        event.event_type, event.event_subtype, event.group_identifier,
    ) is not None:
        return EventAccountingRuleStatus.PROCESSED
    return EventAccountingRuleStatus.NOT_PROCESSED


def _resolve_accounting_treatment(
        event: HistoryBaseEntry,
        event_specific_treatments: dict[int, str | None],
        generic_treatments: dict[tuple[str, str, str], str | None],
) -> tuple[EventAccountingRuleStatus, TxAccountingTreatment | None]:
    """Prefer event-specific rules, then the exact counterparty, then the default rule.

    A rule with a null treatment still takes precedence over less specific rules.
    """
    if event.identifier is not None and event.identifier in event_specific_treatments:
        treatment = event_specific_treatments[event.identifier]
    else:
        event_type = event.event_type.serialize()
        event_subtype = event.event_subtype.serialize()
        counterparty = getattr(event, 'counterparty', None)
        key = (event_type, event_subtype, counterparty)
        if counterparty is None or key not in generic_treatments:
            key = (event_type, event_subtype, NO_ACCOUNTING_COUNTERPARTY)
            if key not in generic_treatments:
                return _status_without_stored_rule(event), None

        treatment = generic_treatments[key]

    return (
        EventAccountingRuleStatus.HAS_RULE,
        TxAccountingTreatment.deserialize_from_db(treatment) if treatment is not None else None,
    )


def compound_liquidation_payments(
        cursor: DBCursor,
        overrides: Collection[int],
        repayment: RuleInformation | None,
        receipt_ids: Sequence[int] | None = None,
) -> Iterator[int]:
    """Apply the collateral swap rule only to its adjacent tagged payment by the same owner.

    History limits the lookup to the groups on its page. Reports need all matching payments.
    """
    if repayment is not None and (
        repayment.rule.taxable or repayment.rule.accounting_treatment is not None
    ):
        return

    chunks = get_query_chunks(receipt_ids) if receipt_ids is not None else [((), '')]
    for chunk, placeholders in chunks:
        scope = f' AND r.identifier IN ({placeholders})' if placeholders else ''
        for payment, receipt in cursor.execute(
            'SELECT p.identifier, r.identifier FROM history_events r '
            'JOIN chain_events_info rc ON rc.identifier=r.identifier '
            'JOIN history_events p ON p.group_identifier=r.group_identifier '
            'AND p.sequence_index=(SELECT MAX(sequence_index) FROM history_events '
            'WHERE group_identifier=r.group_identifier AND sequence_index<r.sequence_index) '
            'JOIN chain_events_info pc ON pc.identifier=p.identifier '
            'WHERE r.type=? AND r.subtype=? AND rc.counterparty=? '
            'AND p.type=? AND p.subtype=? AND pc.counterparty=? '
            'AND p.location_label=r.location_label AND p.timestamp=r.timestamp '
            'AND p.ignored=0 AND r.ignored=0 AND json_valid(p.extra_data) '
            "AND json_extract(p.extra_data, '$.in_liquidation')=1" + scope,
            (
                HistoryEventType.RECEIVE.serialize(), HistoryEventSubType.LIQUIDATE.serialize(),
                CPT_COMPOUND, HistoryEventType.SPEND.serialize(),
                HistoryEventSubType.PAYBACK_DEBT.serialize(), CPT_COMPOUND, *chunk,
            ),
        ):
            if payment not in overrides and receipt not in overrides:
                yield payment


def _prefetch_accounting_treatments(
        cursor: DBCursor,
        related_events: Sequence[HistoryBaseEntry],
) -> tuple[dict[int, str | None], dict[tuple[str, str, str], str | None]]:
    """Prefetch event-specific and generic accounting treatments for rule resolution."""
    event_specific_treatments: dict[int, str | None] = {}
    generic_treatments: dict[tuple[str, str, str], str | None] = {}
    event_ids = [event.identifier for event in related_events if event.identifier is not None]
    for chunk, placeholders in get_query_chunks(event_ids):
        event_specific_treatments.update(dict(cursor.execute(
            'SELECT event_id, accounting_treatment FROM accounting_rule_events '
            'JOIN accounting_rules ON accounting_rules.identifier = rule_id '
            f'WHERE event_id IN ({placeholders})',
            chunk,
        )))

    event_type_subtype_pairs = {
        (event.event_type.serialize(), event.event_subtype.serialize()) for event in related_events
    }
    for pair_chunk in get_chunks(list(event_type_subtype_pairs), n=200):
        placeholders = ', '.join(['(?, ?)'] * len(pair_chunk))
        bindings = [item for pair in pair_chunk for item in pair]
        for event_type, event_subtype, counterparty, accounting_treatment in cursor.execute(
            'SELECT type, subtype, counterparty, accounting_treatment FROM accounting_rules '
            f'WHERE is_event_specific=0 AND (type, subtype) IN ({placeholders})',
            bindings,
        ):
            generic_treatments[event_type, event_subtype, counterparty] = accounting_treatment

    return event_specific_treatments, generic_treatments


def _is_always_processed_event(event: HistoryBaseEntry) -> bool:
    """Events that are unconditionally marked PROCESSED regardless of group siblings."""
    return (
        event.event_type == HistoryEventType.INFORMATIONAL or
        isinstance(event, EthStakingEvent) or
        (isinstance(event, EvmEvent) and event.group_identifier.startswith('BP1_'))
    )


def query_missing_accounting_rules(
        db: DBHandler,
        events: Sequence[HistoryBaseEntry],
        revision: tuple[int | None, str | None] | None = None,
) -> list[EventAccountingRuleStatus]:
    """Return the accounting rule status of each event in page order."""
    # A sibling edit can change the pairing of an otherwise unchanged receive or fee.
    # Readers inside a write may see data that will be rolled back.
    if revision is None:
        with db.conn.read_ctx() as cursor:
            revision = DBHistoryEvents.rule_status_revision(cursor)
    cache = db.processable_events_cache
    cacheable = db.conn.write_task_ident is None and db.conn.savepoint_task_ident is None
    cached_statuses = [
        cache.get((revision, event.identifier))
        if cacheable and event.identifier is not None else None
        for event in events
    ]
    if all(status is not None for status in cached_statuses):
        return cached_statuses  # type: ignore  # all entries are non-None here

    # Keep all statuses needed for this response in request-local state so resolving a large
    # group (> processable_events_cache maxsize) cannot evict an earlier cache hit or
    # always-processed page event before we build the return list.
    page_event_ids: set[int] = set()
    resolved_statuses: dict[int, EventAccountingRuleStatus] = {}
    uncached_by_group: defaultdict[str, list[HistoryBaseEntry]] = defaultdict(list)
    for event, status in zip(events, cached_statuses, strict=True):
        if event.identifier is not None:
            page_event_ids.add(event.identifier)
            if status is not None:
                resolved_statuses[event.identifier] = status
                continue
        if status is None:
            uncached_by_group[event.group_identifier].append(event)

    def _record_status(event_id: int | None, status: EventAccountingRuleStatus) -> None:
        if event_id is None:
            return
        if cacheable:
            cache.add((revision, event_id), status)
        if event_id in page_event_ids:
            resolved_statuses[event_id] = status

    uncached_group_ids: set[str] = set()
    for group_id, group_uncached in uncached_by_group.items():
        if all(_is_always_processed_event(event) for event in group_uncached):
            for event in group_uncached:
                _record_status(event.identifier, EventAccountingRuleStatus.PROCESSED)
        else:
            uncached_group_ids.add(group_id)

    if len(uncached_group_ids) == 0:
        return [
            resolved_statuses.get(event.identifier, EventAccountingRuleStatus.NOT_PROCESSED)  # type: ignore
            for event in events
        ]

    history_db = DBHistoryEvents(db)
    page_events_by_group: dict[str, dict[int, HistoryBaseEntry]] = {}
    for event in events:
        if event.group_identifier in uncached_group_ids and event.identifier is not None:
            page_events_by_group.setdefault(event.group_identifier, {})[event.identifier] = event

    with db.conn.read_ctx() as cursor:
        # Check exact DB group sizes via sqlite_autoindex_history_events_1 so single-event
        # groups and multi-event groups already fully loaded on the page are reused directly
        # instead of being re-queried and re-deserialized.
        db_group_counts: dict[str, int] = {}
        for chunk, placeholders in get_query_chunks(list(uncached_group_ids)):
            db_group_counts.update(cursor.execute(
                f'SELECT group_identifier, COUNT(*) FROM history_events '
                f'WHERE group_identifier IN ({placeholders}) GROUP BY group_identifier',
                tuple(chunk),
            ))

        related_events: list[HistoryBaseEntry] = []
        incomplete_group_ids: list[str] = []
        for group_id in uncached_group_ids:
            loaded_group_events = page_events_by_group.get(group_id)
            if (
                loaded_group_events is not None and
                len(loaded_group_events) == db_group_counts.get(group_id, -1)
            ):
                related_events.extend(loaded_group_events.values())
            else:
                incomplete_group_ids.append(group_id)

        if len(incomplete_group_ids) != 0:
            # to know if an event will be processed or not in accounting we also need the related
            # events since they might use special treatments
            for group_chunk in get_chunks(incomplete_group_ids, n=500):
                related_events.extend(history_db.get_history_events_internal(
                    cursor=cursor,
                    filter_query=HistoryEventFilterQuery.make(
                        group_identifiers=group_chunk,
                        order_by_rules=[('group_identifier', True), ('sequence_index', True)],
                    ),
                ))

        related_events.sort(key=lambda event: (event.group_identifier, event.sequence_index))
        event_specific_treatments, generic_treatments = _prefetch_accounting_treatments(
            cursor=cursor,
            related_events=related_events,
        )
        collateral = (
            HistoryEventType.RECEIVE.serialize(), HistoryEventSubType.LIQUIDATE.serialize(),
            CPT_COMPOUND,
        )
        swap = TxAccountingTreatment.SWAP.serialize_for_db()
        if generic_treatments.get(collateral) == swap:
            del generic_treatments[collateral]
            receipt_ids = [
                event.identifier for event in related_events
                if event.event_subtype == HistoryEventSubType.LIQUIDATE and
                isinstance(event, EvmEvent) and event.counterparty == CPT_COMPOUND and
                event.identifier is not None
            ]
            if receipt_ids:
                repayments = DBAccountingRules(db).query_rules(
                    filter_query=AccountingRulesFilterQuery.make(
                        event_types=[HistoryEventType.SPEND],
                        event_subtypes=[HistoryEventSubType.PAYBACK_DEBT],
                        counterparties=[CPT_COMPOUND], custom_rule_handling='exclude',
                    ),
                    cursor=cursor,
                )[0]
                event_specific_treatments.update(dict.fromkeys(compound_liquidation_payments(
                    cursor=cursor, overrides=event_specific_treatments,
                    repayment=next(iter(repayments), None), receipt_ids=receipt_ids,
                ), swap))

        lookup = None
        ignored_asset_ids: set[str] = set()
        if any(event_specific_treatments.values()) or any(generic_treatments.values()):
            ignored_asset_ids = db.get_ignored_asset_ids(cursor)
            lookup = IgnoredAwarePairLookup(
                events=related_events,
                ignored_asset_ids=ignored_asset_ids,
                treat_eth2_as_eth=db.get_setting(cursor, 'treat_eth2_as_eth'),
            )

    # Re-evaluate the whole group on a partial cache miss. An outgoing leg may still be
    # cached after its receive leg or fees have been evicted.
    paired_ids: set[int] = set()
    reserved_ids: set[int] = set()
    if lookup is not None:
        def resolve_multi_rule(
                event: HistoryBaseEntry,
        ) -> tuple[bool, TxAccountingTreatment | None]:
            status, treatment = _resolve_accounting_treatment(
                event, event_specific_treatments, generic_treatments,
            )
            return status == EventAccountingRuleStatus.HAS_RULE, treatment

        for trade in multi_trades(related_events, resolve_multi_rule):
            reserved_ids.update(leg.identifier for leg in trade.legs if leg.identifier is not None)
            if not trade.has_conflicting_spends and all(
                leg.asset.identifier not in ignored_asset_ids for leg in trade.legs
            ):
                paired_ids.update(
                    leg.identifier for leg in trade.paired_receipts + trade.paired_fees
                    if leg.identifier is not None
                )

    for idx, event in enumerate(related_events):
        if event.identifier in paired_ids or _is_always_processed_event(event):
            _record_status(event.identifier, EventAccountingRuleStatus.PROCESSED)
            continue
        status, treatment = _resolve_accounting_treatment(
            event=event,
            event_specific_treatments=event_specific_treatments,
            generic_treatments=generic_treatments,
        )
        _record_status(event.identifier, status)
        if lookup is None or event.identifier in reserved_ids or treatment not in (
            TxAccountingTreatment.SWAP, TxAccountingTreatment.BASIS_TRANSFER,
        ):
            continue

        for paired_event in lookup.paired_events(idx, treatment):
            if is_digixdao_refund(paired_event) and (
                paired_event.identifier in event_specific_treatments or (
                    paired_event.event_type.serialize(), paired_event.event_subtype.serialize(),
                    getattr(paired_event, 'counterparty', None),
                ) in generic_treatments
            ):
                break
            if paired_event.identifier is not None:
                paired_ids.add(paired_event.identifier)

    return [
        resolved_statuses.get(event.identifier, EventAccountingRuleStatus.NOT_PROCESSED)  # type: ignore
        for event in events
    ]
