# Video Browser

> **AI-generated project.** Every line of code, configuration, and documentation in this repository was produced by an AI assistant (Claude). The human collaborator drove the requirements, ran the deployment, and reported bugs; the AI did the implementation and debugging. Treat the code accordingly: it works for the author's setup, has been tested in practice, but has not had a traditional human code review.

A small web tool for playing local video folders through the browser. Flask backend, vanilla JS frontend with hls.js. The server transcodes any format to HLS on the fly using NVIDIA NVENC/NVDEC.

Not a Plex/Jellyfin replacement — this is the minimum viable thing for "I just want to watch the videos on my NAS through a browser, on LAN or remotely."

## Features

- Browse multiple local folders with grid view + thumbnails
- On-demand transcoding to HLS (GPU-accelerated; falls back to software decode without CUDA)
- Adaptive bitrate (ABR) with four renditions: 1080p / 720p / 480p / 360p — quality is manually switchable
- Watch history + automatic resume from last position
- Built-in network speed test (handy for remote viewing)
- HLS cache can be cleared from the UI (stops in-flight ffmpeg jobs cleanly)
- UI in Traditional Chinese, Simplified Chinese, English, Japanese, German (selectable in Settings, persisted in localStorage)

## Requirements

| Component | Version |
|-----------|---------|
| NVIDIA GPU | NVENC + NVDEC capable (Maxwell or newer) |
| NVIDIA driver | any recent release (tested with 580.105.08) |
| `nvidia-container-toolkit` | 1.17+ |
| Docker | 25+ (built-in CDI support) |
| Docker Compose | 2.21+ (top-level `devices:` with CDI) |

GPU is not strictly required — remove the `devices:` block from `docker-compose.yml` and the server will fall back to software decode + libx264 software encode. Works, but much slower than NVENC.

## Quick Start

```bash
# 1. Verify nvidia-container-toolkit is installed
nvidia-ctk --version

# 2. Register the nvidia runtime with Docker (one-time)
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker

# 3. Set up persistent CDI + auto-refresh on boot (see "GPU passthrough" below)

# 4. Edit docker-compose.yml: replace /media/usb3 with your video source path
#    (or add more volume mounts)

# 5. Build and start
sudo docker compose up -d --build

# 6. Open the browser
xdg-open http://localhost:9880
```

Once the UI loads, click the gear icon (top right) and add the folders you want to browse. Use the **path as seen from inside the container** — the host directory has to be mounted via `volumes:` first.

## GPU passthrough

`docker-compose.yml` picks the GPU up via CDI device IDs:

```yaml
devices:
  - nvidia.com/gpu=all
```

The CDI spec lives at `/etc/cdi/nvidia.yaml`. **Its device major numbers can change across host reboots** (notably `/dev/nvidia-uvm`, which uses a dynamic major), so the spec must be regenerated *before* Docker starts containers. One-time setup:

```bash
# (a) Make the refresh service write to a persistent location instead of the
#     ephemeral /var/run/cdi/ (which is on tmpfs and disappears on reboot)
sudo install -d -m 755 /etc/cdi /etc/nvidia-container-toolkit
sudo tee /etc/nvidia-container-toolkit/nvidia-cdi-refresh.env >/dev/null <<'EOF'
NVIDIA_CTK_CDI_OUTPUT_FILE_PATH=/etc/cdi/nvidia.yaml
EOF

# (b) Make docker.service wait for nvidia-cdi-refresh to finish
sudo install -d -m 755 /etc/systemd/system/docker.service.d
sudo tee /etc/systemd/system/docker.service.d/nvidia-cdi.conf >/dev/null <<'EOF'
[Unit]
Wants=nvidia-cdi-refresh.service
After=nvidia-cdi-refresh.service
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now nvidia-cdi-refresh.service
```

Verify the container can see the GPU devices:

```bash
sudo docker exec video-browser ls /dev/nvidia0 /dev/nvidia-uvm /dev/nvidiactl
# Three lines = OK
```

While a video is playing, `nvidia-smi dmon -s u` should show `enc` and `dec` > 0.

## Sidebar thumbnail loading

When you open a video, the "more videos" sidebar renders its cards immediately
but **defers loading the thumbnail images until the player's first HLS fragment
has finished downloading** (the ffmpeg cold start plus the first MB-sized
`.ts`). The thumbnail requests are also marked `fetchpriority="low"`. Together
this keeps the sidebar's small image requests from competing with the player's
startup burst for the browser's limited per-host connections — which is what
made the recommended videos appear to "lag in" right after entering a video.
A 3 s fallback timer loads the thumbnails anyway on the native-HLS / raw-stream
playback paths (which emit no `FRAG_LOADED` event).

> **Remote viewing over a constrained link?** The repo also ships a `Caddyfile`
> (not wired into `docker-compose.yml`). On a slow/high-latency remote
> connection, the HTTP/1.1 6-connections-per-host limit is a bigger factor; you
> can front the app with a Caddy container using that file to get HTTP/2
> multiplexing. It's unnecessary on a LAN.

## Configuration

Defaults are at the top of [server.py](server.py):

```python
HLS_QUALITIES = ['1080p', '720p', '480p', '360p']
DEFAULT_QUALITY = '720p'
HLS_SEG = 6                # segment length in seconds (Apple HLS guideline)
IDLE_KILL_SECONDS = 45     # reap ffmpeg if no segment request in this long
MAX_JOBS = 4               # cap concurrent ffmpeg jobs (consumer NVENC: 3-5)
```

Per-rendition bitrate and resolution live in `QUALITY_PRESETS` in the same file.

Source folders are added through the UI and persisted in `sources.json`. Watch history is in `history.json`. Both are mounted into the container so they survive restarts.

## Architecture

```
browser (hls.js)
   │
   │ GET /hls/<s>/<v>/master.m3u8     ← pre-written ABR playlist
   │ GET /hls/<s>/<v>/<q>/seg_N.ts    ← transcoded on demand
   ▼
Flask (server.py)
   │
   │ Popen ffmpeg -hwaccel cuda
   │       -hwaccel_output_format cuda    ← full GPU pipeline
   │       -c:v h264_nvenc
   ▼
GPU (NVDEC → scale_cuda → NVENC)
   │
   ▼
.hls/<uuid5(path)>/<quality>/seg_NNNNN.ts
```

At most one ffmpeg job per video key. Switching quality kills the old job and starts a new one at the requested segment (~1–3 s cold-start latency before the first segment is ready).

## Troubleshooting

**Video won't play / spinner never stops**

90% of the time the server-side ffmpeg job died (not a network problem). Diagnose:

```bash
# Compute the cache key for the failing file
python3 -c "import uuid; print(uuid.uuid5(uuid.NAMESPACE_URL, '<full-path-to-video>').hex)"

# Read the ffmpeg log
cat .hls/<key>/<quality>/ffmpeg.log
```

Common ffmpeg failures — [server.py](server.py) already contains the fix for these three, listed here in case the same class of issue appears with new flags:

| Error message | Cause |
|---|---|
| `CUDA_ERROR_NO_DEVICE: no CUDA-capable device is detected` | Container has no GPU. Check `docker exec ... ls /dev/nvidia*`. Common after a host reboot — confirm the CDI persistence setup is in place. |
| `cuvidCreateDecoder failed -> CUDA_ERROR_INVALID_VALUE` + `Using more than 32 decode surfaces` | ffmpeg's default ~16 decode threads push the NVDEC surface pool over the 32 hardware limit. server.py sets `-threads 8`. |
| `InitializeEncoder failed: invalid param (8): Invalid Level` | The hard-coded H.264 level was too low (Level 4.1 only covers 1080p30, so 1080p60 sources fail). server.py omits `-level:v` and lets NVENC pick. |
| First segment is huge and playback stalls after ~6 s | NVENC inserts plain I-frames at `-force_key_frames` points instead of IDR, so the segment muxer never splits. server.py sets `-forced-idr 1`. |

**Clearing the HLS cache**

```bash
curl -X POST http://localhost:9880/api/hls/clear
```

The Settings panel has a button for this too. It stops in-flight ffmpeg jobs *before* deleting files. **Don't `rm -rf .hls/` manually** — that strands the running jobs writing to nonexistent paths.

## API

| Method | Path | Purpose |
|--------|------|---------|
| GET    | `/api/sources` | List all source folders |
| POST   | `/api/sources` | Add a source (body: `{"path": "..."}`) |
| DELETE | `/api/sources/<idx>` | Remove a source |
| POST   | `/api/scan` | Rescan a source (body: `{"idx": N}`) |
| GET    | `/api/video/<s>/<v>/duration` | Video duration |
| GET    | `/api/video/<s>/<v>/thumb` | Thumbnail JPEG |
| GET    | `/api/history` | Watch history |
| POST   | `/api/history` | Update playback progress |
| DELETE | `/api/history` | Clear all history |
| POST   | `/api/play/<s>/<v>` | Prime HLS transcode, returns master playlist metadata |
| GET    | `/hls/<s>/<v>/master.m3u8` | ABR master playlist |
| GET    | `/hls/<s>/<v>/<q>/seg_NNNNN.ts` | Per-quality segment (transcoded on demand) |
| GET    | `/api/speedtest?size=N` | Stream N MB of zero bytes for client-side bandwidth measurement |
| POST   | `/api/hls/clear` | Stop all ffmpeg jobs and clear the cache |
| GET    | `/stream?path=...` | Range-based raw file streaming (non-HLS path) |

## Development / Deploying changes

`server.py` and `index.html` are `COPY`'d into the image (not bind-mounted), so any code change needs a rebuild:

```bash
sudo docker compose build && sudo docker compose up -d --force-recreate
curl -X POST http://localhost:9880/api/hls/clear   # purge stale segments
```

## License

GPLv3 — see [LICENSE](LICENSE).
