# Instagram GC Command Bot (single-group / admin-only)

A Render Background Worker that listens for Direct message sync events and processes commands from **one configured Instagram group chat**. Every command is restricted to the owner and the administrator IDs stored in the bot database.

> **Important:** This uses `instagrapi` and Instagram's private, undocumented endpoints. It is unofficial, can stop working when Instagram changes its API, and may trigger login challenges or account restrictions. Use an account you control, understand the risk, and do not use it to spam or harass people. A browser `sessionid` is credential-equivalent. Never share it in chat, screenshots, GitHub, or logs.
>
> The official Instagram Messaging API does not support group conversations. This project therefore uses an unofficial integration. The library's own realtime MQTT support is explicitly experimental. See the references at the end.

## What this build does

- Authenticates using `IG_SESSION_ID` from an environment variable.
- Resolves and listens only to `TARGET_GROUP_ID` (accepts the thread ID or thread PK printed by `discover_groups.py`).
- Checks the message's actual Instagram sender ID before running **any** command.
- Uses `OWNER_ID` as the owner; `ADMIN_IDS` are seeded into the database on first startup. The owner can add/remove admins later with commands.
- Ignores the bot account's own messages and deduplicates message IDs.
- Stores warning history, filters, admins, and processed-message IDs in SQLite on the Render persistent disk.
- Uses realtime Direct message sync (MQTT) rather than constantly polling the inbox.

### Implemented commands

All commands are admin-only, including `!help` and `!ping`.

| Command | Result |
|---|---|
| `!help` | Shows commands |
| `!ping` | Replies with Pong |
| `!status` | Shows listener and stored counts |
| `!groupinfo` | Shows the selected group's basic info |
| `!members` | Lists members returned by Instagram (up to 30) |
| `!warn @username reason` | Stores a warning record; does not restrict the user |
| `!warnings @username` | Shows stored warning history |
| `!filter-add phrase` | Adds a phrase to the word filter |
| `!filter-remove phrase` | Removes a phrase |
| `!filter-list` | Lists filters |
| `!filter-check text` | Checks text against configured filters |
| `!admins` | Lists authorised admin IDs |
| `!admin-add @username` | Owner-only: adds an admin |
| `!admin-remove @username` | Owner-only: removes an admin |
| `!say message` | Sends a bot message to the group |
| `!react ❤️` | Reacts to the command message |

Use quotes for multi-word text if needed, e.g. `!warn @someone "repeated spam"`.

### Automatic filter alerts

Set `AUTO_FILTER_ALERTS=true` to scan ordinary group messages against the saved phrases. A match is logged and the bot posts an alert (with a 30-second per-user cooldown). It **cannot delete another member's message**.

### Not implemented (not fake-working)

`!kick`, `!ban`, `!mute`, `!tagall`, and delete-other-member-message are deliberately not advertised as working. The current library exposes group thread reads/sends and some thread actions, but not a verified member-removal or member-ban operation in its documented Direct API. A thread mute only mutes the conversation for the logged-in account, not a member. The bot replies with an explicit unsupported message instead of lying that it did something.

## 1. Get the group ID (run locally)

1. Install Python 3.11 or newer.
2. Download/extract this project.
3. Open a terminal in this folder and install dependencies:

   ```bash
   python -m venv .venv
   # Windows: .venv\\Scripts\\activate
   # macOS/Linux: source .venv/bin/activate
   pip install -r requirements.txt
   ```

4. Copy `.env.example` to `.env`, then set `IG_SESSION_ID` locally. Do not commit `.env`. The script loads it automatically.
5. Run:

   ```bash
   python discover_groups.py
   ```

6. Find your target group in the output and copy its `thread_id` or `thread_pk`.

`discover_groups.py` only displays group titles and IDs. It never prints the session cookie.

## 2. Push to GitHub

Create a **private** GitHub repository and upload the contents of this folder. Do not upload a real `.env`, session file, or database. The `.gitignore` excludes these by default.

## 3. Deploy to Render

1. Open Render and choose **New → Blueprint**.
2. Connect the private GitHub repository containing `render.yaml`.
3. Create the service. It is configured as a **Background Worker**, not a free sleeping web service.
4. In the service's Environment page, set:
   - `IG_SESSION_ID`: the value of the Instagram `sessionid` cookie only, not the full Cookie header.
   - `TARGET_GROUP_ID`: the target group's numeric `thread_id` or `thread_pk`.
   - `OWNER_ID`: your numeric Instagram user ID.
   - `ADMIN_IDS`: optional comma-separated numeric IDs for initial admins.
5. Save and deploy. Check the Render logs for `Realtime Direct listener connected`.

The Blueprint uses a paid Starter Background Worker and a 1 GB persistent disk. Render does not offer a free Background Worker. The persistent disk is required to retain warnings/admins/filters across restarts. Check Render's current pricing before deploying.

## 4. First live test

1. Make sure the Instagram account represented by `IG_SESSION_ID` is already a member of the target group.
2. In the target group, send `!ping` from the owner account.
3. Confirm the bot replies `Pong`.
4. Send `!ping` from a non-admin account; the bot should ignore it.
5. Test `!warn @username test warning`, then `!warnings @username`.

If no reply appears, check Render logs first. Possible causes include an expired/rejected session, an account challenge, the group not being in the latest inbox results, an incorrect group ID, or Instagram changing its private realtime transport.

## Security notes

- Do not send your session ID to me or anyone else.
- If it has been exposed, log out that Instagram session / revoke it from Instagram's login activity and create a fresh one.
- Use Render's Environment page for secrets. Never put secrets in a GitHub file.
- `OWNER_ID` and all admin IDs must be numeric Instagram user IDs, not usernames.
- Only the configured target group is processed. Messages from other threads are ignored.

## References

- Instagrapi Direct API guide: https://subzeroid.github.io/instagrapi/usage-guide/direct/
- Instagrapi Realtime MQTT guide: https://subzeroid.github.io/instagrapi/usage-guide/realtime/
- Instagrapi session login notes: https://subzeroid.github.io/instagrapi/usage-guide/interactions/
- Meta Instagram Messaging API limitations (group messaging not supported): https://developers.facebook.com/docs/messenger-platform/instagram/
- Render Background Workers: https://render.com/docs/background-workers
- Render persistent disks: https://render.com/docs/disks
