#!/usr/bin/env python3
"""
bluenostr-convert — Fetch a single Bluesky post by URL and publish it as a
Nostr kind 1 (text note) event.

Usage:
    bluenostr-convert https://bsky.app/profile/<actor>/post/<rkey>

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
from bluenostr_common import (
    CONFIG_FILE,
    build_nostr_content,
    create_reply_event,
    get_config,
    get_mention_links,
    publish_to_nostr,
)


# ---------------------------------------------------------------------------
# Post URL parsing
# ---------------------------------------------------------------------------

_POST_PATH_RE = re.compile(
    r"/profile/(?P<actor>[^/]+)/post/(?P<rkey>[A-Za-z0-9]+)/?"
)


def parse_bsky_url(url: str) -> tuple[str, str]:
    """Return (actor, rkey) from a Bluesky post URL on any domain."""
    parsed_url = urlsplit(url.strip())
    match = _POST_PATH_RE.fullmatch(parsed_url.path)
    if (
        parsed_url.scheme not in ("http", "https")
        or not parsed_url.netloc
        or not match
    ):
        raise ValueError(
            f"URL does not contain a Bluesky post path: {url!r}\n"
            "Expected format: https://<domain>/profile/<actor>/post/<rkey>\n"
        )
    return unquote(match.group("actor")), unquote(match.group("rkey"))


# ---------------------------------------------------------------------------
# Bluesky AppView fetch
# ---------------------------------------------------------------------------


def fetch_bsky_post(actor: str, rkey: str) -> dict:
    """
    Fetch a single post record from the Bluesky public AppView.
    Returns the raw ATProto record dict, plus a synthetic 'did' key.
    """
    # Resolve handle → DID if needed (getProfile works for both)
    profile_resp = requests.get(
        "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile",
        params={"actor": actor},
        timeout=15,
    )
    profile_resp.raise_for_status()
    profile = profile_resp.json()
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


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch a Bluesky post and publish it as a Nostr kind 1 note."
    )
    parser.add_argument(
        "url",
        help="Post URL containing /profile/<actor>/post/<rkey>, e.g. https://bsky.app/profile/alice.bsky.social/post/3abc123",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and print the Nostr event without actually publishing it.",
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
    args = parser.parse_args()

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

    print(f"Fetching post: actor={actor!r} rkey={rkey!r}")

    # --- Fetch post ----------------------------------------------------------
    try:
        record = fetch_bsky_post(actor, rkey)
    except requests.HTTPError as e:
        sys.exit(f"Bluesky API error: {e}")
        
    created_time = datetime.datetime.fromisoformat(record.get("createdAt", datetime.datetime.now().isoformat()))

    did = record["__did__"]
    post_weblink = f"https://bsky.app/profile/{did}/post/{rkey}"

    # --- Build content -------------------------------------------------------
    content = build_nostr_content(record, nostr_account, blossom_server)

    if not content.strip():
        sys.exit("Post appears to have no publishable content — aborting.")

    print(
        f"\n--- Nostr content preview ---\n{content}\n-----------------------------\n"
    )

    # --- Collect @mention links (Bluesky-side, added as a reply) -------------
    ping_links = [] if args.no_pings else get_mention_links(record)

    # --- Build main event ----------------------------------------------------
    main_event = Event(
        pubkey=nostr_account.public_key.hex(),
        content=content,
        created_at=int(created_time.timestamp()),
        kind=EventKind.TEXT_NOTE,
    )
    main_event.sign(nostr_account.hex())

    if args.dry_run:
        print("Dry-run mode — main event JSON (not published):")
        print("")
        print(json.dumps(json.loads(main_event.to_message())[1], indent=2))
        print("")
    else:
        publish_to_nostr(main_event, nostr_relays)
        print(f"Published main note: {content[:60]}...")

    # --- Optional pings reply ------------------------------------------------
    if ping_links:
        pings_event = create_reply_event(
            "Pinged Bluesky users:\n" + "\n".join(ping_links),
            main_event,
            nostr_account,
            int(created_time.timestamp()),
        )
        
        if args.dry_run:
            print("Dry-run mode — pings event JSON (not published):")
            print("")
            print(json.dumps(json.loads(pings_event.to_message())[1], indent=2))
            print("")
        else:
            publish_to_nostr(pings_event, nostr_relays)
            print(f"Published pings reply")

    # --- Optional back-reference reply ---------------------------------------
    if not args.no_ref:
        ref_event = create_reply_event(
            f"Post replicated by github.com/littlebitstudios/bluenostr from Bluesky."
            f" View original: {post_weblink}",
            main_event,
            nostr_account,
            int(created_time.timestamp()),
        )
        
        if args.dry_run:
            print("Dry-run mode — back-reference event JSON (not published):")
            print("")
            print(json.dumps(json.loads(ref_event.to_message())[1], indent=2))
            print("")
        else:
            publish_to_nostr(ref_event, nostr_relays)
            print(f"Published back-reference reply")


if __name__ == "__main__":
    main()
