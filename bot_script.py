import os
import sqlite3
import time
import secrets
import requests
import logging

# --- CONFIGURATION ---
# The path where the SQLite database will be stored (aligned with Home Assistant add-on persistent storage)
DB_PATH = os.environ.get("BOT_DB_PATH", "/config/remoteterm/directory_bot.db")

# The local API URL for RemoteTerm (assuming the bot runs inside the same container)
API_BASE_URL = os.environ.get("REMOTETERM_API_URL", "http://127.0.0.1:8000")

# Basic Authentication parameters for API calls
API_USER = os.environ.get("MESHCORE_BASIC_AUTH_USERNAME")
API_PASS = os.environ.get("MESHCORE_BASIC_AUTH_PASSWORD")

# Setup basic logging to see errors in RemoteTerm's console
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("DirectoryBot")

def init_db():
    """Initializes the SQLite schema. Ensures the directory survives reboots."""
    # Ensure the directory exists
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.executescript("""
        CREATE TABLE IF NOT EXISTS channels (
            channel_name TEXT PRIMARY KEY,
            aes_key TEXT,
            creator_id TEXT
        );
        CREATE TABLE IF NOT EXISTS whitelist (
            node_id TEXT,
            channel_name TEXT,
            PRIMARY KEY (node_id, channel_name)
        );
        CREATE TABLE IF NOT EXISTS pending_knocks (
            node_id TEXT,
            channel_name TEXT,
            status TEXT,
            timestamp INTEGER,
            sender_name TEXT,
            PRIMARY KEY (node_id, channel_name)
        );
    """)
    
    # Safe migration: Add sender_name column if upgrading from an older version of the bot DB
    try:
        cursor.execute("ALTER TABLE pending_knocks ADD COLUMN sender_name TEXT")
    except sqlite3.OperationalError:
        pass # Column already exists
        
    conn.commit()
    return conn

# Run DB init once when the script is loaded
init_db()

# --- API HELPER FUNCTIONS ---

def get_auth_tuple():
    """Returns the auth tuple if credentials exist, else None."""
    if API_USER and API_PASS:
        return (API_USER, API_PASS)
    return None

def send_dm_via_api(target_key: str, message: str):
    """Hits the /api/messages/direct endpoint to send an out-of-band DM."""
    url = f"{API_BASE_URL}/api/messages/direct"
    payload = {
        "destination": target_key,
        "text": message
    }
    try:
        response = requests.post(url, json=payload, auth=get_auth_tuple(), timeout=5)
        response.raise_for_status()
        logger.info(f"Successfully sent out-of-band DM to {target_key[:8]}")
    except Exception as e:
        logger.error(f"Failed to send DM via API: {e}")

def send_channel_message_via_api(channel_key: str, message: str):
    """Hits the /api/messages/channel endpoint to broadcast to a private channel."""
    url = f"{API_BASE_URL}/api/messages/channel"
    payload = {
        "channel_key": channel_key,
        "text": message
    }
    try:
        response = requests.post(url, json=payload, auth=get_auth_tuple(), timeout=5)
        response.raise_for_status()
        logger.info(f"Successfully broadcast to channel {channel_key}")
    except Exception as e:
        logger.error(f"Failed to broadcast to channel via API: {e}")

# --- MAIN BOT LOGIC ---

def bot(**kwargs) -> str | list[str] | None:
    """
    Main entrypoint called by RemoteTerm.
    """
    message_text = kwargs.get("message_text", "").strip()
    is_dm = kwargs.get("is_dm", False)
    is_outgoing = kwargs.get("is_outgoing", False)
    channel_name = kwargs.get("channel_name")
    sender_key = kwargs.get("sender_key")
    sender_name = kwargs.get("sender_name")

    # 1. Ignore our own outgoing messages and non-commands
    if is_outgoing or not message_text.startswith("/"):
        return None

    parts = message_text.split()
    command = parts[0].lower()  # FIXED: added index

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    try:
        # --- RESOURCE OPTIMIZATION ---
        # Fetch known channels once to short-circuit invalid requests early
        cursor.execute("SELECT channel_name FROM channels")
        known_channels = {row[0] for row in cursor.fetchall()}

        # Early exit for private channels: ignore messages in channels the bot doesn't track
        if not is_dm and channel_name not in known_channels:
            return None

        # ==========================================
        # PUBLIC COMMANDS (Sent via DM to the bot)
        # ==========================================
        if is_dm:
            if command == "/list":
                if not known_channels:
                    return "Directory is empty. Use /create [Name] to make one."
                
                res = "📡 Available Channels:\n"
                for c in known_channels:
                    res += f"- {c}\n"
                res += "\nReply /knock [Name] to request access."
                return res

            elif command == "/create" and len(parts) > 1:
                # Support channel names with spaces
                new_channel = " ".join(parts[1:])
                
                # Check known_channels set to instantly block duplicates
                if new_channel in known_channels:
                    return f"❌ Error: Channel '{new_channel}' already exists."
                    
                # Generate a 16-byte hex string (32 chars) for AES-128
                new_key = secrets.token_hex(16) 
                
                try:
                    cursor.execute("INSERT INTO channels (channel_name, aes_key, creator_id) VALUES (?, ?, ?)", 
                                   (new_channel, new_key, sender_key))
                    # Auto-whitelist creator
                    cursor.execute("INSERT INTO whitelist (node_id, channel_name) VALUES (?, ?)", 
                                   (sender_key, new_channel))
                    conn.commit()
                    return f"'{new_channel}' {new_key}"
                except sqlite3.IntegrityError:
                    return f"❌ Error: Channel '{new_channel}' already exists."

            elif command == "/knock" and len(parts) > 1:
                # Support channel names with spaces
                target_channel = " ".join(parts[1:])
                
                # Check known_channels set to instantly block invalid knocks
                if target_channel not in known_channels:
                    return f"❌ Error: Channel '{target_channel}' not found."
                
                # Fetch the AES key since we know the channel exists
                cursor.execute("SELECT aes_key FROM channels WHERE channel_name = ?", (target_channel,))
                aes_key = cursor.fetchone()[0]  # FIXED: added index

                # Check Whitelist (Fast-track)
                cursor.execute("SELECT 1 FROM whitelist WHERE node_id = ? AND channel_name = ?", (sender_key, target_channel))
                if cursor.fetchone():
                    return f"'{target_channel}' {aes_key}"

                # Rate Limiting & Pending Knock Registration
                current_time = int(time.time())
                cursor.execute("SELECT timestamp FROM pending_knocks WHERE node_id = ? AND channel_name = ?", (sender_key, target_channel))
                last_knock = cursor.fetchone()
                
                if last_knock and (current_time - last_knock[0]) < 900: # FIXED: added index for 15 minutes cooldown
                    return None # Silently ignore spam
                
                display_name = sender_name if sender_name else "Unknown Node"

                # Insert or update the pending knock, now including the display name
                cursor.execute("""
                    INSERT INTO pending_knocks (node_id, channel_name, status, timestamp, sender_name) 
                    VALUES (?, ?, 'pending', ?, ?)
                    ON CONFLICT(node_id, channel_name) 
                    DO UPDATE SET timestamp=excluded.timestamp, status='pending', sender_name=excluded.sender_name
                """, (sender_key, target_channel, current_time, display_name))
                conn.commit()

                # --- OUT OF BAND API CALL ---
                # Broadcast the request into the target channel using their name
                knock_msg = f"🔔 {display_name} ({sender_key[:8]}) is knocking. Reply /approve {display_name} to let them in."
                send_channel_message_via_api(aes_key, knock_msg)

                # Standard return replies to the DM
                return f"⏳ Knock sent to {target_channel}. Waiting for group approval..."

            else:
                return "❓ Unknown command or missing arguments.\nAvailable DM commands:\n- /list\n- /create [ChannelName]\n- /knock [ChannelName]"

        # ==========================================
        # PRIVATE COMMANDS (Sent inside the channel)
        # ==========================================
        else: # not is_dm
            if command == "/approve" and len(parts) > 1:
                # Rejoin the name in case it contains spaces (e.g., "John Doe")
                target_identifier = " ".join(parts[1:])
                
                # Smart Lookup: Find by exact Name (case-insensitive) OR partial Node ID
                cursor.execute("""
                    SELECT node_id, sender_name FROM pending_knocks 
                    WHERE channel_name = ? AND status = 'pending' AND 
                    (LOWER(sender_name) = LOWER(?) OR node_id LIKE ?)
                """, (channel_name, target_identifier, f"{target_identifier}%"))
                
                knock_rows = cursor.fetchall()
                
                if not knock_rows:
                    return f"❌ No pending knocks found matching '{target_identifier}'."
                elif len(knock_rows) > 1:
                    # Name collision safeguard!
                    return f"⚠️ Multiple pending knocks match '{target_identifier}'. Please approve using their short key instead: /approve [key]"
                
                target_node = knock_rows[0][0]       # FIXED: indexed tuple
                target_node_name = knock_rows[0][1]  # FIXED: indexed tuple
                
                # Get the channel key
                cursor.execute("SELECT aes_key FROM channels WHERE channel_name = ?", (channel_name,))
                channel_row = cursor.fetchone()
                if not channel_row:
                    return "❌ Error: Channel key not found in database."
                    
                aes_key = channel_row[0] # FIXED: added index

                # Approve: Add to whitelist, remove from pending
                cursor.execute("INSERT OR IGNORE INTO whitelist (node_id, channel_name) VALUES (?, ?)", (target_node, channel_name))
                cursor.execute("DELETE FROM pending_knocks WHERE node_id = ? AND channel_name = ?", (target_node, channel_name))
                conn.commit()

                # --- OUT OF BAND API CALL ---
                # DM the plain text key to the newly approved user
                welcome_msg = f"'{channel_name}' {aes_key}"
                send_dm_via_api(target_node, welcome_msg)

                # Standard return announces the approval in the channel
                return f"✅ {target_node_name} ({target_node[:8]}) has been approved and sent the key."

            elif command == "/delete":
                # Drops the channel from the directory entirely
                cursor.execute("DELETE FROM channels WHERE channel_name = ?", (channel_name,))
                cursor.execute("DELETE FROM whitelist WHERE channel_name = ?", (channel_name,))
                cursor.execute("DELETE FROM pending_knocks WHERE channel_name = ?", (channel_name,))
                conn.commit()
                return f"🗑️ Channel '{channel_name}' has been deleted from the public directory."

            else:
                return "❓ Unknown channel command or missing arguments.\nAvailable commands:\n- /approve [Name or Key]\n- /delete"

    except Exception as e:
        logger.error(f"Database error: {e}")
        return "⚠️ Bot encountered an internal error."
    
    finally:
        conn.close()

    return None