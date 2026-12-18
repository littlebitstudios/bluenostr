# BlueNostr

A Bluesky to Nostr bridge in Python.

Posts, images, and videos are supported. Images and videos are re-hosted to a Blossom server; Bluesky playback links are used as a fallback if video re-hosting fails.

## Usage

For local usage, create a file on your machine at `[HOME FOLDER]/.littlebitstudios/bluenostr/config.yaml. Use example-config.yaml as a reference. Then install "bluenostr" using pip or pipx and run it. You might want to set it up as an autorunning background process on your PC or server so it's always running to rebroadcast your Bluesky posts.

A Docker image is also available, with an example Compose file at example-compose.yml. No separate config is needed; the configuration is done with environment variables in the Compose file.

By default a reply will be added to the thread of the Nostr post that links back to Bluesky; if you don't want this set `no-ref` to true in the YAML or `BLUESKY_NO_REF=true` in environment variables.

## BlueNostr Convert

A second command-line tool is available within the `bluenostr` pip package and Docker image called `bluenostr-convert`.

It can convert either a single Bluesky post or a batch of posts from a profile, using the public Bluesky AppView API. Links from `bsky.app` and other domains are supported as long as they contain the actor handle or DID (and record key for post URLs). The converter runs the same conversion steps as the main BlueNostr real-time crosspost tool and uses the same configuration options.

### Single post

```bash
bluenostr-convert https://bsky.app/profile/<actor>/post/<rkey>
```

### Profile posts (batch transfer)

Pass a profile URL and choose which posts to transfer:

```bash
# N most recent posts
bluenostr-convert https://bsky.app/profile/<actor> --limit 10

# Posts since a date/time (ISO 8601) or a relative window
bluenostr-convert https://bsky.app/profile/<actor> --since 2026-01-01
bluenostr-convert https://bsky.app/profile/<actor> --since 7d   # also supports s/m/h/d/w

# All available posts (optionally bounded by --since)
bluenostr-convert https://bsky.app/profile/<actor> --all
bluenostr-convert https://bsky.app/profile/<actor> --all --since 2025-01-01
```

Notes:
- For a bare profile URL, the default is the 10 most recent posts. Use `--limit N` to change the count.
- `--limit`/`--count`, `--since`, and `--all` can be combined (`--all`/`--since` fetch without a count cap; `--limit` caps the result).
- Replies are skipped by default; pass `--include-replies` to include them.
- Reposts are skipped by default; pass `--include-reposts` to include them.
- Posts are published oldest-to-newest so their timestamps/read order are preserved.
- `--dry-run` prints the Nostr events without publishing. `--no-ref` and `--no-pings` behave the same as before.

### Running it

- Installing `bluenostr` using pip or pipx: configure `~/.littlebitstudios/bluenostr/config.yaml` with your key, relays, and Blossom server, then run `bluenostr-convert <url> [options]`.
- Using docker/podman and `ghcr.io/littlebitstudios/bluenostr`: put config in an env file (see `.env.example`) and run `docker run --env-file (your env file) --rm ghcr.io/littlebitstudios/bluenostr bluenostr-convert <url> [options]` (replace `docker` with `podman` if desired).