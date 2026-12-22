"""Single-group Instagram command bot using instagrapi's unofficial private API.

This project is not affiliated with or endorsed by Instagram/Meta.
"""
from __future__ import annotations

import json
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

                CREATE TABLE IF NOT EXISTS banned_users (
                    user_id TEXT PRIMARY KEY,
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created REAL NOT NULL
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

    # ---- ban list helpers ----

    def add_ban(self, user_id: str, actor_id: str, reason: str) -> bool:
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT OR IGNORE INTO banned_users(user_id, actor_id, reason, created)
                VALUES (?, ?, ?, ?)
                """,
                (str(user_id), str(actor_id), reason[:500], time.time()),
            )
            return cur.rowcount > 0

    def remove_ban(self, user_id: str) -> bool:
        with self.connect() as con:
            cur = con.execute(
                "DELETE FROM banned_users WHERE user_id = ?", (str(user_id),)
            )
            return cur.rowcount > 0

    def is_banned(self, user_id: str) -> bool:
        with self.connect() as con:
            row = con.execute(
                "SELECT 1 FROM banned_users WHERE user_id = ?", (str(user_id),)
            ).fetchone()
        return row is not None

    def banned_list(self) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """
                SELECT user_id, actor_id, reason, created
                FROM banned_users
                ORDER BY created DESC
                """
            ).fetchall()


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
        self._last_mod_action: dict[str, float] = {}
        self._last_sweep: float = 0.0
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

    # ---- moderation helpers ----

    def _bot_is_group_admin(self) -> bool:
        if not self.target_thread_id:
            return False
        try:
            thread = self.client.direct_thread(
                int(self.target_thread_id), amount=1
            )
        except Exception:
            LOG.exception("Could not fetch thread for admin check")
            return False

        raw_admin_ids = getattr(thread, "admin_user_ids", None) or []
        try:
            admin_ids = {str(v) for v in raw_admin_ids}
        except TypeError:
            return False
        return self.bot_user_id in admin_ids

    def _remove_from_group(self, user_id: str) -> None:
        """Remove a member from the group thread.

        instagrapi does not expose a ``direct_thread_remove_user`` helper
        (verified against the current upstream docs/source), so we call the
        underlying private endpoint directly. Instagram expects ``user_ids``
        as a JSON-encoded array in the form body.
        """
        thread_id = int(self.target_thread_id)
        payload = json.dumps([int(user_id)])
        self.client.private_request(
            f"direct_v2/threads/{thread_id}/remove_users/",
            data={"user_ids": payload},
        )

    def _sweep_banned_members(self) -> None:
        """Remove any banned user still present in the group."""
        if not self.target_thread_id:
            return
        thread = self.client.direct_thread(int(self.target_thread_id), amount=1)
        for user in (getattr(thread, "users", []) or []):
            uid = str(getattr(user, "pk", ""))
            if uid and uid != self.bot_user_id and self.store.is_banned(uid):
                try:
                    self._remove_from_group(uid)
                    self.store.log_event(
                        self.bot_user_id, "auto-kick-banned", uid
                    )
                    LOG.info("Auto-removed banned user %s", uid)
                except Exception:
                    LOG.exception("Auto-kick failed for %s", uid)

    def maybe_sweep(self) -> None:
        """Sweep banned users at most once per minute. Safe to call often."""
        if not self.target_thread_id:
            return
        now = time.time()
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        try:
            self._sweep_banned_members()
        except Exception:
            LOG.exception("Banned-user sweep failed")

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

        # Opportunistic banned-user sweep (throttled internally).
        self.maybe_sweep()

        # Banned users are ignored entirely; the sweep will remove them.
        if self.store.is_banned(actor_id):
            LOG.info("Ignoring message from banned user %s", actor_id)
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
                "!kick <@username|user_id> [reason]\n"
                "!ban <@username|user_id> [reason]\n"
                "!unban <@username|user_id>\n"
                "!banlist\n"
                "!filter-add <phrase> | !filter-remove <phrase>\n"
                "!filter-list | !filter-check <text>\n"
                "!admin-add <@username|user_id>\n"
                "!admin-remove <@username|user_id> | !admins\n"
                "!say <message> | !react <emoji>\n"
                "Not available: !mute, !tagall."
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
            reason = " ".join(args[1:]) or "no reason given"
            self.store.add_warning(user_id, actor_id, reason)
            return f"⚠️ Warned {label}. Reason: {reason}"

        if command == "warnings":
            if not args:
                return "Usage: !warnings <@username|user_id>"
            user_id, label = self._resolve_user_id(args[0])
            rows = self.store.warnings(user_id)
            if not rows:
                return f"{label} has no warnings."
            lines = []
            for row in rows:
                ts = time.strftime(
                    "%Y-%m-%d %H:%M UTC", time.gmtime(row["created"])
                )
                lines.append(
                    f"• {ts} — {row['reason']} (by {row['actor_id']})"
                )
            return f"Warnings for {label} ({len(rows)}):\n" + "\n".join(lines)

        if command == "filter-add":
            if not args:
                return "Usage: !filter-add <phrase>"
            phrase = " ".join(args)
            return (
                f"Added filter: {phrase!r}"
                if self.store.add_filter(phrase)
                else f"Filter already exists: {phrase!r}"
            )

        if command == "filter-remove":
            if not args:
                return "Usage: !filter-remove <phrase>"
            phrase = " ".join(args)
            return (
                f"Removed filter: {phrase!r}"
                if self.store.remove_filter(phrase)
                else f"Filter not found: {phrase!r}"
            )

        if command == "filter-list":
            filters = self.store.filters()
            if not filters:
                return "No filters configured."
            return "Filters:\n" + "\n".join(f"• {f}" for f in filters)

        if command == "filter-check":
            if not args:
                return "Usage: !filter-check <text>"
            matches = self.store.matching_filters(" ".join(args))
            if not matches:
                return "No filters matched."
            return "Matched: " + ", ".join(repr(m) for m in matches)

        if command == "admin-add":
            if not args:
                return "Usage: !admin-add <@username|user_id>"
            user_id, label = self._resolve_user_id(args[0])
            if self.store.add_admin(user_id, actor_id):
                return f"Added admin: {label}"
            return f"{label} is already an admin."

        if command == "admin-remove":
            if not args:
                return "Usage: !admin-remove <@username|user_id>"
            user_id, label = self._resolve_user_id(args[0])
            if self.store.remove_admin(user_id):
                return f"Removed admin: {label}"
            return f"{label} is not a removable admin."

        if command == "admins":
            admins = self.store.admins()
            return "Admins:\n" + "\n".join(f"• {a}" for a in admins)

        if command == "say":
            if not args:
                return "Usage: !say <message>"
            return " ".join(args)

        if command == "react":
            if not args:
                return "Usage: !react <emoji>"
            emoji = args[0]
            msg_id = str(getattr(source_message, "id", "") or "")
            if not msg_id or not self.target_thread_id:
                return "Can't determine message to react to."
            try:
                self.client.direct_send_reaction(
                    int(self.target_thread_id),
                    int(msg_id),
                    emoji,
                )
                return None
            except Exception as exc:
                return f"Could not react: {type(exc).__name__}"

        if command in {"kick", "ban"}:
            if not args:
                return f"Usage: !{command} <@username|user_id> [reason]"
            user_id, label = self._resolve_user_id(args[0])
            reason = " ".join(args[1:]) or "no reason given"

            if user_id == self.bot_user_id:
                return "I can't remove myself."
            if self.store.is_admin(user_id):
                return (
                    "I won't remove a bot admin. Remove their admin status first."
                )

            # Rate-limit moderation actions to avoid Instagram abuse flags.
            now = time.time()
            if now - self._last_mod_action.get(actor_id, 0) < 3:
                return "Slow down — try again in a moment."
            self._last_mod_action[actor_id] = now

            if not self.target_thread_id:
                return "Target group has not been resolved."
            if not self._bot_is_group_admin():
                return "I need to be a group admin to remove members."

            try:
                self._remove_from_group(user_id)
            except Exception as exc:
                self.store.log_event(actor_id, command, f"failed {label}")
                LOG.exception("remove_from_group failed for %s", user_id)
                return (
                    f"Could not remove {label}: "
                    f"{type(exc).__name__}: {exc}"
                )

            if command == "ban":
                self.store.add_ban(user_id, actor_id, reason)

            self.store.log_event(
                actor_id, command, f"{label} ({user_id}) {reason}"
            )
            verb = "Banned and removed" if command == "ban" else "Removed"
            return f"{verb} {label}. Reason: {reason}"

        if command == "unban":
            if not args:
                return "Usage: !unban <@username|user_id>"
            user_id, label = self._resolve_user_id(args[0])
            if self.store.remove_ban(user_id):
                return f"Removed ban for {label}."
            return f"{label} was not in the ban list."

        if command == "banlist":
            rows = self.store.banned_list()
            if not rows:
                return "Ban list is empty."
            lines = []
            for row in rows[:20]:
                ts = time.strftime(
                    "%Y-%m-%d %H:%M UTC", time.gmtime(row["created"])
                )
                lines.append(
                    f"• {row['user_id']} — {row['reason']} ({ts})"
                )
            extra = (
                f"\n…and {len(rows) - 20} more."
                if len(rows) > 20
                else ""
            )
            return "Banned users:\n" + "\n".join(lines) + extra

        return f"Unknown command: {command}. Use !help."


# ← NEW: tiny HTTP server so Render's free Web Service stays alive when an
# external pinger (UptimeRobot / cron-job.org) hits the URL every 5 min.
def _start_health_server(port: int) -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer

    started_at = time.time()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib signature
            body = f"ok uptime={int(time.time() - started_at)}s\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return  # silence pinger access-log spam

    server = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(
        target=server.serve_forever, name="health-http", daemon=True
    ).start()
    LOG.info("Health server listening on 0.0.0.0:%s", port)


def run_bot() -> None:
    """Bootstrap client, store, bot, then poll until interrupted."""
    from instagrapi import Client

    config = Config.from_env()
    config.validate()
    store = Store(config.database_path, config.owner_id, config.admin_ids)

    # ← NEW: bind Render's injected PORT before the slow Instagram login so the
    # platform health check passes immediately during startup.
    _start_health_server(int(os.getenv("PORT", "8000")))

    client = Client()

    # ← NEW: persist device settings next to the DB so Render restarts look
    # like the same device to Instagram instead of a fresh login each time.
    settings_file = Path(config.database_path).parent / "ig_settings.json"
    if settings_file.exists():
        try:
            client.load_settings(settings_file)
            LOG.info("Loaded saved device settings from %s", settings_file)
        except Exception:
            LOG.exception("Could not load saved settings; fresh device")

    client.login_by_sessionid(config.session_id)

    try:
        client.dump_settings(settings_file)
    except Exception:
        LOG.exception("Could not persist client settings")

    bot = InstagramGroupBot(client, config, store)
    bot.resolve_target_group()

    LOG.info(
        "Watching group %r (thread=%s) as user %s (poll every %.1fs)",
        bot.target_title,
        bot.target_thread_id,
        bot.bot_user_id,
        config.poll_interval,
    )

    while True:
        try:
            bot.maybe_sweep()
            messages = client.direct_messages(
                int(bot.target_thread_id), amount=20
            )
            # Oldest first so replies appear in natural order; dedup handles repeats.
            for message in reversed(messages):
                bot.process_message(message)
        except KeyboardInterrupt:
            raise
        except Exception:
            LOG.exception("Poll iteration failed; retrying")
        time.sleep(config.poll_interval)
