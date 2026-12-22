"""Single-group Instagram command bot using instagrapi's unofficial private API.

This project is not affiliated with or endorsed by Instagram/Meta.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

LOG = logging.getLogger("ig-gc-bot")


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    session_id: str
    target_group_id: str
    owner_id: str
    admin_ids: tuple[str, ...]
    prefix: str
    database_path: str
    auto_filter_alerts: bool
    poll_interval: float

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            session_id=os.getenv("IG_SESSION_ID", "").strip(),
            target_group_id=os.getenv("TARGET_GROUP_ID", "").strip(),
            owner_id=os.getenv("OWNER_ID", "").strip(),
            admin_ids=tuple(
                value.strip()
                for value in os.getenv("ADMIN_IDS", "").split(",")
                if value.strip()
            ),
            prefix=os.getenv("BOT_PREFIX", "!") or "!",
            database_path=os.getenv("DATABASE_PATH", "./data/bot.db"),
            auto_filter_alerts=env_bool("AUTO_FILTER_ALERTS", False),
            poll_interval=max(3.0, float(os.getenv("POLL_INTERVAL", "5"))),
        )

    def validate(self) -> None:
        missing = [
            name
            for name, value in (
                ("IG_SESSION_ID", self.session_id),
                ("TARGET_GROUP_ID", self.target_group_id),
                ("OWNER_ID", self.owner_id),
            )
            if not value
        ]
        if missing:
            raise SystemExit(
                "Missing required environment variable(s): " + ", ".join(missing)
            )
        if len(self.session_id) < 30:
            raise SystemExit(
                "IG_SESSION_ID does not look valid. Set the sessionid cookie value, "
                "not the full cookie header."
            )
        if not self.prefix or len(self.prefix) > 3:
            raise SystemExit("BOT_PREFIX must contain 1 to 3 characters.")
        if not self.owner_id.isdigit():
            raise SystemExit(
                "OWNER_ID must be the numeric Instagram user ID, not a username."
            )
        if not self.target_group_id.isdigit():
            raise SystemExit(
                "TARGET_GROUP_ID must be the numeric group thread ID (or thread PK)."
            )
        for admin_id in self.admin_ids:
            if not admin_id.isdigit():
                raise SystemExit(
                    "Every ADMIN_IDS entry must be a numeric Instagram user ID."
                )


def parse_command(text: str, prefix: str = "!") -> tuple[str, list[str]] | None:
    """Parse a prefixed command; return None for an ordinary message."""
    text = (text or "").strip()
    if not text.startswith(prefix):
        return None
    try:
        parts = shlex.split(text[len(prefix):])
    except ValueError:
        return ("__parse_error__", [])
    if not parts:
        return ("", [])
    return parts[0].lower(), parts[1:]


class Store:
    def __init__(
        self,
        path: str,
        owner_id: str,
        seed_admin_ids: Iterable[str] = (),
    ) -> None:
        self.path = path
        self.owner_id = str(owner_id)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db(tuple(str(value) for value in seed_admin_ids))

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=20)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self, seed_admin_ids: tuple[str, ...]) -> None:
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS admins (
                    user_id TEXT PRIMARY KEY,
                    added_by TEXT NOT NULL,
                    created REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS warnings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_warnings_user
                    ON warnings(user_id, id DESC);

                CREATE TABLE IF NOT EXISTS filters (
                    phrase TEXT PRIMARY KEY,
                    created REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    created REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created REAL NOT NULL,
                    actor_id TEXT,
                    command TEXT NOT NULL,
                    details TEXT NOT NULL
                );
                """
            )

            # Sync configured admins from the environment.
            now = time.time()
            for admin_id in seed_admin_ids:
                admin_id = str(admin_id).strip()
                if admin_id.isdigit() and admin_id != self.owner_id:
                    con.execute(
                        """
                        INSERT OR IGNORE INTO admins(user_id, added_by, created)
                        VALUES (?, ?, ?)
                        """,
                        (admin_id, self.owner_id, now),
                    )

            con.execute(
                """
                INSERT OR IGNORE INTO settings(key, value)
                VALUES('admins_seeded', '1')
                """
            )

            # Keep the deduplication table bounded.
            con.execute(
                "DELETE FROM processed_messages WHERE created < ?",
                (time.time() - 60 * 60 * 24 * 45,),
            )

    def is_admin(self, user_id: str) -> bool:
        user_id = str(user_id)
        if user_id == self.owner_id:
            return True
        with self.connect() as con:
            row = con.execute(
                "SELECT 1 FROM admins WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row is not None

    def add_admin(self, user_id: str, actor_id: str) -> bool:
        user_id = str(user_id)
        if user_id == self.owner_id:
            return False
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT OR IGNORE INTO admins(user_id, added_by, created)
                VALUES (?, ?, ?)
                """,
                (user_id, str(actor_id), time.time()),
            )
            return cur.rowcount > 0

    def remove_admin(self, user_id: str) -> bool:
        user_id = str(user_id)
        if user_id == self.owner_id:
            return False
        with self.connect() as con:
            cur = con.execute(
                "DELETE FROM admins WHERE user_id = ?", (user_id,)
            )
            return cur.rowcount > 0

    def admins(self) -> list[str]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT user_id FROM admins ORDER BY created"
            ).fetchall()
        return [self.owner_id] + [row["user_id"] for row in rows]

    def add_warning(self, user_id: str, actor_id: str, reason: str) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO warnings(user_id, actor_id, reason, created)
                VALUES (?, ?, ?, ?)
                """,
                (str(user_id), str(actor_id), reason[:500], time.time()),
            )

    def warnings(self, user_id: str, limit: int = 20) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """
                SELECT actor_id, reason, created
                FROM warnings
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(user_id), limit),
            ).fetchall()

    def add_filter(self, phrase: str) -> bool:
        phrase = phrase.strip().casefold()
        if not phrase:
            return False
        with self.connect() as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO filters(phrase, created) VALUES (?, ?)",
                (phrase, time.time()),
            )
            return cur.rowcount > 0

    def remove_filter(self, phrase: str) -> bool:
        with self.connect() as con:
            cur = con.execute(
                "DELETE FROM filters WHERE phrase = ?",
                (phrase.strip().casefold(),),
            )
            return cur.rowcount > 0

    def filters(self) -> list[str]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT phrase FROM filters ORDER BY phrase"
            ).fetchall()
        return [row["phrase"] for row in rows]

    def matching_filters(self, message: str) -> list[str]:
        lowered = message.casefold()
        return [phrase for phrase in self.filters() if phrase in lowered]

    def mark_processed(self, message_id: str) -> bool:
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT OR IGNORE INTO processed_messages(message_id, created)
                VALUES (?, ?)
                """,
                (str(message_id), time.time()),
            )
            return cur.rowcount > 0

    def log_event(
        self,
        actor_id: str | None,
        command: str,
        details: str = "",
    ) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO events(created, actor_id, command, details)
                VALUES (?, ?, ?, ?)
                """,
                (
                    time.time(),
                    str(actor_id) if actor_id is not None else None,
                    command[:80],
                    details[:500],
                ),
            )

    def counts(self) -> dict[str, int]:
        with self.connect() as con:
            return {
                "warnings": con.execute(
                    "SELECT COUNT(*) FROM warnings"
                ).fetchone()[0],
                "filters": con.execute(
                    "SELECT COUNT(*) FROM filters"
                ).fetchone()[0],
                "admins": con.execute(
                    "SELECT COUNT(*) FROM admins"
                ).fetchone()[0] + 1,
                "events": con.execute(
                    "SELECT COUNT(*) FROM events"
                ).fetchone()[0],
            }


class InstagramGroupBot:
    def __init__(self, client: Any, config: Config, store: Store) -> None:
        self.client = client
        self.config = config
        self.store = store
        self.bot_user_id = str(client.user_id)
        self.target_input_id = config.target_group_id
        self.target_thread_id: str | None = None
        self.target_thread_pk: str | None = None
        self.target_title = "Instagram group"
        self._last_filter_alert: dict[str, float] = {}
        self._message_poll_lock = threading.Lock()

    def resolve_target_group(self) -> None:
        """Resolve either thread.id or thread.pk to the Direct route ID."""
        try:
            threads = self.client.direct_threads(amount=100)
        except Exception as exc:
            raise RuntimeError(
                f"Could not read Instagram inbox ({type(exc).__name__})."
            ) from exc

        for thread in threads:
            thread_id = str(getattr(thread, "id", "") or "")
            thread_pk = str(getattr(thread, "pk", "") or "")
            if self.target_input_id in {thread_id, thread_pk}:
                if not bool(getattr(thread, "is_group", False)):
                    raise RuntimeError(
                        "TARGET_GROUP_ID matched a one-to-one chat, not a group chat."
                    )
                self.target_thread_id = thread_id or thread_pk
                self.target_thread_pk = thread_pk or thread_id
                self.target_title = str(
                    getattr(thread, "thread_title", "")
                    or getattr(thread, "title", "")
                    or "Instagram group"
                )
                return

        raise RuntimeError(
            "Target group was not found in the latest 100 Direct inbox threads. "
            "Make sure the logged-in account is a member of that group and that "
            "TARGET_GROUP_ID is correct."
        )

    def _send(self, text: str) -> None:
        if not self.target_thread_id:
            raise RuntimeError("Target group has not been resolved.")
        self.client.direct_answer(int(self.target_thread_id), text[:950])

    def _resolve_user_id(self, raw: str) -> tuple[str, str]:
        raw = raw.strip()
        if raw.isdigit():
            return raw, raw

        username = raw.lstrip("@").strip()
        if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
            raise ValueError(
                "Use a numeric user ID or an Instagram @username."
            )
        user_id = str(self.client.user_id_from_username(username))
        return user_id, "@" + username

    def _handle_filter_scan(self, actor_id: str, text: str) -> None:
        if not self.config.auto_filter_alerts:
            return

        matches = self.store.matching_filters(text)
        if not matches:
            return

        now = time.time()
        last = self._last_filter_alert.get(actor_id, 0)
        if now - last < 30:
            return

        self._last_filter_alert[actor_id] = now
        phrase = matches[0]
        self.store.add_warning(
            actor_id,
            self.bot_user_id,
            f"Automatic filter match: {phrase}",
        )
        self.store.log_event(actor_id, "auto-filter", phrase)
        self._send(
            f"⚠️ Filter match detected for user ID {actor_id}. "
            f"Matched phrase: {phrase!r}. This bot flags and logs messages; "
            "it does not remove or restrict members' messages."
        )

    def process_message(self, message: Any) -> None:
        message_id = str(getattr(message, "id", "") or "")
        if not message_id:
            LOG.debug(
                "Skipping Direct message with no ID; type=%s",
                type(message).__name__,
            )
            return

        if not self.store.mark_processed(message_id):
            return

        actor_value = getattr(message, "user_id", None)
        if actor_value is None:
            LOG.info("Message %s has no user_id; cannot authorize it.", message_id)
            return

        actor_id = str(actor_value)
        if actor_id == self.bot_user_id:
            return

        text = str(getattr(message, "text", None) or "").strip()
        if not text:
            return

        LOG.info(
            "Received group message id=%s sender=%s text=%r",
            message_id,
            actor_id,
            text[:120],
        )

        parsed = parse_command(text, self.config.prefix)
        if parsed is None:
            self._handle_filter_scan(actor_id, text)
            return

        # All commands, including help and ping, are admin-only.
        if not self.store.is_admin(actor_id):
            LOG.warning("Command denied for non-admin user ID %s", actor_id)
            self.store.log_event(actor_id, "denied", text[:100])
            return

        command, args = parsed
        try:
            reply = self.execute_command(actor_id, command, args, message)
            if reply:
                self._send(reply)
        except Exception as exc:
            LOG.exception("Command failed: %s", command)
            self.store.log_event(
                actor_id,
                "error",
                f"{command}: {type(exc).__name__}",
            )
            try:
                self._send(
                    f"Command failed ({type(exc).__name__}). "
                    "Check the application logs."
                )
            except Exception:
                LOG.exception("Could not send command error to group.")

    def execute_command(
        self,
        actor_id: str,
        command: str,
        args: list[str],
        source_message: Any,
    ) -> str | None:
        self.store.log_event(actor_id, command, " ".join(args))

        if command == "__parse_error__":
            return (
                "Command syntax error. Put multi-word arguments in double quotes. "
                'Example: !warn @user "spamming links"'
            )
        if not command:
            return "Empty command. Use !help."

        if command in {"help", "commands"}:
            return (
                "Admin commands:\n"
                "!help | !ping | !status | !groupinfo | !members | !stats\n"
                "!warn <@username|user_id> [reason]\n"
                "!warnings <@username|user_id>\n"
                "!filter-add <phrase> | !filter-remove <phrase>\n"
                "!filter-list | !filter-check <text>\n"
                "!admin-add <@username|user_id>\n"
                "!admin-remove <@username|user_id> | !admins\n"
                "!say <message> | !react <emoji>\n"
                "Not available: !kick, !ban, !mute, !tagall."
            )

        if command == "ping":
            return "🏓 Pong. Instagram group listener is online."

        if command == "status":
            counts = self.store.counts()
            return (
                f"✅ Online | Group: {self.target_title} | "
                f"Admins: {counts['admins']} | "
                f"Warnings: {counts['warnings']} | "
                f"Filters: {counts['filters']}"
            )

        if command in {"groupinfo", "members"}:
            if not self.target_thread_id:
                return "Target group has not been resolved."
            thread = self.client.direct_thread(
                int(self.target_thread_id),
                amount=1,
            )
            users = list(getattr(thread, "users", []) or [])

            if command == "groupinfo":
                title = str(
                    getattr(thread, "thread_title", "") or self.target_title
                )
                return (
                    f"Group: {title}\n"
                    f"Members returned by Instagram: {len(users)}\n"
                    f"Thread ID: {self.target_thread_id}"
                )

            lines = [
                f"@{getattr(user, 'username', 'unknown')} "
                f"(ID: {getattr(user, 'pk', 'unknown')})"
                for user in users[:30]
            ]
            extra = (
                f"\n…and {len(users) - 30} more."
                if len(users) > 30
                else ""
            )
            return (
                "Group members:\n"
                + ("\n".join(lines) if lines else "Instagram returned no member list.")
                + extra
            )

        if command == "stats":
            counts = self.store.counts()
            return "Bot stats: " + " | ".join(
                f"{key}: {value}" for key, value in counts.items()
            )

        if command == "warn":
            if not args:
                return "Usage: !warn <@username|user_id> [reason]"
            user_id, label = self._resolve_user_id(args[0])
            reason = " ".join(args[1:]).strip() or "No reason provided"
            self.store.add_warning(user_id, actor_id, reason)
            return (
                f"⚠️ Warning recorded for {label} (ID: {user_id}). "
                "This is a moderation log only."
            )

        if command == "warnings":
            if not args:
                return "Usage: !warnings <@username|user_id>"
            user_id, label = self._resolve_user_id(args[0])
            rows = self.store.warnings(user_id)
            if not rows:
                return f"No warnings recorded for {label}."
            lines = [
                f"{index}. {row['reason']} (by ID {row['actor_id']})"
                for index, row in enumerate(rows[:15], 1)
            ]
            return f"Warning history for {label}:\n" + "\n".join(lines)

        if command == "filter-add":
            phrase = " ".join(args).strip()
            if not phrase:
                return "Usage: !filter-add <phrase>"
            return (
                f"Added filter: {phrase}"
                if self.store.add_filter(phrase)
                else "That filter already exists."
            )

        if command == "filter-remove":
            phrase = " ".join(args).strip()
            if not phrase:
                return "Usage: !filter-remove <phrase>"
            return (
                "Filter removed."
                if self.store.remove_filter(phrase)
                else "Filter not found."
            )

        if command == "filter-list":
            phrases = self.store.filters()
            return "Filters: " + (", ".join(phrases[:50]) if phrases else "none")

        if command == "filter-check":
            phrase_text = " ".join(args).strip()
            if not phrase_text:
                return "Usage: !filter-check <text>"
            matches = self.store.matching_filters(phrase_text)
            return (
                "Matched filters: " + ", ".join(matches)
                if matches
                else "No filters matched."
            )

        if command == "admins":
            return "Admins: " + ", ".join(self.store.admins())

        if command in {"admin-add", "admin-remove"}:
            if actor_id != self.config.owner_id:
                return "Only the bot owner can add or remove admins."
            if not args:
                return f"Usage: !{command} <@username|user_id>"

            user_id, label = self._resolve_user_id(args[0])
            if command == "admin-add":
                changed = self.store.add_admin(user_id, actor_id)
                return (
                    f"Added {label} as an admin."
                    if changed
                    else "That user is already an admin or is the owner."
                )

            changed = self.store.remove_admin(user_id)
            return (
                f"Removed {label} from admins."
                if changed
                else "That user was not an admin or is the owner."
            )

        if command == "say":
            message_text = " ".join(args).strip()
            if not message_text:
                return "Usage: !say <message>"
            return message_text[:900]

        if command == "react":
            emoji = " ".join(args).strip()
            if not emoji:
                return "Usage: !react <emoji>"
            message_id = getattr(source_message, "id", None)
            if not message_id:
                return "Could not identify the message to react to."
            if not hasattr(self.client, "direct_send_reaction"):
                return "Reaction is not supported by the installed instagrapi version."
            self.client.direct_send_reaction(
                int(self.target_thread_id),
                str(message_id),
                emoji,
            )
            return None

        return f"Unknown command: {command}. Use !help."


def run_bot() -> None:
    try:
        from instagrapi import Client
    except ImportError as exc:
        raise SystemExit(
            "instagrapi is not installed. Install it with: pip install instagrapi"
        ) from exc

    config = Config.from_env()
    config.validate()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    client = Client()
    LOG.info("Logging in with the configured Instagram session cookie.")
    client.login_by_sessionid(config.session_id)

    store = Store(
        config.database_path,
        config.owner_id,
        config.admin_ids,
    )
    bot = InstagramGroupBot(client, config, store)
    bot.resolve_target_group()

    LOG.info(
        "Listening for messages in group %r (thread ID %s).",
        bot.target_title,
        bot.target_thread_id,
    )

    while True:
        if not bot._message_poll_lock.acquire(blocking=False):
            time.sleep(config.poll_interval)
            continue

        try:
            thread = client.direct_thread(
                int(bot.target_thread_id),
                amount=30,
            )
            messages = list(getattr(thread, "messages", []) or [])
            # Process oldest first so replies follow the conversation order.
            for message in reversed(messages):
                try:
                    bot.process_message(message)
                except Exception:
                    LOG.exception("Failed while processing a Direct message.")
        except KeyboardInterrupt:
            LOG.info("Shutdown requested.")
            break
        except Exception:
            LOG.exception("Message polling failed; will retry.")
        finally:
            bot._message_poll_lock.release()

        time.sleep(config.poll_interval)


if __name__ == "__main__":
    run_bot()
