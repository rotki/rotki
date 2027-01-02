from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
import requests

from rotkehlchen.chain.ethereum.modules.eth2.structures import (
    PerformanceStatusFilter,
    ValidatorDetails,
    ValidatorType,
)
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.eth2 import DBEth2
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.remediation import plans
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_KRAKEN, LOCATION_OPTIMISM
from rotkehlchen.tasks.manager import (
    CURRENT_BALANCE_DETECTION_TASK_NAME,
    DATA_ISSUE_REMEDIATION_TASK_NAME,
    HISTORICAL_BALANCE_PROCESSING_TASK_NAME,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_proper_response_with_result,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_tx_hash
from rotkehlchen.types import Eth2PubKey, SupportedBlockchain, Timestamp, TimestampMS
from rotkehlchen.utils.misc import ts_now

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer


@pytest.mark.parametrize(('running', 'active'), [
    (HISTORICAL_BALANCE_PROCESSING_TASK_NAME, True),
    (CURRENT_BALANCE_DETECTION_TASK_NAME, False),
    (DATA_ISSUE_REMEDIATION_TASK_NAME, False),
])
def test_accounting_health_processing_task(
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
        running: str,
        active: bool,
) -> None:
    manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert manager is not None
    monkeypatch.setattr(manager.task_supervisor, 'has_task', lambda name: name == running)
    health = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'accountinghealthresource'),
    ))
    assert health['processing']['active'] is active


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('ethereum_modules', [['eth2']])
def test_withdrawal_plan(
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    database = rotki.data.db
    node = rotki.chains_aggregator.ethereum.node_inquirer
    rows = [{
        'address': TEST_ADDR1, 'validatorIndex': index, 'index': index, 'amount': 10**9,
    } for index in (1, 2)]
    monkeypatch.setattr(node, 'get_block_by_number', lambda num, full_transactions: {
        'number': num, 'hash': f'0x{num:064x}', 'timestamp': 120, 'withdrawals': rows,
    })
    plans_url = api_url_for(rotkehlchen_api_server, 'remediationplansresource')
    payload = {'kind': 'sync_missing_withdrawals', 'address': TEST_ADDR1, 'block_number': 10}
    for invalid in ({'block_number': 0}, {'address': None}, {'replace_customized': True}):
        response = requests.post(plans_url, json=payload | invalid)
        assert response.status_code == HTTPStatus.BAD_REQUEST
    assert_error_response(
        requests.post(plans_url, json=payload),
        contained_in_msg='fully owned tracked validators',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )

    with database.user_write() as cursor:
        DBEth2(database).add_or_update_validators(cursor, [ValidatorDetails(
            validator_index=index,
            public_key=Eth2PubKey('0x' + f'{index:096x}'),
            validator_type=(
                ValidatorType.ACCUMULATING if index == 1 else ValidatorType.DISTRIBUTING
            ),
            withdrawal_address=TEST_ADDR1,
            activation_timestamp=Timestamp(1),
            ownership_proportion=FVal('0.5' if index == 3 else '1'),
            withdrawable_timestamp=Timestamp(120) if index == 4 else None,
        ) for index in (1, 2, 3, 4)])

    for ineligible in (3, 4):
        rows[0]['validatorIndex'] = ineligible
        assert_error_response(
            requests.post(plans_url, json=payload),
            contained_in_msg='fully owned tracked validators',
            status_code=HTTPStatus.CONFLICT,
            result_exists=True,
        )
    rows[0]['validatorIndex'] = 1

    def preview() -> tuple[str, str]:
        result = assert_proper_sync_response_with_result(requests.post(plans_url, json=payload))
        assert result['state'] == 'pending'
        item, = result['plan']['items']
        assert len(item['withdrawals']) == 2
        effect, = item['bucket_effect_diff']
        assert effect['difference'] == '2'
        return result['plan_id'], api_url_for(
            rotkehlchen_api_server, 'remediationplanapplyresource', plan_id=result['plan_id'],
        )

    def count() -> int:
        with database.conn.read_ctx() as cursor:
            return cursor.execute('SELECT COUNT(*) FROM eth_staking_events_info').fetchone()[0]

    approval = {'approval_method': 'mcp_elicitation', 'approved_at': ts_now()}
    _, apply_url = preview()
    with database.user_write() as cursor:
        database.add_to_ignored_assets(cursor, A_ETH)
    for url, body in ((plans_url, payload), (apply_url, approval)):
        assert_error_response(
            requests.post(url, json=body),
            contained_in_msg='Ignored ETH',
            status_code=HTTPStatus.CONFLICT,
            result_exists=True,
        )
    with database.user_write() as cursor:
        database.remove_from_ignored_assets(cursor, A_ETH)
    _, apply_url = preview()
    assert requests.post(apply_url, json={}).status_code == HTTPStatus.BAD_REQUEST
    with monkeypatch.context() as patch:
        patch.setattr(node, 'get_block_by_number', lambda **_kwargs: {})
        assert_error_response(
            requests.post(apply_url, json=approval),
            contained_in_msg='Could not verify',
            status_code=HTTPStatus.CONFLICT,
            result_exists=True,
        )
    rows[0]['amount'] = 1
    assert_error_response(
        requests.post(apply_url, json=approval),
        contained_in_msg='changed',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )
    assert count() == 0
    rows[0]['amount'] = 10**9
    _, apply_url = preview()
    with monkeypatch.context() as patch:
        def slow_block(num: int, full_transactions: bool) -> dict[str, Any]:
            patch.setattr(plans, 'ts_now', lambda: ts_now() + plans.PLAN_TTL_SECONDS + 1)
            return {
                'number': num, 'hash': f'0x{num:064x}', 'timestamp': 120, 'withdrawals': rows,
            }

        patch.setattr(node, 'get_block_by_number', slow_block)
        assert_error_response(
            requests.post(apply_url, json=approval),
            contained_in_msg='expired',
            status_code=HTTPStatus.CONFLICT,
            result_exists=True,
        )
    assert count() == 0
    _, apply_url = preview()
    original = DBHistoryEvents.add_history_event

    def fail_second(self: DBHistoryEvents, cursor: Any, event: EthWithdrawalEvent) -> int | None:
        return None if event.validator_index == 2 else original(self, cursor, event)

    with monkeypatch.context() as patch:
        patch.setattr(DBHistoryEvents, 'add_history_event', fail_second)
        result = assert_proper_sync_response_with_result(requests.post(apply_url, json=approval))
        assert result['state'] == 'failed'
        assert count() == 0

    for failure in ("ABORT, 'staking write failed'", 'IGNORE'):
        _, apply_url = preview()
        with database.user_write() as cursor:
            cursor.execute(
                'CREATE TRIGGER fail_second BEFORE INSERT ON eth_staking_events_info '
                f'WHEN NEW.validator_index=2 BEGIN SELECT RAISE({failure}); END',
            )
        result = assert_proper_sync_response_with_result(requests.post(apply_url, json=approval))
        assert result['state'] == 'failed'
        assert count() == 0
        with database.user_write() as cursor:
            cursor.execute('DROP TRIGGER fail_second')
            assert cursor.execute('SELECT COUNT(*) FROM history_events').fetchone()[0] == 0

    plan_id, apply_url = preview()
    _, competing_url = preview()
    eth2 = rotki.chains_aggregator.get_module('eth2')
    assert eth2 is not None
    eth2.performance_cache.add(
        (Timestamp(0), Timestamp(700000)), ((None, None, PerformanceStatusFilter.ALL), {}),
    )
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO eth_validators_data_cache '
            '(validator_index, timestamp, balance, withdrawals_pnl, exit_pnl) '
            "VALUES (1, 604799999, '32', '0', '0')",
        )
    result = assert_proper_sync_response_with_result(requests.post(apply_url, json=approval))
    assert result['state'] == 'applied'
    assert result['verification']['withdrawals_match'] is True
    assert result['verification']['reevaluated'] is True
    assert requests.post(apply_url, json=approval).status_code == HTTPStatus.CONFLICT
    assert requests.post(competing_url, json=approval).status_code == HTTPStatus.CONFLICT
    assert requests.post(plans_url, json=payload).status_code == HTTPStatus.CONFLICT
    assert count() == 2

    assert not eth2.performance_cache.snapshot_keys()
    _, pnl, _ = DBEth2(database).process_validators_balances_and_pnl(
        from_ts=Timestamp(0), to_ts=Timestamp(700000), validator_indices={1},
    )
    assert pnl[1] == 1
    identifiers = result['result']['items'][0]['event_identifiers']
    verification_url = api_url_for(
        rotkehlchen_api_server, 'remediationplanverificationresource', plan_id=plan_id,
    )
    with database.user_write() as cursor:
        cursor.execute(
            "UPDATE history_events SET group_identifier='custom' WHERE identifier=?",
            (identifiers[0],),
        )
    verification = assert_proper_sync_response_with_result(requests.get(verification_url))
    assert verification['verification']['withdrawals_match'] is False
    assert verification['verification']['verdict'] == 'not_repaired'
    assert DBHistoryEvents(database).delete_history_events_by_identifier(identifiers[:1]) is None
    verification = assert_proper_sync_response_with_result(requests.get(verification_url))
    assert verification['verification']['withdrawals_match'] is False
    assert verification['verification']['verdict'] == 'not_repaired'


@pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1]])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize('prior_exit', [True, False])
def test_withdrawal_plan_scope_changes(
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
        prior_exit: bool,
) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    database = rotki.data.db
    chains = rotki.chains_aggregator
    monkeypatch.setattr(chains.ethereum.node_inquirer, 'get_block_by_number', lambda num, **_: {
        'number': num, 'hash': f'0x{num:064x}', 'timestamp': 1700000000,
        'withdrawals': [{
            'address': TEST_ADDR1, 'validatorIndex': 1, 'index': 42, 'amount': 10**9,
        }],
    })
    with database.user_write() as cursor:
        DBEth2(database).add_or_update_validators(cursor, [ValidatorDetails(
            validator_index=1,
            public_key=Eth2PubKey('0x' + f'{1:096x}'),
            validator_type=ValidatorType.DISTRIBUTING,
            withdrawal_address=TEST_ADDR1,
            activation_timestamp=Timestamp(1600000000),
        )])

    plan_id = plans.preview_missing_withdrawals(database, chains, TEST_ADDR1, 18000000)['plan_id']
    if prior_exit:
        # A manually entered exit need not be reflected in the validator record.
        with database.user_write() as cursor:
            DBHistoryEvents(database).add_history_event(cursor, EthWithdrawalEvent(
                validator_index=1,
                timestamp=TimestampMS(1699800000000),
                amount=FVal(32),
                withdrawal_address=TEST_ADDR1,
                is_exit=True,
            ))
        with pytest.raises(plans.RemediationError, match='exit'):
            plans.apply_plan(database, chains, plan_id, 'mcp_elicitation', ts_now())
        assert plans.get_plan(database, plan_id)['state'] == 'stale'
        return

    result = plans.apply_plan(database, chains, plan_id, 'mcp_elicitation', ts_now())
    assert result['verification']['verdict'] == 'repaired'
    with database.user_write() as cursor:
        database.remove_single_blockchain_accounts(
            cursor, SupportedBlockchain.ETHEREUM, [TEST_ADDR1],
        )
        assert cursor.execute('SELECT COUNT(*) FROM eth_staking_events_info').fetchone()[0] == 1
    assert plans.verify_plan(database, plan_id)['verification']['verdict'] == 'not_repaired'


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
def test_staking_reconciliation(
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    url = api_url_for(rotkehlchen_api_server, 'stakingreconciliationresource')
    payload = {'address': TEST_ADDR1, 'from_block': 10, 'to_block': 11}
    for invalid in ({'from_block': 12}, {'to_block': 42}, {'from_block': -1}):
        assert requests.post(url, json=payload | invalid).status_code == HTTPStatus.BAD_REQUEST

    def block(num: int, full_transactions: bool) -> dict[str, Any]:
        assert full_transactions is False
        return {
            'number': hex(num),
            'hash': f'0x{num:064x}',
            'parentHash': (num - 1).to_bytes(32),
            'miner': TEST_ADDR1 if num == 10 else TEST_ADDR2,
            'timestamp': hex(num * 12),
            'withdrawals': [] if num == 11 else [{
                'address': TEST_ADDR2 if index == 5 else TEST_ADDR1,
                'index': index,
                'validatorIndex': hex(index),
                'amount': '0x3b9aca00',
            } for index in range(1, 6)],
        }

    node = rotki.chains_aggregator.ethereum.node_inquirer
    monkeypatch.setattr(node, 'get_block_by_number', block)
    with rotki.data.db.user_write() as cursor:
        DBHistoryEvents(rotki.data.db).add_history_events(write_cursor=cursor, history=[
            EthWithdrawalEvent(
                validator_index=index,
                timestamp=TimestampMS(132000 if index == 3 else 120000),
                amount=FVal(2 if index == 2 else 1),
                withdrawal_address=TEST_ADDR1,
                is_exit=False,
            )
            for index in (1, 2, 3, 6)
        ])

    def query(count: int = 2) -> list[dict[str, Any]]:
        result = assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert result['blocks_checked'] == count
        assert result['reward_checks'] == [{
            'block_number': 10, 'fee_recipient': True, 'event_identifiers': [],
            'status': 'fee_recipient_without_local_group',
        }]
        return result['entries']

    entries = query()
    assert [entry['status'] for entry in entries] == [
        'matched', 'wrong_amount', 'wrong_timestamp', 'missing_in_window', 'local_only',
    ]
    assert entries[1]['local_amount'] == '2'
    assert entries[2]['local_timestamp_ms'] == 132000
    assert entries[3]['tracked'] is False
    assert entries[3]['amount'] == '1'
    assert query() == entries
    blocks = {num: block(num, False) for num in (10, 11, 12)}
    monkeypatch.setattr(node, 'get_block_by_number', lambda num, **kwargs: blocks[num])
    payload['to_block'] = 12

    def assert_unavailable() -> None:
        response = requests.post(url, json=payload)
        assert response.status_code == HTTPStatus.BAD_GATEWAY
        assert response.json()['result']['code'] == 'withdrawal_data_unavailable'

    row = blocks[10]['withdrawals'][-1]
    blocks[12]['withdrawals'] = [row | {'index': 6}]
    assert query(3) == entries
    for field, value in (
        ('index', 5), ('index', 7), ('amount', 0), ('amount', 2**64),
        ('validatorIndex', 2**64), ('validatorIndex', True),
    ):
        blocks[12]['withdrawals'] = [row | {'index': 6, field: value}]
        assert_unavailable()

    blocks[12]['withdrawals'] = []
    blocks[11]['parentHash'] = '0x' + 'ab' * 32
    assert_unavailable()
    blocks[11] = block(11, False)
    del blocks[10]['withdrawals'][1]
    assert_unavailable()
    blocks[10] = block(10, False)
    del blocks[10]['withdrawals']
    assert_unavailable()


def test_diagnosis_endpoints(rotkehlchen_api_server: APIServer) -> None:
    health = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'accountinghealthresource'),
    ))
    assert health['status'] == 'unprocessed'
    assert health['capabilities']['diagnosis_uses_network'] is False
    assert 'archive_nodes_by_chain' in health['capabilities']

    trace = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'buckettraceresource'),
        json={'location': 'ethereum', 'location_label': TEST_ADDR1, 'asset': 'ETH'},
    ))
    assert trace['rows'] == []
    assert trace['stop'] is None

    issues = assert_proper_sync_response_with_result(requests.get(
        api_url_for(rotkehlchen_api_server, 'dataissuesdiagnosisresource'),
    ))
    assert issues == {'entries': [], 'entries_found': 0, 'asset_signals': {}, 'groups': []}

    for response in (
        requests.get(api_url_for(rotkehlchen_api_server, 'dataissueexplanationresource', issue_id=99)),  # noqa: E501
        requests.post(
            api_url_for(rotkehlchen_api_server, 'transactiondiagnosisresource'),
            json={'group_identifier': 'missing'},
        ),
        requests.post(
            api_url_for(rotkehlchen_api_server, 'bridgematchdiagnosisresource'),
            json={'event_identifier': 99},
        ),
        requests.post(
            api_url_for(rotkehlchen_api_server, 'exchangetransfermatchdiagnosisresource'),
            json={'event_identifier': 99},
        ),
        requests.get(api_url_for(
            rotkehlchen_api_server,
            'remediationplanresource',
            plan_id='0' * 32,
        )),
    ):
        assert_error_response(response, status_code=HTTPStatus.NOT_FOUND)

    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as write_cursor:
        deposit_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=AssetMovement(
                group_identifier='kraken_api_dep',
                timestamp=TimestampMS(1_000_000),
                location=LOCATION_KRAKEN,
                location_label='kraken_main',
                event_subtype=HistoryEventSubType.RECEIVE,
                asset=A_ETH,
                amount=FVal('1'),
            ),
        )
    transfer_match = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'exchangetransfermatchdiagnosisresource'),
        json={'event_identifier': deposit_id},
    ))
    assert transfer_match['direction'] == 'deposit'
    assert transfer_match['conclusion'] == 'zero_eligible_candidates'
    assert transfer_match['movement_event']['event_identifier'] == deposit_id


def test_remediation_plan_endpoints(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with database.user_write() as write_cursor:
        _, bridge_id, matched_id = (DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=TimestampMS(timestamp),
                location=location,
                event_type=event_type,
                event_subtype=event_subtype,
                asset=A_ETH,
                amount=FVal(amount),
                location_label=TEST_ADDR1,
            ),
        ) for timestamp, location, event_type, event_subtype, amount in (
            (1_000, LOCATION_ETHEREUM, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '2'),
            (1_000_000, LOCATION_ETHEREUM, HistoryEventType.DEPOSIT, HistoryEventSubType.BRIDGE, '1'),  # noqa: E501
            (1_060_000, LOCATION_OPTIMISM, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '0.995'),  # noqa: E501
        ))

    plans_url = api_url_for(rotkehlchen_api_server, 'remediationplansresource')
    assert_error_response(
        requests.post(plans_url, json={'kind': 'redecode'}),
        contained_in_msg='needs group_identifiers',
    )
    assert_error_response(
        requests.post(plans_url, json={
            'kind': 'bridge_link',
            'bridge_event_identifier': bridge_id,
            'matched_event_identifier': 999,
        }),
        contained_in_msg='Both events of the link must exist',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )

    plan = assert_proper_response_with_result(
        response=requests.post(plans_url, json={
            'kind': 'bridge_link',
            'bridge_event_identifier': bridge_id,
            'matched_event_identifier': matched_id,
            'async_query': True,
        }),
        rotkehlchen_api_server=rotkehlchen_api_server,
        async_query=True,
    )
    assert plan['state'] == 'pending'
    apply_url = api_url_for(
        rotkehlchen_api_server,
        'remediationplanapplyresource',
        plan_id=plan['plan_id'],
    )
    assert_error_response(
        requests.post(apply_url, json={'approval_method': 'agent', 'approved_at': ts_now()}),
        contained_in_msg='Must be one of',
    )

    applied = assert_proper_sync_response_with_result(requests.post(
        apply_url,
        json={'approval_method': 'mcp_elicitation', 'approved_at': ts_now()},
    ))
    assert applied['state'] == 'applied'
    assert applied['verification']['reevaluated'] is True
    assert assert_proper_sync_response_with_result(requests.get(api_url_for(
        rotkehlchen_api_server,
        'remediationplanverificationresource',
        plan_id=plan['plan_id'],
    )))['verification']['verdict'] == applied['verification']['verdict']
    assert_error_response(
        requests.patch(
            api_url_for(rotkehlchen_api_server, 'remediationplanrejectresource', plan_id=plan['plan_id']),  # noqa: E501
            json={},
        ),
        contained_in_msg='The plan is applied',
        status_code=HTTPStatus.CONFLICT,
        result_exists=True,
    )
