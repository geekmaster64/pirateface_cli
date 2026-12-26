import os


def flag(name):
    return os.environ.get(name, "") not in ("", "0")


API = os.environ.get("PF_API", "https://pirateface.co")
MAX_UPLOAD_BYTES = 3_000_000  # the largest .torrent the site takes in an upload
MAX_SUBMIT_BYTES = 8_000_000  # the largest /api/work/complete request body the site takes
MAX_SUBMIT_FILES = 20_000  # the most files the site takes in an /api/work/complete manifest
MIN_FILE_BYTES = 1 << 20  # 1 MiB: below this a file is neither worth a per-file swarm nor identifiable by sha256
TORRENT_OVERSIZE_MESSAGE = "the .torrent is over the 3 MB upload limit"  # the one message for that
SUBMIT_OVERSIZE_MESSAGE = "the submission is too large because of the number of files"
CACHE_DIR = os.environ.get("PF_CACHE") or os.path.expanduser("~/.cache/pirateface")  # noqa: PTH111  # pathlib slows every Python startup
SEEDS = os.environ.get("PIRATEFACE_SEEDS") or os.path.expanduser("~/pirateface-seeds")  # noqa: PTH111  # links and .torrent files
# No inbound: bind localhost only; explicit PF_LISTEN still wins.
SWARM_NO_INCOMING = flag("PF_NO_INCOMING")
_LISTEN_OVERRIDE = os.environ.get("PF_LISTEN")
LISTEN = _LISTEN_OVERRIDE or ("127.0.0.1:0,[::1]:0" if SWARM_NO_INCOMING else "0.0.0.0:0,[::]:0")

# Parsed here, at every Python start (this module is imported by pirateface.pth), so a bad value must
# never raise: that turns one mistyped environment variable into a traceback out of every Python process
# on the machine. An unparseable one falls back to its default and is reported by pf when it uses it.
_TIMEOUT_ERROR = None


def _seconds(name, default):
    """The float seconds in the environment variable name, or its default when the value is not a number.

    A negative or non-finite value is refused the same way: it would make every wait expire at once.
    The first refusal is kept in _TIMEOUT_ERROR for pf to report.
    """
    global _TIMEOUT_ERROR
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or not (0 < value < float("inf")):
        if _TIMEOUT_ERROR is None:
            _TIMEOUT_ERROR = f"{name}: use a positive number of seconds (got {raw!r})"
        return default
    return value


METADATA_TIMEOUT = _seconds("PF_METADATA_TIMEOUT", 30.0)
STALL_TIMEOUT = _seconds("PF_STALL_TIMEOUT", 60.0)
PF_ONLY_STALL_TIMEOUT = _seconds("PF_ONLY_STALL_TIMEOUT", 600.0)
MIN_RATE_BPS = 20 * 1024  # a slower download is stuck; downloads that run at the same time share this


def _count(name, default):
    """The whole number >= 0 in the environment variable name, or its default when it is not one.

    Refused the same way as _seconds: kept in _TIMEOUT_ERROR, never raised.
    """
    global _TIMEOUT_ERROR
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = -1
    if value < 0:
        if _TIMEOUT_ERROR is None:
            _TIMEOUT_ERROR = f"{name}: use a whole number, 0 or more (got {raw!r})"
        return default
    return value


# smart-seed: a planned model whose fetch fails this many times in a row without downloading a byte is parked for
# STALL_PARK_SECONDS: decide() passes over it, so the budget it reserves goes to models that arrive. A failure counts
# only when pf is online (runner._count_stalls), so an outage parks nothing.
STALL_PARK_AFTER = _count("PF_STALL_PARK_AFTER", 3)  # 0 turns parking off
STALL_PARK_SECONDS = _seconds("PF_STALL_PARK_SECONDS", 6 * 3600.0)
TIMEOUT_ERROR = _TIMEOUT_ERROR


_ENV_RATE = os.environ.get("PF_MAX_UPLOAD_RATE")
SWARM_UPLOAD_RATE = 0
SWARM_UPLOAD_RATE_ERROR = None
if _ENV_RATE is not None:
    # Decimal MB/s as libtorrent's bytes per second, refusing what libtorrent would silently clamp to unlimited.
    try:
        _rate_bytes = int(float(_ENV_RATE) * 1_000_000)
    except (ValueError, OverflowError):
        _rate_bytes = 0
    if 1 <= _rate_bytes <= 2**31 - 1:
        SWARM_UPLOAD_RATE = _rate_bytes
    else:
        SWARM_UPLOAD_RATE_ERROR = (
            "PF_MAX_UPLOAD_RATE: use a rate between 1 byte/s and 2147 MB/s "
            f"(decimal MB/s, e.g. 5 for 5 MB/s; got {_ENV_RATE!r})"
        )


# The swarm's rate caps in bytes per second; 0 is unlimited. `pf download --max-upload-rate / --max-download-rate`
# set them, and `--no-upload` sets SWARM_NO_UPLOAD, before the libtorrent session exists. The environment provides
# the same defaults for hook-mode sessions, where no CLI flags are parsed; explicit CLI flags override them.
SWARM_DOWNLOAD_RATE = 0
# Share nothing meaningful while downloading (libtorrent has no true zero: the session uploads at a byte a second).
SWARM_NO_UPLOAD = flag("PF_NO_UPLOAD")
# Disable DHT and peer exchange (PEX); trackers and web seeds remain available.
SWARM_NO_DHT = flag("PF_NO_DHT")
if SWARM_NO_UPLOAD and SWARM_UPLOAD_RATE and not SWARM_UPLOAD_RATE_ERROR:
    SWARM_UPLOAD_RATE_ERROR = "PF_NO_UPLOAD can't be combined with PF_MAX_UPLOAD_RATE"
