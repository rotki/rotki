from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rotkehlchen.db.drivers.sqlite import DBConnection


def globaldb_data_migration_4(conn: DBConnection) -> None:
    """Introduced at 1.45.0: make sure the ERC1155 token kind exists.

    The v18 to v19 upgrade also adds it, but global DBs that were upgraded to v19 by a develop or
    nightly version before that step was added do not run the upgrade again.
    """
    with conn.write_ctx() as write_cursor:
        write_cursor.execute(
            'INSERT OR IGNORE INTO token_kinds(token_kind, seq) VALUES (?, ?)',
            ('F', 6),
        )
