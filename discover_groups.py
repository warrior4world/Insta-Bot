"""Print recent Instagram Direct threads so you can find the target group's ID.
Run locally; it never prints the IG_SESSION_ID or other cookies.
"""
import os
import sys


def main() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    session_id = os.getenv("IG_SESSION_ID", "").strip()
    if len(session_id) < 30:
        raise SystemExit("Set IG_SESSION_ID in your local environment first. Do not paste it into chat or commit it.")

    try:
        from instagrapi import Client
    except ImportError:
        raise SystemExit("Install dependencies first: pip install -r requirements.txt")

    client = Client()
    try:
        if not client.login_by_sessionid(session_id):
            raise RuntimeError("Instagram rejected the sessionid")
        print(f"Authenticated Instagram user ID (set this as OWNER_ID): {client.user_id}")
        threads = client.direct_threads(amount=100)
    except Exception as exc:
        raise SystemExit(f"Could not load Instagram Direct threads ({type(exc).__name__}).") from exc

    print("Recent group chats (use either thread_id or thread_pk as TARGET_GROUP_ID):")
    found = False
    for thread in threads:
        if not bool(getattr(thread, "is_group", False)):
            continue
        found = True
        title = str(getattr(thread, "thread_title", "") or "(untitled group)")
        print(f"Group: {title}\n  thread_id: {getattr(thread, 'id', '')}\n  thread_pk: {getattr(thread, 'pk', '')}")
    if not found:
        print("No group chats were returned in the latest inbox page.")


if __name__ == "__main__":
    main()
