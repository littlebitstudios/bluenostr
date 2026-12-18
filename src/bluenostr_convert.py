#!/usr/bin/env python3
"""
bluenostr-convert — Fetch Bluesky post(s) and publish them as Nostr kind 1
(text note) events.

Usage:
    # Single post
    bluenostr-convert https://bsky.app/profile/<actor>/post/<rkey>

    # Recent posts from a profile (default: 1 most recent)
    bluenostr-convert https://bsky.app/profile/<actor> --limit 10

    # Posts since a date/time or relative window
    bluenostr-convert https://bsky.app/profile/<actor> --since 2026-01-01
    bluenostr-convert https://bsky.app/profile/<actor> --since 7d

    # All posts (optionally bounded by --since)
    bluenostr-convert https://bsky.app/profile/<actor> --all

Config is read from the same YAML file / env vars as the main bluenostr tool.
"""

import argparse
import json
import re
import sys
import datetime
from urllib.parse import unquote, urlsplit

import requests
from pynostr.event import Event, EventKind
from pynostr.key import PrivateKey

def _parse_created_at(value: str | None) -> datetime.datetime:
    """Parse a Bluesky createdAt timestamp to an aware UTC datetime."""
    if not value:
        return datetime.datetime.now(datetime.timezone.utc)
    # Bluesky uses ISO8601 with Z suffix.
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)

from bluenostr_common import (
    CONFIG_FILE,
    build_nostr_content,
    create_reply_event,
    get_config,
    get_mention_links,
    publish_to_nostr,
)


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------

_POST_PATH_RE = re.compile(
    r"/profile/(?P<actor>[^/]+)/post/(?P<rkey>[A-Za-z0-9]+)/?"
)
_PROFILE_PATH_RE = re.compile(r"/profile/(?P<actor>[^/]+)/?")


def parse_bsky_url(url: str) -> tuple[str, str | None]:
    """
    Parse a Bluesky URL.

    Returns (actor, rkey) for a post URL, or (actor, None) for a profile URL.
    """
    parsed_url = urlsplit(url.strip())
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise ValueError(
            f"Not a valid Bluesky URL: {url!r}\n"
            "Expected format: https://<domain>/profile/<actor> or https://<domain>/profile/<actor>/post/<rkey>"
        )

    post_match = _POST_PATH_RE.fullmatch(parsed_url.path)
    if post_match:
        return unquote(post_match.group("actor")), unquote(post_match.group("rkey"))

    profile_match = _PROFILE_PATH_RE.fullmatch(parsed_url.path)
    if profile_match:
        return unquote(profile_match.group("actor")), None

    raise ValueError(
        f"URL does not contain a supported Bluesky path: {url!r}\n"
        "Expected format: https://<domain>/profile/<actor> or https://<domain>/profile/<actor>/post/<rkey>"
    )


# ---------------------------------------------------------------------------
# Bluesky AppView fetch
# ---------------------------------------------------------------------------


def resolve_profile(actor: str) -> dict:
    """Resolve an actor handle/DID to a profile dict containing at least 'did'."""
    profile_resp = requests.get(
        "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile",
        params={"actor": actor},
        timeout=15,
    )
    profile_resp.raise_for_status()
    return profile_resp.json()


def fetch_bsky_post(actor: str, rkey: str) -> dict:
    """
    Fetch a single post record from the Bluesky public AppView.
    Returns the raw ATProto record dict, plus synthetic metadata keys.
    """
    profile = resolve_profile(actor)
    did = profile["did"]

    # Fetch the post thread so we get the full record
    at_uri = f"at://{did}/app.bsky.feed.post/{rkey}"
    thread_resp = requests.get(
        "https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread",
        params={"uri": at_uri, "depth": 0, "parentHeight": 0},
        timeout=15,
    )
    thread_resp.raise_for_status()
    thread_data = thread_resp.json()

    post_view = thread_data["thread"]["post"]
    record = post_view["record"]  # the raw ATProto record
    record["__did__"] = did  # stash DID for image URL construction
    record["__rkey__"] = rkey
    record["__embed_view__"] = post_view.get("embed", {})
    return record


def _record_from_feed_post(post_view: dict) -> dict | None:
    """Convert a getAuthorFeed post view into a record dict for publishing."""
    record = post_view.get("record")
    if not isinstance(record, dict):
        return None
    # Only handle normal posts.
    if record.get("$type") not in (None, "app.bsky.feed.post"):
        return None

    uri = post_view.get("uri", "")
    # at://did/app.bsky.feed.post/<rkey>
    rkey = uri.rsplit("/", 1)[-1] if "/" in uri else ""
    author = post_view.get("author", {})
    did = author.get("did") or post_view.get("did") or ""
    if not (did and rkey):
        return None

    out = dict(record)
    out["__did__"] = did
    out["__rkey__"] = rkey
    out["__embed_view__"] = post_view.get("embed", {})
    out["__reason__"] = None
    return out


def fetch_author_posts(
    actor: str,
    limit: int | None = None,
    since: datetime.datetime | None = None,
    include_replies: bool = False,
    include_reposts: bool = False,
) -> list[dict]:
    """
    Fetch posts from an author's feed via getAuthorFeed.

    Returns records in chronological order (oldest first) so they can be
    published in natural order. Respects `limit` (max posts) and `since`
    (only posts with createdAt >= since). Pagination continues until the
    requested constraints are satisfied or the feed is exhausted.
    """
    profile = resolve_profile(actor)
    did = profile["did"]

    # getAuthorFeed supports filter values like posts_no_replies, posts_with_replies,
    # posts_with_media, posts_and_author_threads, posts_with_video.
    # We default to posts_no_replies to avoid reply noise; reposts are filtered locally.
    feed_filter = "posts_with_replies" if include_replies else "posts_no_replies"

    collected: list[dict] = []
    cursor: str | None = None
    # We fetch pages newest->oldest; stop early when we've gone past `since`.
    reached_before_since = False

    while True:
        params: dict[str, str | int] = {
            "actor": did,
            "filter": feed_filter,
            "limit": 100,
        }
        if cursor:
            params["cursor"] = cursor

        resp = requests.get(
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed",
            params=params,
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("feed", [])
        if not items:
            break

        for item in items:
            reason = item.get("reason")
            is_repost = isinstance(reason, dict) and reason.get("$type") == "app.bsky.feed.defs#reasonRepost"
            if is_repost and not include_reposts:
                continue

            post_view = item.get("post")
            if not isinstance(post_view, dict):
                continue
            record = _record_from_feed_post(post_view)
            if not record:
                continue

            # Skip replies unless requested (extra guard beyond filter).
            if not include_replies and record.get("reply"):
                continue

            created = _parse_created_at(record.get("createdAt"))
            if since and created < since:
                reached_before_since = True
                continue

            collected.append(record)
            if limit and len(collected) >= limit:
                # We have enough newest matching posts.
                collected = collected[:limit]
                reached_before_since = True
                break

        if reached_before_since:
            break

        cursor = data.get("cursor")
        if not cursor:
            break

    # API returns newest first; publish oldest first.
    collected.reverse()
    return collected


def _parse_since(value: str) -> datetime.datetime:
    """
    Parse a --since value.

    Accepts ISO 8601 (YYYY-MM-DD or full datetime) or a relative duration like
    7d, 24h, 30m, 2w. Returns an aware UTC datetime.
    """
    raw = value.strip()
    rel = re.fullmatch(r"(?P<num>\d+)(?P<unit>[smhdw])", raw, re.IGNORECASE)
    if rel:
        num = int(rel.group("num"))
        unit = rel.group("unit").lower()
        seconds = num * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)

    # ISO date or datetime
    try:
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            f"Invalid --since value {value!r}. Use ISO date/time (e.g. 2026-01-01, 2026-01-01T12:00:00Z) "
            "or a relative duration (e.g. 7d, 24h, 30m, 2w)."
        ) from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _publish_record(
    record: dict,
    nostr_account: PrivateKey,
    nostr_relays: list[str],
    blossom_server: str,
    *,
    dry_run: bool,
    no_ref: bool,
    no_pings: bool,
) -> bool:
    """Build and publish a single Bluesky record as a Nostr note. Returns True if published/built."""
    did = record["__did__"]
    rkey = record["__rkey__"]
    post_weblink = f"https://bsky.app/profile/{did}/post/{rkey}"
    created_time = _parse_created_at(record.get("createdAt"))

    content = build_nostr_content(record, nostr_account, blossom_server)
    if not content.strip():
        print(f"Skipping {post_weblink}: no publishable content.")
        return False

    print(f"\n--- Nostr content preview ({post_weblink}) ---\n{content}\n-----------------------------\n")

    ping_links = [] if no_pings else get_mention_links(record)

    main_event = Event(
        pubkey=nostr_account.public_key.hex(),
        content=content,
        created_at=int(created_time.timestamp()),
        kind=EventKind.TEXT_NOTE,
    )
    main_event.sign(nostr_account.hex())

    if dry_run:
        print("Dry-run mode — main event JSON (not published):")
        print(json.dumps(json.loads(main_event.to_message())[1], indent=2))
        print("")
    else:
        publish_to_nostr(main_event, nostr_relays)
        print(f"Published main note: {content[:60]}...")

    if ping_links:
        pings_event = create_reply_event(
            "Pinged Bluesky users:\n" + "\n".join(ping_links),
            main_event,
            nostr_account,
            int(created_time.timestamp()),
        )
        if dry_run:
            print("Dry-run mode — pings event JSON (not published):")
            print(json.dumps(json.loads(pings_event.to_message())[1], indent=2))
            print("")
        else:
            publish_to_nostr(pings_event, nostr_relays)
            print("Published pings reply")

    if not no_ref:
        ref_event = create_reply_event(
            "Post replicated by github.com/littlebitstudios/bluenostr from Bluesky."
            f" View original: {post_weblink}",
            main_event,
            nostr_account,
            int(created_time.timestamp()),
        )
        if dry_run:
            print("Dry-run mode — back-reference event JSON (not published):")
            print(json.dumps(json.loads(ref_event.to_message())[1], indent=2))
            print("")
        else:
            publish_to_nostr(ref_event, nostr_relays)
            print("Published back-reference reply")

    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch Bluesky post(s) and publish them as Nostr kind 1 notes. "
            "Accepts a single post URL or a profile URL (optionally with --limit/--since/--all)."
        )
    )
    parser.add_argument(
        "url",
        help=(
            "Bluesky post URL (https://bsky.app/profile/<actor>/post/<rkey>) "
            "or profile URL (https://bsky.app/profile/<actor>)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and print Nostr events without actually publishing them.",
    )
    parser.add_argument(
        "--no-ref",
        action="store_true",
        help="Skip the trailing reply that links back to the original Bluesky post.",
    )
    parser.add_argument(
        "--no-pings",
        action="store_true",
        help="Skip the reply that lists @-mentioned Bluesky profile links.",
    )
    parser.add_argument(
        "--limit",
        "--count",
        dest="limit",
        type=int,
        default=None,
        help="When given a profile URL, transfer at most this many recent posts (default: 10 unless --since/--all is used).",
    )
    parser.add_argument(
        "--since",
        type=_parse_since,
        default=None,
        help=(
            "When given a profile URL, only transfer posts created at/after this time. "
            "Accepts ISO date/time (e.g. 2026-01-01, 2026-01-01T12:00:00Z) or a relative duration (e.g. 7d, 24h, 2w)."
        ),
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="When given a profile URL, transfer all available posts (subject to --since if provided).",
    )
    parser.add_argument(
        "--include-replies",
        action="store_true",
        help="When transferring a profile feed, include reply posts (default: off).",
    )
    parser.add_argument(
        "--include-reposts",
        action="store_true",
        help="When transferring a profile feed, include reposts (default: off).",
    )
    args = parser.parse_args()

    if args.limit is not None and args.limit < 1:
        sys.exit("--limit must be >= 1")

    # --- Config --------------------------------------------------------------
    config = get_config()

    nsec_key = config.get("nostr-sec-key")
    if not nsec_key:
        sys.exit(f"No nsec key found. Add 'nostr-sec-key: nsec1...' to {CONFIG_FILE}")

    nostr_relays: list[str] = config.get("nostr-relays") or ["wss://relay.primal.net"]
    blossom_server: str = config.get("blossom-server") or "https://blossom.primal.net"

    nostr_account = PrivateKey.from_nsec(nsec_key)
    npub = nostr_account.public_key.bech32()
    print(f"Nostr account: {npub[:9]}...{npub[-5:]}")

    # --- Parse URL -----------------------------------------------------------
    try:
        actor, rkey = parse_bsky_url(args.url)
    except ValueError as e:
        sys.exit(str(e))

    # --- Fetch record(s) -----------------------------------------------------
    try:
        if rkey is not None:
            print(f"Fetching post: actor={actor!r} rkey={rkey!r}")
            records = [fetch_bsky_post(actor, rkey)]
        else:
            # Profile URL mode. A bare profile URL defaults to the 10 most recent posts.
            if args.limit is not None:
                limit = args.limit
            elif args.all or args.since is not None:
                limit = None  # no count cap; constrained by --all/--since
            else:
                limit = 10

            mode_parts = []
            if args.all:
                mode_parts.append("all")
            if limit is not None:
                mode_parts.append(f"limit={limit}")
            if args.since is not None:
                mode_parts.append(f"since={args.since.isoformat()}")
            mode_desc = ", ".join(mode_parts) or "all"
            print(f"Fetching posts for profile: actor={actor!r} ({mode_desc})")

            records = fetch_author_posts(
                actor,
                limit=limit,
                since=args.since,
                include_replies=args.include_replies,
                include_reposts=args.include_reposts,
            )
            if not records:
                sys.exit("No matching posts found for that profile/filter.")
            print(f"Found {len(records)} post(s) to transfer.")
    except requests.HTTPError as e:
        sys.exit(f"Bluesky API error: {e}")

    # --- Publish -------------------------------------------------------------
    published = 0
    for record in records:
        if _publish_record(
            record,
            nostr_account,
            nostr_relays,
            blossom_server,
            dry_run=args.dry_run,
            no_ref=args.no_ref,
            no_pings=args.no_pings,
        ):
            published += 1

    print(f"Done. {'Would publish' if args.dry_run else 'Published'} {published} post(s).")


if __name__ == "__main__":
    main()
