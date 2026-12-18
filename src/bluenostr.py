from websockets.sync.client import connect
from pynostr.event import Event, EventKind
from pynostr.key import PrivateKey
import requests
import json
import time
from bluenostr_common import (
    CONFIG_FILE,
    build_nostr_content,
    create_reply_event,
    get_config,
    get_mention_links,
    publish_to_nostr,
)


def main():
    print("BlueNostr by LittleBit - send posts you make on Bluesky to Nostr")
    print("Initializing...")
    
    # loading config
    
    print("Gathering configuration data...")
    config = get_config()
    
    nsec_key = ""
    if not config.get("nostr-sec-key"):
        print(f"No nsec key provided. Open {CONFIG_FILE} and add the line \"nostr-sec-key: [nsec...]\" before starting again.")
        exit(1)
    else:
        nsec_key = config.get("nostr-sec-key")
    
    bsky_subject = ""
    if not config.get("bsky-subject"):
        print(f"No Bluesky subject provided. Open {CONFIG_FILE} and add the line \"bsky-subject: [handle or did:...]\" before trying again.")
        exit(1)
    else:
        bsky_subject = config.get("bsky-subject")
        
    nostr_relays = []
    if not config.get("nostr-relays"):
        print("No Nostr relays defined. Using the default (relay.primal.net).")
        nostr_relays = ["wss://relay.primal.net"]
    else:
        nostr_relays = config.get("nostr-relays")
        
    bsky_stream_endpoint = ""
    if not config.get("bsky-stream-endpoint"):
        print("No ATProto Jetstream endpoint defined. Using the default (jetstream1.us-east.fire.hose.cam).")
        bsky_stream_endpoint = "wss://jetstream1.us-east.fire.hose.cam/subscribe"
    else:
        bsky_stream_endpoint = config.get("bsky-stream-endpoint")
        
    blossom_server = ""
    if not config.get("blossom-server"):
        print("No Blossom server defined. Using the default (blossom.primal.net).")
        blossom_server = "https://blossom.primal.net"
    else:
        blossom_server = config.get("blossom-server")
    
    # nostr initialization
    nostr_account = PrivateKey.from_nsec(nsec_key)
    nostr_npub = nostr_account.public_key.bech32()
    print(f"Signed into Nostr as {nostr_npub[:9]}...{nostr_npub[-5:]}")
    
    # showing the selected bsky user
    bsky_did = ""
    try:
        bsky_profile_request = requests.get(f"https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor={bsky_subject}")
        bsky_profile_request.raise_for_status()
        bsky_profile_data = bsky_profile_request.json()
        bsky_did = bsky_profile_data.get("did")
        print(f"Will be searching for posts from Bluesky user {bsky_profile_data.get("displayName")} (@{bsky_profile_data.get("handle")}, {bsky_profile_data.get("did")[:13]}...{bsky_profile_data.get("did")[-5:]})")
    except:
        print("The Bluesky user provided is possibly invalid.")
        exit(1)
        
    print("Connecting to the provided Jetstream endpoint...")
    with connect(f"{bsky_stream_endpoint}?wantedDids={bsky_did}", ping_interval=20) as stream:
        print("Connected to Jetstream. Beginning to parse.")
        while True:
            message = stream.recv()
            data = json.loads(message)

            if data.get("commit", {}).get("operation") == "create" and data["commit"].get("collection") == "app.bsky.feed.post":
                post_aturi = f"at://{data.get("did")}/app.bsky.feed.post/{data.get("commit").get("rkey")}"
                post_weblink = f"https://bsky.app/profile/{data.get("did")}/post/{data.get("commit").get("rkey")}"
                record = data.get("commit", {}).get("record", {})
                if "reply" in record: continue
                record["__did__"] = data.get("did", "")
                content = build_nostr_content(record, nostr_account, blossom_server)
                ping_links = get_mention_links(record)

                # 5. Send to Nostr
                if content:
                    event = Event(
                        pubkey=nostr_account.public_key.hex(),
                        content=content,
                        created_at=int(time.time()),
                        kind=EventKind.TEXT_NOTE,
                    )
                    event.sign(nostr_account.hex())
                    publish_to_nostr(event, nostr_relays)
                    print(f"Published to Nostr: {content[:30]}...")
                    
                    if ping_links:
                        og_ref_event = create_reply_event(
                            f"Pinged Bluesky users:\n{"\n".join(ping_links)}",
                            event,
                            nostr_account,
                            int(time.time()),
                        )
                        publish_to_nostr(og_ref_event, nostr_relays)
                        print(f"Published pings reply to Nostr")
                        
                    
                    if not config.get("no-ref", False):
                        og_ref_event = create_reply_event(
                            f"Post replicated by github.com/littlebitstudios/bluenostr from Bluesky. View original: {post_weblink}",
                            event,
                            nostr_account,
                            int(time.time()),
                        )
                        publish_to_nostr(og_ref_event, nostr_relays)
                        print(f"Published original reference reply to Nostr")

if __name__ == "__main__":
    main()
