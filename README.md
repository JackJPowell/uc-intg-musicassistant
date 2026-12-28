# Unfolded Circle Integration for Music Assistant

Control [Music Assistant](https://music-assistant.io/) players from an [Unfolded Circle Remote Two or Remote 3](https://www.unfoldedcircle.com/).

Music Assistant is a free, open-source media player manager that lets you play music from streaming services and local libraries through network-connected speakers. This integration exposes each MA player as a media player entity on the remote, with full playback control, library browsing, and search.

## Features

- One media player entity per Music Assistant player, automatically discovered on connection
- Play, pause, stop, next/previous track, and seek
- Volume and mute control
- Repeat and shuffle toggle
- Source selection (where supported by the player)
- Browse the MA library by artists, albums, tracks, playlists, and radio stations with full pagination
- Browse **Current Queue** in the media browser and select a queued track to jump
  to it without replacing the queue; grouped players show their shared active queue
- Search the MA library by keyword
- Play any browse or search result directly on a player
- Now Playing sensor showing the current artist and track title per player
- Queue Position sensor showing the track number within the active queue
- Active Players sensor showing how many players are currently playing
- Next Track sensor showing the next item selected by Music Assistant
- Standalone shuffle, repeat, crossfade, autoplay, and sound-mode controls
- Clear queue, resume queue, and favorite-current-track buttons
- Queue transfer and compatible speaker grouping selectors
- Switches, selects, and numeric controls for writable native player options,
  such as night mode, equalizer mode, bass, treble, and balance
- Automatic mDNS discovery of Music Assistant servers on the local network
- Persistent WebSocket connection with automatic reconnect

Sensor display labels use the Music Assistant player name as the room label,
for example **Kitchen · Now playing** and **Kitchen · Queue**, so players remain
distinguishable when they share a page. The server-wide Active Players sensor
uses **Playing**. Full entity names, such as **Kitchen – Now Playing** and
**Kitchen – Queue Position**, remain available for configuration.

Available controls depend on the server version and player capabilities.
See the [entity reference](docs/entities.md) for requirements, grouping semantics,
and how to add the new controls.

## Upgrading an existing installation

Version **1.1.0** supports framework entity migration for the **Active Players**
sensor renamed from `sensor.<server_id>_active_players` to
`sensor.<server_id>.active_players`. Now Playing and Queue Position keep their IDs.

Before migrating, add the corrected Active Players sensors that replace legacy
sensors configured on the Remote or referenced in activities. Keep the old sensors
until migration finishes. Framework 1.14.2 checks the Remote's configured entities
and all activities, including inactive activities, and skips unused server mappings.
If a replacement is missing, the migration screen lists the old and new IDs to
configure. If a Remote lookup fails, retry migration after restoring access;
no activity updates begin until the prerequisite lookups succeed.
Use the integration manager's migration flow, or run integration setup again and
choose **Migrate Entities**, enter previous version `1.0.0`, and follow the Remote
authentication prompts. The framework updates activity references, including
button mappings, pages, and sequences. Afterward, remove the unused legacy sensors;
you do not need to rebuild those activity references manually.

See [device lifecycle notes](docs/lifecycle.md) for connection ownership,
standby/recovery policy, validation, and known framework limitations.

## Requirements

- [Music Assistant](https://music-assistant.io/) server 2.x running on your network
- [Unfolded Circle Remote Two or Remote 3](https://www.unfoldedcircle.com/) with firmware supporting custom integrations

## Setup

### Automatic Discovery

The integration advertises itself over mDNS. If your remote and MA server are on the same network segment, the remote should discover the integration automatically.

### Manual Setup

Open the remote's web configurator, navigate to **Integrations**, and add the integration manually using the server URL:

```
http://<host>:<port>
```

The default Music Assistant port is `8095`.

### Access Token

If your Music Assistant server requires authentication, enter the access token during setup. Leave it blank if authentication is not enabled.

## Running the Integration

### Docker

```bash
docker run -d \
  --name=uc-intg-musicassistant \
  --network host \
  -v $(pwd)/config:/config \
  --restart unless-stopped \
  ghcr.io/jackjpowell/uc-intg-musicassistant:latest
```

### Docker Compose

```yaml
services:
  uc-intg-musicassistant:
    image: ghcr.io/jackjpowell/uc-intg-musicassistant:latest
    container_name: uc-intg-musicassistant
    network_mode: host
    volumes:
      - ./config:/config
    restart: unless-stopped
```

### Running Directly

```bash
uv sync
uv run python intg-musicassistant/driver.py
```

## Development and Releases

Install [uv](https://docs.astral.sh/uv/getting-started/installation/). Python 3.14
is selected by `.python-version`; the source continues to declare Python 3.11+ support.
`pyproject.toml` declares all dependencies and `uv.lock` records the preferred versions.
Use `uv add LIBRARY` or `uv add --dev TOOL` and commit both files. Use
`uv lock --upgrade-package PACKAGE` for intentional upgrades.

```bash
uv run pytest
uv run ruff check
uv run ruff format --check
uv run ty check
./setup.sh  # Enable version checks in the local pre-push hook once per clone.
docker compose -f dev/docker-compose.yml up --build
```

The existing development container uses nodemon and keeps dependencies in `/opt/venv`
so the source mount does not hide them. Rebuild images after dependency changes.
Update `.python-version` and both Dockerfiles together when changing Python.
Existing deployments with persisted startup commands should remove those commands
or use `/opt/venv/bin/python -u intg-musicassistant/driver.py`. Preserve the `/config`
volume when recreating the container.

Releases use `JackJPowell/uc-intg-build` **v1.0.1**, matching the demo's reusable
workflow pattern. Push a `v*` tag matching `driver.json` and `pyproject.toml`.
Manual dispatch builds and validates without publishing, matching the demo.
Tag releases extract matching changelog notes,
validates the ARM64 archive and GLIBC ceiling (2.38), and publishes Docker images
for amd64 and arm64. Its combined workflow controls job ordering; Docker follows
packaging. Device validation is still required.

Archives use `uc-intg-musicassistant-<version>-aarch64.tar.gz`, containing
`driver.json` and `bin/driver` with its runtime libraries. The Docker image remains
`ghcr.io/jackjpowell/uc-intg-musicassistant`, with version and `latest` tags.

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `UC_LOG_LEVEL` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) | `DEBUG` |
| `UC_CONFIG_HOME` | Configuration directory path | `/config` |
| `UC_INTEGRATION_INTERFACE` | Network interface to bind | `0.0.0.0` |
| `UC_INTEGRATION_HTTP_PORT` | HTTP port for the integration | `9090` |
| `UC_DISABLE_MDNS_PUBLISH` | Disable mDNS advertisement | `false` |

## Project Structure

```
intg-musicassistant/
├── browser.py        # Library browse and search handlers
├── const.py          # Constants, state maps, and configuration dataclass
├── device.py         # WebSocket connection lifecycle and MA command dispatch
├── discover.py       # mDNS discovery of MA servers
├── driver.py         # Main entry point
├── media_player.py   # Media player entity (one per MA player)
├── select_entity.py  # Select entities (repeat, shuffle, source)
├── sensor.py         # Sensor entities (now playing, queue position, active players)
└── setup.py          # Setup flow and user configuration forms
```

## License

Mozilla Public License Version 2.0 — see [LICENSE](LICENSE) for details.
