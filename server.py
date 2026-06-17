import os
import re
import json
import math
import time
import uuid
import shutil
import logging
import datetime
import subprocess
import threading
from pathlib import Path
from flask import Flask, request, send_file, send_from_directory, jsonify, Response

logging.getLogger('werkzeug').setLevel(logging.ERROR)

app = Flask(__name__)

VIDEO_EXTS = {
    '.mp4', '.webm', '.ogg', '.ogv', '.mov', '.m4v', '.mkv', '.avi', '.flv', '.wmv',
}
THUMB_DIR = Path(__file__).parent / '.thumbs'
THUMB_DIR.mkdir(exist_ok=True)

HLS_DIR = Path(__file__).parent / '.hls'
HLS_DIR.mkdir(exist_ok=True)
HLS_SEG = 6  # seconds per segment (Apple HLS Authoring Spec recommendation)

# Quality renditions for ABR (master playlist + per-quality sub-playlists).
# Order matters: master playlist lists them top-to-bottom, hls.js levels[i] maps to this order.
HLS_QUALITIES = ['1080p', '720p', '480p', '360p']
QUALITY_PRESETS = {
    '1080p': {'maxrate': '5M',    'bufsize': '10M',  'cq': '20', 'height': 1080, 'width': 1920, 'audio': '160k', 'bw': 5_500_000},
    '720p':  {'maxrate': '3M',    'bufsize': '6M',   'cq': '22', 'height': 720,  'width': 1280, 'audio': '128k', 'bw': 3_300_000},
    '480p':  {'maxrate': '1500k', 'bufsize': '3M',   'cq': '24', 'height': 480,  'width': 854,  'audio': '96k',  'bw': 1_700_000},
    '360p':  {'maxrate': '800k',  'bufsize': '1600k','cq': '26', 'height': 360,  'width': 640,  'audio': '64k',  'bw': 900_000},
}
DEFAULT_QUALITY = '720p'

# Track all live ffmpeg processes (so /api/hls/clear can terminate them)
_active_procs = set()
_active_procs_lock = threading.Lock()

# One long-running HLS job per video key (filepath uuid)
_jobs = {}
_jobs_lock = threading.Lock()

# Reap jobs idle this long (no segment requests) to free NVENC sessions
IDLE_KILL_SECONDS = 45
# Cap concurrent jobs (consumer NVENC session limit is typically 3-5)
MAX_JOBS = 4

sources = []
SOURCES_FILE = Path(__file__).parent / 'sources.json'

history = {}
HISTORY_FILE = Path(__file__).parent / 'history.json'
_history_lock = threading.Lock()

# Liked videos, keyed by absolute file path (stable across rescans/reordering).
# { path: likedAt-ISO-string }. Persisted to likes.json (bind-mounted in
# docker-compose, so it survives container restarts).
likes = {}
LIKES_FILE = Path(__file__).parent / 'likes.json'
_likes_lock = threading.Lock()

# Limit concurrent thumbnail generation to avoid crashing
_thumb_semaphore = threading.Semaphore(4)


def save_sources():
    data = [{"name": s["name"], "path": s["path"]} for s in sources]
    SOURCES_FILE.write_text(json.dumps(data, ensure_ascii=False))


def scan_folder(folder_path):
    files = []
    folder_path = folder_path.rstrip('/')
    if not os.path.isdir(folder_path):
        return files
    for root, _, filenames in os.walk(folder_path):
        for fn in sorted(filenames):
            ext = os.path.splitext(fn)[1].lower()
            if ext in VIDEO_EXTS:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, folder_path)
                stat = os.stat(full)
                files.append({
                    "name": os.path.splitext(fn)[0],
                    "filename": fn,
                    "path": full,
                    "relPath": rel,
                    "size": stat.st_size,
                    "ext": ext.lstrip('.'),
                })
    return files


def load_sources():
    global sources
    if not SOURCES_FILE.exists():
        return
    try:
        data = json.loads(SOURCES_FILE.read_text())
        for entry in data:
            files = scan_folder(entry["path"])
            sources.append({"name": entry["name"], "path": entry["path"], "files": files})
    except Exception as e:
        print(f"ERROR loading sources: {e}")


def load_history():
    global history
    if not HISTORY_FILE.exists():
        return
    try:
        history = json.loads(HISTORY_FILE.read_text())
    except Exception as e:
        print(f"ERROR loading history: {e}")
        history = {}


def _save_history_locked():
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False))


def load_likes():
    global likes
    if not LIKES_FILE.exists():
        return
    try:
        likes = json.loads(LIKES_FILE.read_text())
    except Exception as e:
        print(f"ERROR loading likes: {e}")
        likes = {}


def _save_likes_locked():
    LIKES_FILE.write_text(json.dumps(likes, ensure_ascii=False))


load_sources()
load_history()
load_likes()


def get_duration(filepath):
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', filepath],
            capture_output=True, text=True, timeout=10,
        )
        info = json.loads(r.stdout)
        return float(info['format']['duration'])
    except Exception:
        return 0


def generate_thumbnail(filepath):
    key = uuid.uuid5(uuid.NAMESPACE_URL, filepath).hex
    thumb_path = THUMB_DIR / f"{key}.jpg"
    if thumb_path.exists():
        return str(thumb_path)

    dur = get_duration(filepath)
    if dur <= 0:
        dur = 3
    seek = dur * 0.25

    with _thumb_semaphore:
        try:
            subprocess.run(
                [
                    'ffmpeg', '-y',
                    '-ss', str(seek),
                    '-i', filepath,
                    '-vframes', '1',
                    '-vf', 'scale=320:-1',
                    '-q:v', '6',
                    '-timeout', '10',
                    str(thumb_path),
                ],
                capture_output=True, timeout=20,
            )
        except Exception:
            pass

    if thumb_path.exists():
        return str(thumb_path)
    return None


# ── API Routes ──

@app.route('/')
def index():
    return send_from_directory(app.static_folder, 'index.html')


@app.route('/api/sources')
def api_sources():
    return jsonify(sources)


@app.route('/api/sources', methods=['POST'])
def api_add_source():
    data = request.get_json(force=True)
    folder_path = data.get('path', '').strip()
    if not folder_path or not os.path.isdir(folder_path):
        return jsonify({"error": "路徑不存在或不是資料夾"}), 400

    files = scan_folder(folder_path)
    name = os.path.basename(folder_path) or folder_path
    sources.append({"name": name, "path": folder_path, "files": files})
    save_sources()
    return jsonify({"ok": True, "count": len(files)})


@app.route('/api/sources/<int:idx>', methods=['DELETE'])
def api_remove_source(idx):
    if 0 <= idx < len(sources):
        sources.pop(idx)
        save_sources()
        return jsonify({"ok": True})
    return jsonify({"error": "index out of range"}), 404


@app.route('/api/scan', methods=['POST'])
def api_rescan():
    data = request.get_json(force=True)
    idx = data.get('idx')
    if idx is None or not (0 <= idx < len(sources)):
        return jsonify({"error": "invalid index"}), 400
    s = sources[idx]
    s['files'] = scan_folder(s['path'])
    return jsonify({"ok": True, "count": len(s['files'])})


@app.route('/api/scan/all', methods=['POST'])
def api_rescan_all():
    """Re-scan every source folder (recursively) and refresh each file list.

    scan_folder() returns [] for a path that no longer exists, so a removed or
    unmounted folder simply reports 0 files instead of failing the whole scan.
    """
    total = 0
    for s in sources:
        s['files'] = scan_folder(s['path'])
        total += len(s['files'])
    return jsonify({"ok": True, "count": total, "sources": len(sources)})


@app.route('/api/video/<int:source_idx>/<int:file_idx>/duration')
def api_duration(source_idx, file_idx):
    if not (0 <= source_idx < len(sources)):
        return jsonify({"error": "not found"}), 404
    files = sources[source_idx]['files']
    if not (0 <= file_idx < len(files)):
        return jsonify({"error": "not found"}), 404
    d = get_duration(files[file_idx]['path'])
    return jsonify({"duration": d})


@app.route('/api/video/<int:source_idx>/<int:file_idx>/thumb')
def api_thumb(source_idx, file_idx):
    if not (0 <= source_idx < len(sources)):
        return '', 404
    files = sources[source_idx]['files']
    if not (0 <= file_idx < len(files)):
        return '', 404
    thumb_path = generate_thumbnail(files[file_idx]['path'])
    if thumb_path and Path(thumb_path).exists():
        response = send_file(thumb_path, mimetype='image/jpeg')
        response.headers['Cache-Control'] = 'public, max-age=86400'
        return response
    return '', 404


@app.route('/api/history')
def api_history_get():
    return jsonify(history)


@app.route('/api/history', methods=['POST'])
def api_history_set():
    data = request.get_json(force=True)
    path = (data.get('path') or '').strip()
    if not path:
        return jsonify({"error": "missing path"}), 400
    try:
        position = float(data.get('position', 0))
        duration = float(data.get('duration', 0))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid position/duration"}), 400
    completed = duration > 0 and position >= duration - 5
    with _history_lock:
        history[path] = {
            "position": position,
            "duration": duration,
            "completed": completed,
            "lastWatched": datetime.datetime.utcnow().isoformat() + 'Z',
        }
        _save_history_locked()
    return jsonify({"ok": True})


@app.route('/api/history', methods=['DELETE'])
def api_history_clear():
    with _history_lock:
        history.clear()
        _save_history_locked()
    return jsonify({"ok": True})


@app.route('/api/likes')
def api_likes_get():
    return jsonify(likes)


@app.route('/api/likes', methods=['POST'])
def api_likes_set():
    data = request.get_json(force=True)
    path = (data.get('path') or '').strip()
    if not path:
        return jsonify({"error": "missing path"}), 400
    liked = bool(data.get('liked', True))
    with _likes_lock:
        if liked:
            likes[path] = datetime.datetime.utcnow().isoformat() + 'Z'
        else:
            likes.pop(path, None)
        _save_likes_locked()
    return jsonify({"ok": True, "liked": liked})


def _hls_key(filepath):
    return uuid.uuid5(uuid.NAMESPACE_URL, filepath).hex


def _write_quality_playlist(q_dir, duration):
    n = max(1, math.ceil(duration / HLS_SEG))
    lines = [
        '#EXTM3U',
        '#EXT-X-VERSION:6',
        f'#EXT-X-TARGETDURATION:{HLS_SEG}',
        '#EXT-X-MEDIA-SEQUENCE:0',
        '#EXT-X-PLAYLIST-TYPE:VOD',
        '#EXT-X-INDEPENDENT-SEGMENTS',
    ]
    for i in range(n):
        seg_dur = min(HLS_SEG, duration - i * HLS_SEG)
        if seg_dur <= 0:
            seg_dur = HLS_SEG
        lines.append(f'#EXTINF:{seg_dur:.6f},')
        lines.append(f'seg_{i:05d}.ts')
    lines.append('#EXT-X-ENDLIST')
    (q_dir / 'index.m3u8').write_text('\n'.join(lines) + '\n')
    return n


def _build_playlist(filepath, duration):
    """Build master.m3u8 plus a per-quality index.m3u8 for every rendition."""
    key = _hls_key(filepath)
    out_dir = HLS_DIR / key
    out_dir.mkdir(exist_ok=True)
    n = 0
    for q in HLS_QUALITIES:
        q_dir = out_dir / q
        q_dir.mkdir(exist_ok=True)
        n = _write_quality_playlist(q_dir, duration)
    lines = ['#EXTM3U', '#EXT-X-VERSION:6', '#EXT-X-INDEPENDENT-SEGMENTS']
    for q in HLS_QUALITIES:
        p = QUALITY_PRESETS[q]
        lines.append(
            f'#EXT-X-STREAM-INF:BANDWIDTH={p["bw"]},AVERAGE-BANDWIDTH={p["bw"]},'
            # avc1.6400 + 33(hex)=High@L5.1: covers every rendition NVENC may
            # emit (up to 1080p high-fps). Must not under-claim the real level.
            f'RESOLUTION={p["width"]}x{p["height"]},CODECS="avc1.640033,mp4a.40.2",NAME="{q}"'
        )
        lines.append(f'{q}/index.m3u8')
    (out_dir / 'master.m3u8').write_text('\n'.join(lines) + '\n')
    return key, n


# Codecs NVDEC can decode → safe to keep frames on GPU all the way to NVENC
NVDEC_SUPPORTED = {
    'h264', 'avc', 'hevc', 'h265', 'vp9', 'av1',
    'mpeg2video', 'mpeg4', 'vp8', 'vc1', 'wmv3',
}


def _input_codec(filepath):
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json',
             '-show_streams', '-select_streams', 'v:0', filepath],
            capture_output=True, text=True, timeout=10,
        )
        info = json.loads(r.stdout)
        return (info.get('streams') or [{}])[0].get('codec_name', '').lower()
    except Exception:
        return ''


class HlsJob:
    """One ffmpeg process producing a contiguous run of HLS segments via -f segment."""

    def __init__(self, filepath, start_seg, out_dir, quality):
        self.filepath = filepath
        self.start_seg = start_seg
        self.out_dir = out_dir  # quality-specific subdirectory
        self.quality = quality
        self.proc = None
        self.log_fh = None
        self.last_access = time.time()
        self.done = threading.Event()

    def start(self):
        start_time = self.start_seg * HLS_SEG
        full_gpu = _input_codec(self.filepath) in NVDEC_SUPPORTED
        preset = QUALITY_PRESETS[self.quality]
        height = preset['height']

        # Cap decoder threads BEFORE -i. ffmpeg defaults to ~16 frame threads;
        # the NVDEC surface pool scales ~2*threads+2, and >32 surfaces makes
        # cuvidCreateDecoder fail ("Using more than 32 decode surfaces"),
        # killing the whole transcode. 8 threads → ~18 surfaces (safe margin)
        # and costs nothing: NVDEC does the actual decode on the GPU.
        cmd = ['ffmpeg', '-y', '-threads', '8', '-hwaccel', 'cuda']
        if full_gpu:
            cmd += ['-hwaccel_output_format', 'cuda']
        cmd += [
            '-ss', str(start_time),
            '-i', self.filepath,
            '-c:v', 'h264_nvenc',
            '-preset', 'p2',
            '-tune', 'll',
            '-profile:v', 'high',
            # No fixed -level:v. Level 4.1 caps at 1080p30; a 1080p60 source
            # makes NVENC reject the session ("Invalid Level"), which is why
            # 1080p sometimes failed while 720p/480p (fewer macroblocks) did
            # not. Let NVENC pick the minimum level the resolution/fps needs.
            '-rc', 'vbr',
            '-cq', preset['cq'],
            '-b:v', '0',
            '-maxrate', preset['maxrate'],
            '-bufsize', preset['bufsize'],
            '-bf', '0',
            '-force_key_frames', f'expr:gte(t,n_forced*{HLS_SEG})',
            # NVENC inserts plain I-frames at -force_key_frames points by
            # default; the segment muxer only splits on IDR, so without this
            # a single seg_00000.ts swallows the whole encode.
            '-forced-idr', '1',
        ]
        # Downscale to target height; -2 keeps aspect ratio with even width.
        if full_gpu:
            cmd += ['-vf', f'scale_cuda=-2:{height}:format=nv12']
        else:
            cmd += ['-vf', f'scale=-2:{height}']
            cmd += ['-pix_fmt', 'yuv420p']
        cmd += [
            '-c:a', 'aac',
            '-profile:a', 'aac_low',
            '-b:a', preset['audio'],
            '-ar', '48000',
            '-ac', '2',
            '-output_ts_offset', str(start_time),
            '-muxdelay', '0',
            '-muxpreload', '0',
            '-avoid_negative_ts', 'disabled',
            '-fflags', '+flush_packets',
            '-f', 'segment',
            '-segment_time', str(HLS_SEG),
            '-segment_format', 'mpegts',
            '-segment_start_number', str(self.start_seg),
            '-reset_timestamps', '0',
            str(self.out_dir / 'seg_%05d.ts'),
        ]
        self.log_fh = open(self.out_dir / 'ffmpeg.log', 'wb')
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=self.log_fh)
        with _active_procs_lock:
            _active_procs.add(self.proc)
        threading.Thread(target=self._reap, daemon=True).start()

    def _reap(self):
        try:
            self.proc.wait()
        finally:
            with _active_procs_lock:
                _active_procs.discard(self.proc)
            if self.log_fh is not None:
                try:
                    self.log_fh.close()
                except Exception:
                    pass
            self.done.set()

    def is_running(self):
        return self.proc is not None and self.proc.poll() is None

    def kill(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            except Exception:
                pass
        self.done.set()


def _reap_idle_jobs():
    now = time.time()
    expired = []
    with _jobs_lock:
        for k, j in list(_jobs.items()):
            if now - j.last_access > IDLE_KILL_SECONDS:
                expired.append(j)
                del _jobs[k]
    for j in expired:
        j.kill()


def _max_existing_seg(out_dir):
    """Highest seg_NNNNN.ts index currently on disk, or -1 if none."""
    best = -1
    try:
        for p in out_dir.iterdir():
            m = _SEG_RE.match(p.name)
            if m:
                v = int(m.group(1))
                if v > best:
                    best = v
    except OSError:
        pass
    return best


def _ensure_job(filepath, seg_idx, quality):
    """Return a running job whose output will include seg_idx of the given quality."""
    key = _hls_key(filepath)
    q_dir = HLS_DIR / key / quality
    q_dir.mkdir(parents=True, exist_ok=True)

    _reap_idle_jobs()

    to_kill = []
    with _jobs_lock:
        job = _jobs.get(key)
        if job is not None:
            if (job.is_running() and job.quality == quality
                    and job.start_seg <= seg_idx):
                max_seg = _max_existing_seg(q_dir)
                reach = max(max_seg, job.start_seg - 1)
                if seg_idx <= reach + 10:
                    job.last_access = time.time()
                    return job
            to_kill.append(job)
            del _jobs[key]

        while len(_jobs) >= MAX_JOBS:
            oldest_key = min(_jobs, key=lambda k: _jobs[k].last_access)
            to_kill.append(_jobs.pop(oldest_key))

        new_job = HlsJob(filepath, seg_idx, q_dir, quality)
        new_job.start()
        _jobs[key] = new_job

    for j in to_kill:
        j.kill()
    return new_job


def _tail_segment(seg_path, next_path, job):
    """Yield segment bytes as ffmpeg writes them. Finishes when next seg appears or job ends."""
    deadline = time.time() + 90
    while not seg_path.exists():
        if time.time() > deadline or not job.is_running():
            return
        time.sleep(0.01)

    with open(seg_path, 'rb') as f:
        while True:
            chunk = f.read(64 * 1024)
            if chunk:
                yield chunk
                continue
            # No data right now — finalized?
            if next_path.exists():
                tail = f.read()
                if tail:
                    yield tail
                return
            if not job.is_running():
                tail = f.read()
                if tail:
                    yield tail
                return
            if time.time() > deadline:
                return
            time.sleep(0.01)


def _resolve_video(source_idx, file_idx):
    if not (0 <= source_idx < len(sources)):
        return None
    files = sources[source_idx]['files']
    if not (0 <= file_idx < len(files)):
        return None
    filepath = files[file_idx]['path']
    if not os.path.isfile(filepath):
        return None
    return filepath


@app.route('/api/play/<int:source_idx>/<int:file_idx>', methods=['POST'])
def api_play(source_idx, file_idx):
    filepath = _resolve_video(source_idx, file_idx)
    if filepath is None:
        return jsonify({"error": "not found"}), 404
    duration = get_duration(filepath)
    if duration <= 0:
        return jsonify({"error": "could not determine duration"}), 500
    key, n = _build_playlist(filepath, duration)
    # Pre-warm seg 0 of the default quality so the first GET arrives mid-encode
    threading.Thread(target=_ensure_job, args=(filepath, 0, DEFAULT_QUALITY), daemon=True).start()
    return jsonify({
        "key": key, "duration": duration, "segments": n,
        "qualities": HLS_QUALITIES, "default_quality": DEFAULT_QUALITY,
    })


_SEG_RE = re.compile(r'^seg_(\d{5})\.ts$')


@app.route('/hls/<int:source_idx>/<int:file_idx>/master.m3u8')
def hls_master(source_idx, file_idx):
    filepath = _resolve_video(source_idx, file_idx)
    if filepath is None:
        return '', 404
    key = _hls_key(filepath)
    target = HLS_DIR / key / 'master.m3u8'
    if not target.exists():
        return '', 404
    resp = send_file(target, mimetype='application/vnd.apple.mpegurl')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/hls/<int:source_idx>/<int:file_idx>/<quality>/<filename>')
def hls_quality_file(source_idx, file_idx, quality, filename):
    if quality not in QUALITY_PRESETS:
        return '', 404
    if '..' in filename or '/' in filename:
        return '', 400
    filepath = _resolve_video(source_idx, file_idx)
    if filepath is None:
        return '', 404
    key = _hls_key(filepath)
    q_dir = HLS_DIR / key / quality

    if filename == 'index.m3u8':
        target = q_dir / 'index.m3u8'
        if not target.exists():
            return '', 404
        resp = send_file(target, mimetype='application/vnd.apple.mpegurl')
        resp.headers['Cache-Control'] = 'no-cache'
        return resp

    m = _SEG_RE.match(filename)
    if not m:
        return '', 404
    seg_idx = int(m.group(1))
    seg_path = q_dir / filename
    next_path = q_dir / f"seg_{seg_idx+1:05d}.ts"

    with _jobs_lock:
        existing = _jobs.get(key)
        if existing is not None:
            existing.last_access = time.time()

    # Fast path: file present and either finalized (next exists), or no current
    # job is writing this same quality
    if seg_path.exists() and seg_path.stat().st_size > 0:
        finalized = next_path.exists()
        not_writing_here = (
            existing is None
            or not existing.is_running()
            or existing.quality != quality
        )
        if finalized or not_writing_here:
            resp = send_file(seg_path, mimetype='video/mp2t')
            resp.headers['Cache-Control'] = 'public, max-age=3600'
            return resp

    job = _ensure_job(filepath, seg_idx, quality)
    resp = Response(_tail_segment(seg_path, next_path, job), mimetype='video/mp2t')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/api/speedtest')
def api_speedtest():
    """Stream N MB of zero bytes so the client can measure throughput."""
    try:
        size_mb = int(request.args.get('size', 10))
    except (TypeError, ValueError):
        size_mb = 10
    size_mb = max(1, min(size_mb, 500))
    size_bytes = size_mb * 1024 * 1024
    block = b'\0' * 65536

    def gen():
        sent = 0
        while sent < size_bytes:
            n = min(len(block), size_bytes - sent)
            yield block if n == len(block) else block[:n]
            sent += n

    resp = Response(gen(), mimetype='application/octet-stream')
    resp.headers['Content-Length'] = str(size_bytes)
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@app.route('/api/hls/clear', methods=['POST'])
def api_hls_clear():
    """User-triggered cleanup of HLS transcode cache."""
    with _jobs_lock:
        jobs = list(_jobs.values())
        _jobs.clear()
    for j in jobs:
        j.kill()
    with _active_procs_lock:
        procs = list(_active_procs)
        _active_procs.clear()
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
    removed = 0
    for d in HLS_DIR.iterdir():
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return jsonify({"ok": True, "removed": removed})


@app.route('/stream')
def stream_video():
    filepath = request.args.get('path', '')
    if not filepath or not os.path.isfile(filepath):
        return jsonify({"error": "not found"}), 404

    file_size = os.path.getsize(filepath)
    range_header = request.headers.get('Range', '')
    chunk_size = 1024 * 1024  # 1MB

    mime_map = {
        '.mp4': 'video/mp4',
        '.webm': 'video/webm',
        '.ogg': 'video/ogg',
        '.ogv': 'video/ogg',
        '.mov': 'video/quicktime',
        '.m4v': 'video/x-m4v',
        '.mkv': 'video/x-matroska',
        '.avi': 'video/x-msvideo',
        '.flv': 'video/x-flv',
        '.wmv': 'video/x-ms-wmv',
    }
    ext = os.path.splitext(filepath)[1].lower()
    mime = mime_map.get(ext, 'video/mp4')

    def generate(start=0, end=None):
        with open(filepath, 'rb') as f:
            f.seek(start)
            remaining = (end - start + 1) if end else (file_size - start)
            while remaining > 0:
                to_read = min(chunk_size, remaining)
                chunk = f.read(to_read)
                if not chunk:
                    break
                yield chunk
                remaining -= len(chunk)

    if range_header:
        try:
            parts = range_header.replace('bytes=', '').split('-')
            start = int(parts[0]) if parts[0] else 0
            end = int(parts[1]) if parts[1] else file_size - 1
        except (ValueError, IndexError):
            start, end = 0, file_size - 1

        content_length = end - start + 1
        response = Response(
            generate(start, end),
            status=206,
            mimetype=mime,
            direct_passthrough=True,
        )
        response.headers['Content-Range'] = f'bytes {start}-{end}/{file_size}'
        response.headers['Content-Length'] = content_length
        response.headers['Accept-Ranges'] = 'bytes'
        return response
    else:
        response = Response(
            generate(),
            status=200,
            mimetype=mime,
            direct_passthrough=True,
        )
        response.headers['Content-Length'] = file_size
        response.headers['Accept-Ranges'] = 'bytes'
        return response


if __name__ == '__main__':
    app.static_folder = os.path.dirname(os.path.abspath(__file__))
    app.run(host='0.0.0.0', port=9880, threaded=True)
