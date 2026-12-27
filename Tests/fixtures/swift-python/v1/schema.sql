PRAGMA foreign_keys = ON;
CREATE TABLE conversations (
    destination_hash BLOB PRIMARY KEY NOT NULL,
    display_name TEXT,
    last_message_timestamp DOUBLE,
    last_message_preview TEXT,
    unread_count INTEGER DEFAULT 0,
    is_unread INTEGER DEFAULT 0,
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    is_favorite INTEGER DEFAULT 0,
    icon_name TEXT,
    icon_fg_color TEXT,
    icon_bg_color TEXT,
    is_pinned INTEGER DEFAULT 0
);
CREATE TABLE messages (
    message_id BLOB PRIMARY KEY NOT NULL,
    conversation_hash BLOB NOT NULL REFERENCES conversations(destination_hash) ON DELETE CASCADE,
    destination_hash BLOB NOT NULL,
    source_hash BLOB NOT NULL,
    signature BLOB NOT NULL,
    timestamp DOUBLE NOT NULL,
    title BLOB,
    content BLOB NOT NULL,
    fields BLOB,
    stamp BLOB,
    state INTEGER NOT NULL,
    method INTEGER NOT NULL,
    delivery_attempts INTEGER DEFAULT 0,
    progress DOUBLE DEFAULT 0.0,
    incoming INTEGER NOT NULL,
    rssi DOUBLE,
    snr DOUBLE,
    q DOUBLE,
    ratchet_id BLOB,
    packed_lxmf BLOB NOT NULL,
    created_at DOUBLE NOT NULL,
    updated_at DOUBLE NOT NULL,
    receiving_interface TEXT,
    reply_to_id TEXT,
    reactions_json TEXT,
    sent_interface TEXT
);
CREATE INDEX idx_messages_conversation_timestamp ON messages(conversation_hash, timestamp);
CREATE INDEX idx_messages_state ON messages(state);
CREATE INDEX idx_messages_timestamp ON messages(timestamp);
CREATE INDEX idx_conversations_last_timestamp ON conversations(last_message_timestamp);
CREATE INDEX idx_messages_reply_to ON messages(reply_to_id);
PRAGMA user_version = 7;
