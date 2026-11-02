import base64
import hashlib
import json
import os
import time

import requests
import yaml
from nostr.event import Event, EventKind
from nostr.key import PrivateKey
from websockets.sync.client import connect


CONFIG_FILE = os.path.expanduser("~/.littlebitstudios/bluenostr/config.yaml")


def get_config() -> dict:
    if os.environ.get("BLUENOSTR_USE_ENV") == "1":
        relays = os.environ.get("BLUENOSTR_RELAYS", "")
        return {
            "nostr-sec-key": os.environ.get("BLUENOSTR_NSEC_KEY"),
            "bsky-subject": os.environ.get("BLUENOSTR_BSKY_SUBJECT"),
            "nostr-relays": [
                relay.strip() for relay in relays.split(",") if relay.strip()
            ],
            "bsky-stream-endpoint": os.environ.get("BLUENOSTR_JETSTREAM_ENDPOINT"),
            "blossom-server": os.environ.get("BLUENOSTR_BLOSSOM_SERVER"),
            "no-ref": os.environ.get("BLUENOSTR_NO_REF", "").lower()
            in {"1", "true", "yes", "on"},
        }
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as config_file:
            return yaml.safe_load(config_file) or {}
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, "x"):
        pass
    return {}


def upload_image_to_blossom(
    image_data: bytes,
    mime_type: str,
    nostr_account: PrivateKey,
    server_url: str = "https://blossom.primal.net",
) -> str | None:
    file_hash = hashlib.sha256(image_data).hexdigest()
    auth_event = Event(
        public_key=nostr_account.public_key.hex(),
        content="Upload image",
        created_at=int(time.time()),
        kind=24242,
        tags=[
            ["t", "upload"],
            ["x", file_hash],
            ["expiration", str(int(time.time()) + 60)],
        ],
    )
    nostr_account.sign_event(auth_event)

    auth_header = (
        "Nostr "
        + base64.urlsafe_b64encode(
            json.dumps(
                {
                    "id": auth_event.id,
                    "pubkey": auth_event.public_key,
                    "created_at": auth_event.created_at,
                    "kind": auth_event.kind,
                    "tags": auth_event.tags,
                    "content": auth_event.content,
                    "sig": auth_event.signature,
                }
            ).encode()
        ).decode()
    )

    try:
        response = requests.put(
            f"{server_url}/upload",
            headers={"Authorization": auth_header, "Content-Type": mime_type},
            data=image_data,
            timeout=30,
        )
        response.raise_for_status()
        result = response.json()
        return result.get("url") or f"{server_url}/{file_hash}"
    except Exception as error:
        print(f"Blossom upload failed: {error}")
        return None


def download_and_rehost_image(
    img_url: str, nostr_account: PrivateKey, blossom_server: str
) -> str:
    try:
        response = requests.get(img_url, timeout=15)
        response.raise_for_status()
        mime_type = (
            response.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
        )
        new_url = upload_image_to_blossom(
            response.content, mime_type, nostr_account, blossom_server
        )
        if new_url:
            print(f"  Re-hosted image: {img_url[:50]}... -> {new_url}")
            return new_url
    except Exception as error:
        print(f"  Image re-host failed ({error}), using original URL.")
    return img_url


def publish_to_nostr(event: Event, relays: list[str]) -> None:
    event_json = event.to_message()
    for relay_url in relays:
        try:
            with connect(relay_url) as websocket:
                print(f"  Publishing to {relay_url}...")
                websocket.send(event_json)
                start = time.time()
                while time.time() - start < 5:
                    try:
                        response = websocket.recv(timeout=2)
                        if response:
                            print(f"  Relay response: {response}")
                            response_data = json.loads(response)
                            if response_data[0] in ("OK", "NOTICE"):
                                break
                    except Exception:
                        continue
        except Exception as error:
            print(f"  Failed to publish to {relay_url}: {error}")


def create_reply_event(
    content: str,
    parent_event: Event,
    nostr_account: PrivateKey,
    created_at: int,
) -> Event:
    reply_event = Event(
        public_key=nostr_account.public_key.hex(),
        content=content,
        created_at=created_at,
        kind=EventKind.TEXT_NOTE,
        tags=[
            ["e", parent_event.id, "", "root"],
            ["e", parent_event.id, "", "reply"],
            ["p", parent_event.public_key],
        ],
    )
    nostr_account.sign_event(reply_event)
    return reply_event


def build_nostr_content(
    record: dict,
    nostr_account: PrivateKey,
    blossom_server: str,
) -> str:
    did = record.get("__did__", "")
    content = record.get("text", "")

    links = [
        feature["uri"]
        for facet in record.get("facets", [])
        for feature in facet.get("features", [])
        if feature.get("$type") == "app.bsky.richtext.facet#link"
    ]
    if links:
        content += "\n\nLinks: " + " ".join(links)

    embed = record.get("embed", {})
    if embed:
        embed_type = embed.get("$type", "")

        if embed_type == "app.bsky.embed.images":
            content += "\n"
            for image in embed.get("images", []):
                ref_link = image["image"]["ref"]["$link"]
                image_url = (
                    f"https://cdn.bsky.app/img/feed_fullsize/plain/{did}/{ref_link}@jpeg"
                )
                content += "\n" + download_and_rehost_image(
                    image_url, nostr_account, blossom_server
                )

        elif embed_type == "app.bsky.embed.record":
            quoted_uri = embed["record"]["uri"]
            web_link = quoted_uri.replace(
                "at://", "https://bsky.app/profile/"
            ).replace("app.bsky.feed.post/", "post/")
            content += f"\n\nQuoted post: {web_link}"

        elif embed_type == "app.bsky.embed.external":
            external_uri = embed.get("external", {}).get("uri")
            if external_uri:
                content += f"\n\nLink Preview: {external_uri}"

        elif embed_type == "app.bsky.embed.recordWithMedia":
            media = embed.get("media", {})
            if media.get("$type") == "app.bsky.embed.images":
                content += "\n"
                for image in media.get("images", []):
                    ref_link = image["image"]["ref"]["$link"]
                    image_url = (
                        f"https://cdn.bsky.app/img/feed_fullsize/plain/{did}/{ref_link}@jpeg"
                    )
                    content += "\n" + download_and_rehost_image(
                        image_url, nostr_account, blossom_server
                    )
            quoted_uri = embed.get("record", {}).get("record", {}).get("uri")
            if quoted_uri:
                web_link = quoted_uri.replace(
                    "at://", "https://bsky.app/profile/"
                ).replace("app.bsky.feed.post/", "post/")
                content += f"\n\nQuoted post: {web_link}"

        else:
            content += f"\n(Unsupported embed type: {embed_type})"

    return content


def get_mention_links(record: dict) -> list[str]:
    return [
        f"https://bsky.app/profile/{feature['did']}"
        for facet in record.get("facets", [])
        for feature in facet.get("features", [])
        if feature.get("$type") == "app.bsky.richtext.facet#mention"
    ]
