import base64
import hashlib
import json
import os
import time
from urllib.parse import quote, unquote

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


def upload_media_to_blossom(
    media_data: bytes,
    mime_type: str,
    nostr_account: PrivateKey,
    server_url: str = "https://blossom.primal.net",
) -> str | None:
    file_hash = hashlib.sha256(media_data).hexdigest()
    auth_event = Event(
        public_key=nostr_account.public_key.hex(),
        content="Upload media",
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
            data=media_data,
            timeout=30,
        )
        response.raise_for_status()
        result = response.json()
        return result.get("url") or f"{server_url}/{file_hash}"
    except Exception as error:
        print(f"Blossom upload failed: {error}")
        return None


def upload_image_to_blossom(
    image_data: bytes,
    mime_type: str,
    nostr_account: PrivateKey,
    server_url: str = "https://blossom.primal.net",
) -> str | None:
    return upload_media_to_blossom(image_data, mime_type, nostr_account, server_url)


def download_and_rehost_image(
    img_url: str, nostr_account: PrivateKey, blossom_server: str
) -> str:
    try:
        response = requests.get(img_url, timeout=15)
        response.raise_for_status()
        mime_type = (
            response.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
        )
        new_url = upload_media_to_blossom(
            response.content, mime_type, nostr_account, blossom_server
        )
        if new_url:
            print(f"  Re-hosted image: {img_url[:50]}... -> {new_url}")
            return new_url
    except Exception as error:
        print(f"  Image re-host failed ({error}), using original URL.")
    return img_url


def resolve_pds_endpoint(did: str) -> str:
    if did.startswith("did:plc:"):
        did_document_url = f"https://plc.directory/{did}"
    elif did.startswith("did:web:"):
        identifier = did.removeprefix("did:web:")
        segments = identifier.split(":")
        hostname = unquote(segments[0])
        path = "/".join(quote(segment, safe="") for segment in segments[1:])
        if path:
            did_document_url = f"https://{hostname}/{path}/did.json"
        else:
            did_document_url = f"https://{hostname}/.well-known/did.json"
    else:
        raise ValueError(f"Unsupported DID method for PDS resolution: {did}")

    response = requests.get(did_document_url, timeout=15)
    response.raise_for_status()
    did_document = response.json()
    for service in did_document.get("service", []):
        service_id = service.get("id", "")
        if (
            service.get("type") == "AtprotoPersonalDataServer"
            and service_id.endswith("#atproto_pds")
        ):
            endpoint = service.get("serviceEndpoint")
            if endpoint:
                return endpoint.rstrip("/")
    raise ValueError(f"No AT Protocol PDS endpoint found for {did}")


def download_and_rehost_video(
    did: str,
    cid: str,
    nostr_account: PrivateKey,
    blossom_server: str,
    mime_type: str = "video/mp4",
) -> str | None:
    try:
        pds_endpoint = resolve_pds_endpoint(did)
        response = requests.get(
            f"{pds_endpoint}/xrpc/com.atproto.sync.getBlob",
            params={"did": did, "cid": cid},
            timeout=30,
        )
        response.raise_for_status()
        response_mime_type = (
            response.headers.get("Content-Type", "").split(";")[0].strip()
        )
        if not response_mime_type or response_mime_type == "application/octet-stream":
            response_mime_type = mime_type
        video_url = upload_media_to_blossom(
            response.content, response_mime_type, nostr_account, blossom_server
        )
        if video_url:
            print(f"  Re-hosted video: {cid} -> {video_url}")
            return video_url
    except (requests.RequestException, ValueError) as error:
        print(f"  Video re-host failed ({error}), using Bluesky playback URL.")
    return None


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


def _video_link(embed: dict, did: str, embed_view: dict | None = None) -> str | None:
    if embed_view and embed_view.get("playlist"):
        return embed_view["playlist"]

    video_blob = embed.get("video", {})
    cid = (embed_view or {}).get("cid") or video_blob.get("ref", {}).get("$link")
    if cid and did:
        return f"https://video.bsky.app/watch/{did}/{cid}/playlist.m3u8"
    return None


def _append_video_content(
    content: str,
    embed: dict,
    did: str,
    nostr_account: PrivateKey,
    blossom_server: str,
    embed_view: dict | None = None,
) -> str:
    video_blob = embed.get("video", {})
    cid = (embed_view or {}).get("cid") or video_blob.get("ref", {}).get("$link")
    if cid:
        blossom_url = download_and_rehost_video(
            did,
            cid,
            nostr_account,
            blossom_server,
            video_blob.get("mimeType", "video/mp4"),
        )
        if blossom_url:
            return f"{content}\n\nVideo: {blossom_url}"

    video_link = _video_link(embed, did, embed_view)
    if not video_link:
        return content + "\n(Video attachment; playback URL unavailable)"

    alt_text = embed.get("alt") or (embed_view or {}).get("alt")
    label = (
        f"{alt_text}\n{video_link}"
        if alt_text
        else f"{video_link}"
    )
    return f"{content}\n\n{label}"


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

        elif embed_type == "app.bsky.embed.video":
            content = _append_video_content(
                content,
                embed,
                did,
                nostr_account,
                blossom_server,
                record.get("__embed_view__"),
            )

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
            elif media.get("$type") == "app.bsky.embed.video":
                content = _append_video_content(
                    content,
                    media,
                    did,
                    nostr_account,
                    blossom_server,
                    (record.get("__embed_view__") or {}).get("media"),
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
