"""Load isolated real bridge modules and create test databases."""

import importlib.util
from pathlib import Path
import sqlite3


BRIDGE_PATH = Path(__file__).resolve().parents[2] / "app" / "rns_bridge.py"


def load_bridge_module(namespace):
    """Execute a fresh production bridge module with test-only globals.

    A fresh module is important: reloading a module reuses its dictionary and
    leaves test-only keys (for example a fake ``open``) behind.
    """
    spec = importlib.util.spec_from_file_location("app.rns_bridge", BRIDGE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load bridge from {BRIDGE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.__dict__.update(namespace)
    return module


def load_bridge(namespace):
    """Return the fresh module dictionary, keeping functions and mutations together."""
    return load_bridge_module(namespace).__dict__


def make_grdb_store(path: str | Path, *, legacy: bool = False) -> Path:
    """Create the real bridge-facing GRDB schema in an isolated database."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sent_interface = "" if legacy else ", sent_interface BLOB"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            " message_id BLOB PRIMARY KEY, conversation_hash BLOB, destination_hash BLOB,"
            " source_hash BLOB, signature BLOB, timestamp REAL, title BLOB, content BLOB,"
            " fields BLOB, stamp BLOB, state INTEGER, method INTEGER, delivery_attempts INTEGER,"
            " progress REAL, incoming INTEGER, rssi REAL, snr REAL, q REAL, ratchet_id BLOB,"
            " packed_lxmf BLOB, receiving_interface TEXT, reply_to_id BLOB,"
            " reactions_json TEXT, created_at REAL, updated_at REAL" + sent_interface + ")"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS conversations ("
            " destination_hash BLOB, display_name TEXT, last_message_timestamp REAL,"
            " last_message_preview TEXT, unread_count INTEGER, is_unread INTEGER,"
            " is_favorite INTEGER, icon_name TEXT, icon_fg_color TEXT, icon_bg_color TEXT,"
            " created_at REAL, updated_at REAL, is_pinned INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
    return path
