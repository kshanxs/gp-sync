"""Settings read from the environment, paths and constants every module shares."""

import contextlib
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# VERSION sits next to sync.py in the image, one level up (repo root) when run from backend/.
_VERSION_FILE = next((p for p in (HERE / "VERSION", HERE.parent / "VERSION") if p.exists()), None)
VERSION = _VERSION_FILE.read_text().strip() if _VERSION_FILE else "dev"


def _backend_version():
    """The backend's own version (pyproject.toml): raised only when the server side changes. VERSION
    is the release (image tag); the dashboard has its own in web/package.json."""
    import tomllib

    with contextlib.suppress(OSError, ValueError, KeyError):
        return tomllib.loads((HERE / "pyproject.toml").read_text())["project"]["version"]
    return VERSION


BACKEND_VERSION = _backend_version()
DATA = Path(os.environ.get("DATA_DIR", "/data"))
MEDIA = Path(os.environ.get("MEDIA_DIR", "/media"))
PORT = int(os.environ.get("PORT", "8527"))
HOST = os.environ.get("HOST", "0.0.0.0")
INTERVAL = int(os.environ.get("SCAN_INTERVAL_MINUTES", "5")) * 60
SETTLE = int(os.environ.get("SETTLE_SECONDS", "120"))  # skip files still being copied
MAX_ATTEMPTS = 5
MAX_ACCOUNTS = 5  # Google accounts one app can hold
NET_HISTORY = 90  # seconds of speed history kept for the graph
STARTED = time.time()

LEGACY_AUTH_FILE = DATA / "auth_data"  # single account (older installs)
ACCOUNTS_DIR = DATA / "accounts"
PAUSE_FILE = DATA / "paused"
DB_FILE = DATA / "state.db"
STATS_FILE = DATA / "stats.db"
THUMBS = DATA / "thumbs"
# The data folder is a volume under Docker, but a plain path when run from source: make it so the
# databases below can be opened. A read-only or missing parent is left to fail where it is used.
with contextlib.suppress(OSError):
    DATA.mkdir(parents=True, exist_ok=True)
# Phones upload here (Umbrel: Photos/Uploads). The rest of the media stays read-only.
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", "/uploads"))
UPLOAD_OWNER = (int(os.environ.get("PUID", "1000")), int(os.environ.get("PGID", "1000")))
MAX_UPLOAD = 50 * 1024**3


# The dashboard built by Vite (web/ → static/ in the image; ../web/dist when run from backend/ in the repo).
STATIC_DIR = next(
    (d for d in (HERE / "static", HERE.parent / "web" / "dist") if (d / "index.html").exists()), HERE / "static"
)

PHOTO_EXTS = {
    "jpg", "jpeg", "png", "heic", "heif", "gif", "webp", "bmp", "tif", "tiff", "avif",
    "dng", "cr2", "cr3", "nef", "arw", "raf", "orf", "rw2", "srw", "pef",
}  # fmt: skip
VIDEO_EXTS = {"mp4", "mov", "m4v", "3gp", "3g2", "avi", "mkv", "webm", "mts", "m2ts", "wmv", "mpg", "mpeg"}
EXTS = PHOTO_EXTS | VIDEO_EXTS
THUMB_EXTS = {"jpg", "jpeg", "png", "heic", "heif", "gif", "webp", "bmp", "tif", "tiff", "avif"}
DONE = ("uploaded", "exists")
# Top-level folders backed up until folders are chosen in Settings (FOLDERS="Photos,Videos" by
# default; when none of them exist, every folder is backed up, mtime).
DEFAULT_FOLDERS = tuple(f.strip() for f in os.environ.get("FOLDERS", "Photos,Videos").split(",") if f.strip())
# Folder and file names never backed up (comma-separated patterns, * and ? allowed): NAS and
# system clutter, and Immich's transcoded videos. Hidden names (starting with ".") are skipped too.
DEFAULT_EXCLUDE = "@eaDir,#recycle,#snapshot,$RECYCLE.BIN,System Volume Information,lost+found,encoded-video"
EXCLUDE = tuple(p.strip() for p in os.environ.get("EXCLUDE", DEFAULT_EXCLUDE).split(",") if p.strip())
# Where the app is deployed. Nothing assumes a platform unless this says so: PLATFORM=umbrel turns
# on Umbrel's wording and hints (the Umbrel app sets it). Empty: any Docker host. Older Umbrel
# installs only set HOST_NAME=Umbrel, which counts as PLATFORM=umbrel.
PLATFORM = os.environ.get("PLATFORM", "").strip().lower()
if not PLATFORM and os.environ.get("HOST_NAME", "").strip().lower() == "umbrel":
    PLATFORM = "umbrel"
PLATFORM = PLATFORM or "docker"
# What the dashboard calls the machine the files are on ("My NAS"); Umbrel's name on Umbrel.
HOST_NAME = os.environ.get("HOST_NAME", "").strip() or ("Umbrel" if PLATFORM == "umbrel" else "this server")
# Optional password for the dashboard and API (any user name). Umbrel has its own login.
PASSWORD = os.environ.get("PASSWORD", "")
# Names the dashboard may be opened by without a password, besides home-network ones (see host_allowed):
# "photos.example.com", ".example.com" for every name under it, or "*" for any name.
ALLOWED_HOSTS = tuple(h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip())


def rel(path):
    return str(path).removeprefix(str(MEDIA) + "/")


def ext(name):
    return str(name).rsplit(".", 1)[-1].lower()


def top_folder(path):
    parts = rel(path).split("/")
    return parts[0] if len(parts) > 1 else ""
