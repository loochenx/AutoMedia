"""Add console account overrides and bounded logout receipts without importing credentials."""
from app.contracts.episode_identity import utc_stamp

VERSION = "v141_console_account"


def apply(conn):
    conn.execute("""CREATE TABLE console_account (
        id INTEGER PRIMARY KEY CHECK(id=1), username TEXT NOT NULL,
        password_verifier TEXT NOT NULL, revision TEXT NOT NULL)""")
    conn.execute("INSERT INTO console_account VALUES(1,'','','')")
    conn.execute("""CREATE TABLE console_logout (
        token_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL)""")
    conn.execute("CREATE INDEX console_logout_expiry ON console_logout(expires)")
    conn.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))
