import sys
from sqlcipher3 import dbapi2 as sqlcipher

mode, path, key = sys.argv[1:4]
conn = sqlcipher.connect(path)
conn.execute(f"PRAGMA key='{key}';")
if mode == 'write':
    conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
    conn.executemany('INSERT INTO t (id, payload) VALUES (?, ?)', ((i, f'py-row-{i:06}-' + 'y' * 200) for i in range(5000)))
    conn.commit()
    print('python wrote', path)
else:
    n, total = conn.execute('SELECT count(*), sum(length(payload)) FROM t').fetchone()
    sample = conn.execute('SELECT payload FROM t WHERE id = 777').fetchone()[0]
    ver = conn.execute('PRAGMA cipher_version').fetchone()[0]
    prov = conn.execute('PRAGMA cipher_provider_version').fetchone()[0]
    print(f'python read: rows={n} bytes={total} row777={sample[:24]} sqlcipher={ver} provider={prov}')
