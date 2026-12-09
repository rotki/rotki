use rusqlite::Connection;
use std::env;

fn open(path: &str, key: &str) -> rusqlite::Result<Connection> {
    let conn = Connection::open(path)?;
    conn.pragma_update(None, "KEY", key)?;
    Ok(conn)
}

fn main() {
    let args: Vec<String> = env::args().collect();
    let (mode, path, key) = (&args[1], &args[2], &args[3]);
    match mode.as_str() {
        "read" => {
            let conn = open(path, key).expect("open");
            let (n, total): (i64, i64) = conn
                .query_row("SELECT count(*), sum(length(payload)) FROM t", [], |r| Ok((r.get(0)?, r.get(1)?)))
                .expect("read with key");
            let sample: String = conn.query_row("SELECT payload FROM t WHERE id = 777", [], |r| r.get(0)).expect("row");
            let ver: String = conn.query_row("PRAGMA cipher_version", [], |r| r.get(0)).expect("ver");
            let prov: String = conn.query_row("PRAGMA cipher_provider_version", [], |r| r.get(0)).expect("prov");
            println!("rust read: rows={n} bytes={total} row777={} sqlcipher={ver} provider={prov}", &sample[..24]);
        }
        "write" => {
            let conn = open(path, key).expect("open");
            conn.execute_batch("CREATE TABLE t (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)").expect("create");
            let tx = conn.unchecked_transaction().expect("tx");
            for i in 0..5000 {
                tx.execute("INSERT INTO t (id, payload) VALUES (?1, ?2)", (i, format!("rust-row-{i:06}-{}", "x".repeat(200)))).expect("insert");
            }
            tx.commit().expect("commit");
            println!("rust wrote {path}");
        }
        "wrongkey" => {
            let conn = open(path, key).expect("open");
            match conn.query_row("SELECT count(*) FROM t", [], |r| r.get::<_, i64>(0)) {
                Ok(n) => { println!("UNEXPECTED: wrong key read {n} rows"); std::process::exit(1) }
                Err(e) => println!("rust wrong key rejected: {e}"),
            }
        }
        "fixture" => {
            let conn = open(path, key).expect("open");
            let mut stmt = conn.prepare("SELECT value FROM secrets ORDER BY id").expect("prepare");
            let vals: Vec<String> = stmt.query_map([], |r| r.get(0)).expect("query").map(|v| v.expect("row")).collect();
            println!("rust read fixture: {vals:?}");
        }
        _ => unreachable!(),
    }
}
