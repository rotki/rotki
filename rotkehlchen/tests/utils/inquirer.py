from rotkehlchen.chain.ethereum.oracles.onchain import OnchainPriceOracle
from rotkehlchen.inquirer import CurrentPriceOracle, Inquirer


def inquirer_inject_evm_managers_set_order(
        inquirer,
        add_defi_oracles,
        current_price_oracles_order,
        evm_managers,
) -> None:
    inquirer.inject_evm_managers([
        (evm_manager.node_inquirer.chain_id, evm_manager)
        for evm_manager in evm_managers
    ])
    if add_defi_oracles is True:
        Inquirer().add_defi_oracles(onchain=OnchainPriceOracle())
    else:  # make sure only not on-chain oracles are in there
        current_price_oracles_order = tuple(
            oracle for oracle in current_price_oracles_order
            if oracle != CurrentPriceOracle.ONCHAIN
        )

    inquirer.set_oracles_order(current_price_oracles_order)
