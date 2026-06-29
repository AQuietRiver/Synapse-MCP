//! Verifies the exact path db.rs uses for hard-deletes: load vec0.dll with the
//! `sqlite3_vec_init` entry point, then insert and DELETE from a vec0 virtual
//! table. Run from the crate root so "vec0.dll" resolves to src-tauri/vec0.dll.

use rusqlite::Connection;

fn vec_bytes(v: &[f32]) -> Vec<u8> {
    let mut b = Vec::with_capacity(v.len() * 4);
    for f in v {
        b.extend_from_slice(&f.to_le_bytes());
    }
    b
}

#[test]
fn loads_vec_extension_and_deletes() {
    let conn = Connection::open_in_memory().expect("open");
    unsafe {
        conn.load_extension_enable().expect("enable");
        conn.load_extension("vec0.dll", Some("sqlite3_vec_init"))
            .expect("load vec0.dll with sqlite3_vec_init");
        conn.load_extension_disable().expect("disable");
    }

    conn.execute_batch("CREATE VIRTUAL TABLE v USING vec0(embedding float[4]);")
        .expect("create vec0 table");

    let emb = vec_bytes(&[1.0, 0.0, 0.0, 0.0]);
    conn.execute(
        "INSERT INTO v(rowid, embedding) VALUES (1, ?1)",
        rusqlite::params![emb],
    )
    .expect("insert vector");

    let n: i64 = conn
        .query_row("SELECT COUNT(*) FROM v", [], |r| r.get(0))
        .unwrap();
    assert_eq!(n, 1, "row should be present after insert");

    conn.execute("DELETE FROM v WHERE rowid = 1", [])
        .expect("delete from vec0 table");

    let n2: i64 = conn
        .query_row("SELECT COUNT(*) FROM v", [], |r| r.get(0))
        .unwrap();
    assert_eq!(n2, 0, "vector must actually leave the table on delete");
}
