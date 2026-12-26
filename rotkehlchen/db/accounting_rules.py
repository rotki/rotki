import contextlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from more_itertools import peekable
from sqlcipher3 import dbapi2 as sqlcipher

from rotkehlchen.accounting.types import EventAccountingRuleStatus
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.accounting.structures import (
    BaseEventSettings,
    EventsAccountantCallback,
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
from rotkehlchen.feature_flags import is_accounting_update_enabled
from rotkehlchen.history.events.structures.eth2 import EthStakingEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.logging import RotkehlchenLogsAdapter
from rotkehlchen.utils.misc import get_chunks

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from rotkehlchen.accounting.accountant import Accountant
    from rotkehlchen.accounting.pot import AccountingPot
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
        and subtype, whatever their counterparty. The rule of an event also decides whether it
        pairs with the event after it, which is never earlier. Without either argument, as
        for an import or reset, everything is stale. The balances are not affected by the rules.
        """
        if is_accounting_update_enabled() is False:
            return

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
                # A delegation withdrawal or migration uses the reward rule without a reward event.
                timestamps.append(write_cursor.execute(
                    'SELECT MIN(H.timestamp) FROM chain_events_info C '
                    'JOIN history_events H ON H.identifier=C.identifier '
                    'WHERE C.counterparty=? AND ((H.type=? AND H.subtype=?) OR '
                    '(H.type=? AND H.subtype=?))',
                    (
                        CPT_THEGRAPH, HistoryEventType.STAKING.serialize(),
                        HistoryEventSubType.REMOVE_ASSET.serialize(),
                        HistoryEventType.INFORMATIONAL.serialize(), HistoryEventSubType.NONE.serialize(),  # noqa: E501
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
            settings = self.db.get_settings(read_cursor)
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


def _events_to_consume(
        cursor: DBCursor,
        callbacks: dict[int, tuple[int, EventsAccountantCallback]],
        events_iterator: peekable[tuple[tuple[Any, ...], HistoryBaseEntry]],
        related_events: Sequence[HistoryBaseEntry],
        next_event_index: int,
        event: HistoryBaseEntry,
        pot: AccountingPot,
        event_specific_treatments: dict[int, str | None] | None = None,
        generic_treatments: dict[tuple[str, str, str], str | None] | None = None,
) -> list[tuple[int, int]]:
    """
    Returns a list of event identifiers processed after checking possible accounting
    treatments and callbacks.
    """
    ids_processed: list[tuple[int, int]] = []
    counterparty = getattr(event, 'counterparty', None)
    if counterparty == CPT_GAS:  # avoid checking the case of gas in evm events
        return ids_processed

    cache_identifier, _, accounting_treatment = _resolve_accounting_treatment(
        cursor=cursor,
        event=event,
        event_specific_treatments=event_specific_treatments,
        generic_treatments=generic_treatments,
    )
    if accounting_treatment is not None:
        if accounting_treatment == TxAccountingTreatment.LIQUIDITY_POOL:
            # LP legs are processed independently and have no fixed number of paired events.
            return ids_processed

        if accounting_treatment == TxAccountingTreatment.SWAP:
            _, peeked_event = events_iterator.peek((None, None))
            if peeked_event is None or peeked_event.group_identifier != event.group_identifier:
                log.error(f'Event with {event.group_identifier=} should have a SWAP IN event')
                return ids_processed
            _, next_event = next(events_iterator)
            ids_processed.append((next_event.identifier, cache_identifier))  # type: ignore[arg-type]

            while True:  # consume all related fee events
                _, peeked_event = events_iterator.peek((None, None))
                if peeked_event and peeked_event.group_identifier == event.group_identifier and peeked_event.event_subtype == HistoryEventSubType.FEE:  # noqa: E501
                    _, next_event = next(events_iterator)
                    ids_processed.append((next_event.identifier, cache_identifier))  # type: ignore[arg-type]
                    continue

                break

        elif accounting_treatment == TxAccountingTreatment.BASIS_TRANSFER:
            _, peeked_event = events_iterator.peek((None, None))
            if peeked_event is None or peeked_event.group_identifier != event.group_identifier:
                log.error(f'Event with {event.group_identifier=} should have a BASIS_TRANSFER paired event')  # noqa: E501
                return ids_processed
            _, next_event = next(events_iterator)
            ids_processed.append((next_event.identifier, cache_identifier))  # type: ignore[arg-type]

        return ids_processed

    if isinstance(event, EvmEvent) is False:
        return ids_processed  # only evm events have callbacks

    # if there is no accounting treatment check for callbacks
    if (callback_data := callbacks.get(cache_identifier)) is None:
        return ids_processed

    processed_events_num, callback = callback_data
    if processed_events_num == 1:  # we know that this callback only processes the current event
        return ids_processed

    # count the number of events that will be processed if accounting ran
    processed_events_num = callback(
        pot=pot,
        event=event,  # type: ignore[arg-type] # mypy doesn't recognize that this is an evm event
        other_events=peekable(related_events[next_event_index:]),  # type: ignore[arg-type]  # mypy doesn't recognize that this is an evm event
    )

    for _ in range(processed_events_num - 1):  # -1 because we exclude the current event here
        try:
            _, next_event = next(events_iterator)
        except StopIteration:
            log.error('Failed to get an expected event from iterator during missing accounting rules check')  # noqa: E501
            return ids_processed

        ids_processed.append((next_event.identifier, cache_identifier))  # type: ignore

    return ids_processed


def _status_without_stored_rule(event: HistoryBaseEntry) -> EventAccountingRuleStatus:
    if margin_position_rule(
        event.event_type, event.event_subtype, event.group_identifier,
    ) is not None:
        return EventAccountingRuleStatus.PROCESSED
    return EventAccountingRuleStatus.NOT_PROCESSED


def _resolve_accounting_treatment(
        cursor: DBCursor,
        event: HistoryBaseEntry,
        event_specific_treatments: dict[int, str | None] | None = None,
        generic_treatments: dict[tuple[str, str, str], str | None] | None = None,
) -> tuple[int, EventAccountingRuleStatus, TxAccountingTreatment | None]:
    """Resolve accounting treatment for an event and return its cache identifier.

    Rule precedence is:
    1. Event-specific rule
    2. Type/subtype with exact counterparty
    3. Type/subtype with no counterparty
    """
    counterparty = getattr(event, 'counterparty', None)
    event_type = event.event_type.serialize()
    event_subtype = event.event_subtype.serialize()
    cache_identifier = event.get_type_identifier()
    accounting_outcome = EventAccountingRuleStatus.NOT_PROCESSED
    missing = object()  # Differentiate between key exists but value is None and missing

    if event_specific_treatments is not None and generic_treatments is not None:
        prefetched_treatment: object | str | None = missing
        if event.identifier is not None and (
                prefetched_treatment := event_specific_treatments.get(event.identifier, missing)
        ) is not missing:
            cache_identifier = event.get_accounting_rule_key()
            accounting_outcome = EventAccountingRuleStatus.HAS_RULE
        else:
            if counterparty is not None:
                counterparty_key = (event_type, event_subtype, counterparty)
                prefetched_treatment = generic_treatments.get(counterparty_key, missing)
                if prefetched_treatment is not missing:
                    accounting_outcome = EventAccountingRuleStatus.HAS_RULE
            if accounting_outcome is EventAccountingRuleStatus.NOT_PROCESSED:
                no_counterparty_key = (
                    event_type,
                    event_subtype,
                    NO_ACCOUNTING_COUNTERPARTY,
                )
                prefetched_treatment = generic_treatments.get(no_counterparty_key, missing)
                if prefetched_treatment is not missing:
                    accounting_outcome = EventAccountingRuleStatus.HAS_RULE

        if prefetched_treatment is missing:
            return cache_identifier, _status_without_stored_rule(event), None
        if prefetched_treatment is None:
            return cache_identifier, accounting_outcome, None

        assert isinstance(prefetched_treatment, str)
        return (
            cache_identifier,
            accounting_outcome,
            TxAccountingTreatment.deserialize_from_db(prefetched_treatment),
        )

    # 1. Event-specific rule
    if (raw_treatment_row := cursor.execute(
        'SELECT accounting_treatment FROM accounting_rules '
        'JOIN accounting_rule_events ON accounting_rules.identifier = rule_id '
        'WHERE event_id=?',
        (event.identifier,),
    ).fetchone()) is not None:
        cache_identifier = event.get_accounting_rule_key()
        accounting_outcome = EventAccountingRuleStatus.HAS_RULE
    else:
        # 2. Type-based rule with counterparty
        query_params: list[tuple[str, str, Any]] = []
        if counterparty is None:
            query_params.append((event_type, event_subtype, NO_ACCOUNTING_COUNTERPARTY))
        else:
            query_params.extend([
                (event_type, event_subtype, counterparty),
                # 3. Type-based rule without counterparty
                (event_type, event_subtype, NO_ACCOUNTING_COUNTERPARTY),
            ])

        for params in query_params:
            if (raw_treatment_row := cursor.execute(
                'SELECT accounting_treatment FROM accounting_rules '
                'WHERE type=? AND subtype=? AND counterparty=? AND is_event_specific=0',
                params,
            ).fetchone()) is not None:
                accounting_outcome = EventAccountingRuleStatus.HAS_RULE
                break

    if raw_treatment_row is None:
        return cache_identifier, _status_without_stored_rule(event), None
    if raw_treatment_row[0] is None:
        return cache_identifier, accounting_outcome, None

    return (
        cache_identifier,
        accounting_outcome,
        TxAccountingTreatment.deserialize_from_db(raw_treatment_row[0]),
    )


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
        accountant: Accountant,
        pot_factory: Callable[[], AccountingPot],
        events: Sequence[HistoryBaseEntry],
) -> list[EventAccountingRuleStatus]:
    """
    For a list of events returns a list of the same length with boolean values where True
    means that the event won't be affected by any accounting rule or processed in accounting

    pot_factory builds the (dummy) AccountingPot lazily so it is only constructed when the cache
    fast path below misses. Building the pot is not free (it reads settings and instantiates the
    accounting machinery) and is wasted work on the common repeat/poll/back-pagination loads.
    """
    # Fast path: if every event on the page is already resolved in the cache (repeat/poll/
    # back-pagination loads), return the cached statuses directly and skip re-querying and
    # re-deserializing all related events. Every change of the rules clears the cache, see
    # Accountant.clear_processable_events_cache.
    cached_statuses = [accountant.processable_events_cache.get(event.identifier) for event in events]  # type: ignore  # identifier is set for events loaded from the DB  # noqa: E501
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
        accountant.processable_events_cache.add(event_id, status)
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

    accounting_pot = pot_factory()
    evm_accounting_aggregator = accounting_pot.events_accountant.evm_accounting_aggregators
    history_db = DBHistoryEvents(db)
    callbacks = evm_accounting_aggregator.get_accounting_callbacks()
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
            # events since they might use callbacks or special treatments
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
        bindings_and_events_iterator = peekable(
            zip([()] * len(related_events), related_events, strict=True),
        )
        # index to keep the current event in the list of related events. It is used in the
        # callbacks since we need to process events but we don't want to consume the current
        # iterator
        current_event_index = 0
        for _, event in bindings_and_events_iterator:
            if (cached_status := accountant.processable_events_cache.get(event.identifier)) is not None:  # type: ignore  # noqa: E501
                if event.identifier in page_event_ids:
                    resolved_statuses[event.identifier] = cached_status
                current_event_index += 1
                continue

            if _is_always_processed_event(event):
                _record_status(event.identifier, EventAccountingRuleStatus.PROCESSED)
                current_event_index += 1
                continue

            # check the rule in the database
            _, accounting_outcome, _ = _resolve_accounting_treatment(
                cursor=cursor,
                event=event,
                event_specific_treatments=event_specific_treatments,
                generic_treatments=generic_treatments,
            )
            _record_status(event.identifier, accounting_outcome)

            # the current event in addition to have an accounting rule could have a callback that
            # affects events that come after and is not enough to check the accounting rule
            new_missing_accounting_rule = _events_to_consume(
                cursor=cursor,
                callbacks=callbacks,
                events_iterator=bindings_and_events_iterator,
                related_events=related_events,
                next_event_index=current_event_index + 1,
                event=event,
                pot=accounting_pot,
                event_specific_treatments=event_specific_treatments,
                generic_treatments=generic_treatments,
            )
            if len(new_missing_accounting_rule) != 0:
                current_event_index += len(new_missing_accounting_rule)
                if accounting_outcome is EventAccountingRuleStatus.NOT_PROCESSED:  # we processed it in the callback so is not missing  # noqa: E501
                    _record_status(
                        event_id=event.identifier,
                        status=EventAccountingRuleStatus.PROCESSED,
                    )

                # update information about the new events
                for processed_event_id, _ in new_missing_accounting_rule:
                    _record_status(
                        event_id=processed_event_id,
                        status=EventAccountingRuleStatus.PROCESSED,
                    )

    return [
        resolved_statuses.get(event.identifier, EventAccountingRuleStatus.NOT_PROCESSED)  # type: ignore
        for event in events
    ]
