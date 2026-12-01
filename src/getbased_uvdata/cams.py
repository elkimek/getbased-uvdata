"""CAMS Atmosphere Data Store pull + in-memory grid index.

The CDS-API is queue-based: we submit a retrieve job, poll, then
download a netCDF. That's too slow for per-request use, so this module
runs on a background schedule, grabbing the latest forecast every
`CAMS_PULL_INTERVAL_SEC` seconds. The HTTP layer reads from the
in-memory grid via `lookup()` — bilinear interpolation per coord, no
network on the request hot path.

What we pull from CAMS:
  • total_column_ozone          → Dobson Units (drives UVB transmission)
  • total_aerosol_optical_depth → 550 nm AOD (modulates UVA/UVB scatter)
  • uv biologically effective dose (total + clear sky) → direct CAMS UVI
  • particulate_matter_2.5um    → surface PM2.5, µg/m³
  • particulate_matter_10um     → surface PM10, µg/m³

The direct CAMS erythemal-dose fields are the primary UVI anchor. The
local spectrum reconstruction remains useful for wavelength-resolved
wellness channels, but it no longer invents the headline UVI from only
ozone and aerosol inputs.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# Active staging directory basenames currently in use by an in-flight pull
# thread. Prevents periodic sweeps during retries from deleting a live
# directory if a prior pull timed out and is still winding down.
_ACTIVE_STAGING_LOCK = threading.Lock()
_ACTIVE_STAGING_DIRS: set[str] = set()

# Staging dir prefix used for CDS retrieve unzip work. Stable so the
# startup sweep can recognize our orphans without touching unrelated
# files in the cache volume. Lives under `cache_dir` (persistent
# volume) rather than the default `/tmp` (container writable layer) —
# the latter caused 14 GB of orphan netCDFs to accumulate in production
# when uvdata was SIGKILL'd mid-retrieve before TemporaryDirectory's
# finalizer could run, eventually filling the host disk and wedging
# the colocated evolu-relay's SQLite writes.
_PULL_STAGING_PREFIX = "cams-stage-"

# Variables we ask CAMS for. Names match the CDS-API short-name table for
# the CAMS global atmospheric composition forecast product. Adjust if
# Copernicus renames them — they re-key occasionally.
#
# UV-math drivers: total column ozone (DU) + aerosol optical depth.
# Particulate AQ (PM2.5/PM10) replaces Open-Meteo's AQI — CAMS is the
# actual upstream Open-Meteo wraps for these, so we save a hop and
# get the original satellite-assimilated values.
#
# We DON'T fetch UV spectra / surface UV irradiance from CAMS-McRad —
# that product is gated behind pre-registered locations + queue-based
# file delivery, which doesn't fit a synchronous per-coord API. The
# /spectrum endpoint runs Bird-Riordan + Bass-Paur server-side, fed
# the real ozone DU + AOD from this pull, which gets us close enough
# without the architectural mismatch.
#
# NO2, SO2, CO, surface ozone are NOT available on this dataset at
# single-level — CAMS silently drops them from the response. They
# live in the regional `cams-european-air-quality-forecasts` (Europe
# only) or require a model_level=60 parameter (heavyweight 3D query).
# Phase-2 candidate; for now Open-Meteo's AQI endpoint covers these.
_CAMS_DATASET = "cams-global-atmospheric-composition-forecasts"
_CAMS_VARIABLES = [
    "total_column_ozone",
    "total_aerosol_optical_depth_550nm",
    "uv_biologically_effective_dose",
    "uv_biologically_effective_dose_clear_sky",
    "particulate_matter_2.5um",
    "particulate_matter_10um",
]


def _redact_secrets(s: str) -> str:
    """Strip live CAMS_API_KEY / GETBASED_UVDATA_BEARER values from a
    string before it lands in /healthz, response headers, or stdout.

    cdsapi exception strings can include the request URL with the API
    key embedded in the path / Authorization header; FastAPI exception
    handlers can include the bearer when validation rejects an Authn
    header. Replace either with `<redacted>` so the unauthenticated
    /healthz response and X-Cams-Last-Error header don't side-channel
    them out.
    """
    if not s:
        return s
    for env_var in ("CAMS_API_KEY", "GETBASED_UVDATA_BEARER"):
        v = os.environ.get(env_var, "").strip()
        if v and len(v) >= 8:
            s = s.replace(v, f"<{env_var}-redacted>")
    return s


@dataclass
class GridSnapshot:
    """One CAMS pull, indexed for O(1) bilinear lookup.

    Optional AQ fields default to None when the operator pulls a
    legacy snapshot from disk (pre-AQ schema). Lookups gracefully skip
    missing fields rather than crashing, so a smooth migration path
    exists across version bumps.
    """

    pulled_at: float  # epoch seconds
    valid_from: float  # forecast valid period start
    valid_to: float  # forecast valid period end
    times: np.ndarray  # (T,) — epoch seconds for each forecast hour
    lats: np.ndarray  # (LAT,) — descending (CAMS convention)
    lons: np.ndarray  # (LON,) — typically -180..180
    ozone_du: np.ndarray  # (T, LAT, LON) — Dobson Units
    aod_550: np.ndarray  # (T, LAT, LON) — unitless
    uv_index: np.ndarray | None = None  # (T, LAT, LON) — CAMS total-sky UVI
    uv_index_clear_sky: np.ndarray | None = None  # (T, LAT, LON) — CAMS clear-sky UVI
    pm2_5: np.ndarray | None = None  # (T, LAT, LON) — µg/m³
    pm10: np.ndarray | None = None  # (T, LAT, LON) — µg/m³
    no2: np.ndarray | None = None  # (T, LAT, LON) — µg/m³ (converted from kg/m³)
    so2: np.ndarray | None = None  # (T, LAT, LON) — µg/m³
    co: np.ndarray | None = None  # (T, LAT, LON) — µg/m³
    o3_surface: np.ndarray | None = None  # (T, LAT, LON) — µg/m³ (tropospheric)

    def lookup(self, lat: float, lon: float, when_epoch: float) -> dict[str, float | bool | None]:
        """Bilinear-interpolate the grid at (lat, lon, time). Returns {ozoneDU, aod}.

        Time axis snaps to the nearest forecast hour (CAMS leadtimes are
        already 1-hour-granular). Spatial axes interpolate between the
        four corner cells — at 0.4° resolution that's ~44 km error if
        we picked just the nearest cell, vs ~5 km when bilinear weighs
        the corners by Euclidean fraction. Material near coastlines and
        topographic boundaries where ozone/AOD gradients are steep.
        """
        # ── time axis (nearest forecast hour) ────────────────────────
        time_in_range = bool(self.times[0] <= when_epoch <= self.times[-1])
        if not time_in_range:
            ti = 0 if when_epoch < self.times[0] else len(self.times) - 1
        else:
            right = int(np.searchsorted(self.times, when_epoch, side="left"))
            if right <= 0:
                ti = 0
            elif right >= len(self.times):
                ti = len(self.times) - 1
            else:
                left = right - 1
                ti = (
                    left
                    if abs(when_epoch - float(self.times[left]))
                    <= abs(float(self.times[right]) - when_epoch)
                    else right
                )

        # ── longitude wrap to the grid's domain ──────────────────────
        # Only wrap by ±360° when that brings the point closer to the grid's
        # longitude span (e.g. a 0..360 global grid queried with -180..180).
        # Blindly adding/subtracting 360° on a regional bbox would snap an
        # out-of-box west longitude to the east edge (and vice versa).
        lon_min, lon_max = float(self.lons.min()), float(self.lons.max())

        def _lon_dist(candidate: float) -> float:
            if candidate < lon_min:
                return lon_min - candidate
            if candidate > lon_max:
                return candidate - lon_max
            return 0.0

        lon_wrapped = min((lon, lon + 360.0, lon - 360.0), key=_lon_dist)

        # ── bilinear over the 2x2 cell containing (lat, lon) ─────────
        # CAMS lats descend (90 → -90), so np.searchsorted on REVERSED
        # lats finds the upper edge; map back to the original index.
        # If outside the grid's bounding box, fall back to nearest cell.
        if lat > self.lats[0] or lat < self.lats[-1]:
            li = int(np.argmin(np.abs(self.lats - lat)))
            out = self._cell(ti, li, self._nearest_lon_idx(lon_wrapped))
            out["_camsTimeInRange"] = time_in_range
            out["_camsValidTime"] = float(self.times[ti])
            return out
        if lon_wrapped < self.lons[0] or lon_wrapped > self.lons[-1]:
            gi = int(np.argmin(np.abs(self.lons - lon_wrapped)))
            out = self._cell(ti, self._nearest_lat_idx(lat), gi)
            out["_camsTimeInRange"] = time_in_range
            out["_camsValidTime"] = float(self.times[ti])
            return out

        # Find the two grid lines that bracket the point. For a degenerate
        # 1-row or 1-column grid (test fixtures, regional pulls), fall back
        # to nearest-cell — bilinear math collapses to identity anyway.
        if len(self.lats) < 2 or len(self.lons) < 2:
            out = self._cell(ti, self._nearest_lat_idx(lat), self._nearest_lon_idx(lon_wrapped))
            out["_camsTimeInRange"] = time_in_range
            out["_camsValidTime"] = float(self.times[ti])
            return out
        diffs = np.abs(self.lats - lat)
        li_a, li_b = sorted(np.argsort(diffs)[:2].tolist())

        gi_diffs = np.abs(self.lons - lon_wrapped)
        gi_a, gi_b = sorted(np.argsort(gi_diffs)[:2].tolist())

        # Fractional weights — closer cell carries more weight.
        lat_a, lat_b = float(self.lats[li_a]), float(self.lats[li_b])
        lon_a, lon_b = float(self.lons[gi_a]), float(self.lons[gi_b])
        w_lat = 0.5 if lat_a == lat_b else (lat - lat_a) / (lat_b - lat_a)
        w_lon = 0.5 if lon_a == lon_b else (lon_wrapped - lon_a) / (lon_b - lon_a)
        # Clamp to [0,1] in case lat == grid edge and rounding pushes it
        # microscopically out of range.
        w_lat = max(0.0, min(1.0, w_lat))
        w_lon = max(0.0, min(1.0, w_lon))

        def _bilin(arr: np.ndarray) -> float | None:
            corners = (
                ((1.0 - w_lat) * (1.0 - w_lon), float(arr[ti, li_a, gi_a])),
                ((1.0 - w_lat) * w_lon, float(arr[ti, li_a, gi_b])),
                (w_lat * (1.0 - w_lon), float(arr[ti, li_b, gi_a])),
                (w_lat * w_lon, float(arr[ti, li_b, gi_b])),
            )
            total = 0.0
            for weight, val in corners:
                if weight == 0.0:
                    continue
                if not np.isfinite(val):
                    return None
                total += weight * val
            return total if np.isfinite(total) else None

        out: dict[str, float | bool | None] = {
            "ozoneDU": _bilin(self.ozone_du),
            "aod": _bilin(self.aod_550),
        }
        if self.uv_index is not None:
            out["uvIndexCams"] = _bilin(self.uv_index)
        if self.uv_index_clear_sky is not None:
            out["uvClearSkyCams"] = _bilin(self.uv_index_clear_sky)
        for key, arr in self._aq_arrays():
            if arr is not None:
                out[key] = _bilin(arr)
        out["_camsTimeInRange"] = time_in_range
        out["_camsValidTime"] = float(self.times[ti])
        return out

    def _cell(self, ti: int, li: int, gi: int) -> dict[str, float | bool | None]:
        def _val(arr: np.ndarray) -> float | None:
            v = float(arr[ti, li, gi])
            return v if np.isfinite(v) else None

        out: dict[str, float | bool | None] = {
            "ozoneDU": _val(self.ozone_du),
            "aod": _val(self.aod_550),
        }
        if self.uv_index is not None:
            out["uvIndexCams"] = _val(self.uv_index)
        if self.uv_index_clear_sky is not None:
            out["uvClearSkyCams"] = _val(self.uv_index_clear_sky)
        for key, arr in self._aq_arrays():
            if arr is not None:
                out[key] = _val(arr)
        return out

    def _aq_arrays(self) -> list[tuple[str, np.ndarray | None]]:
        """Iterable of optional air-quality fields paired with their
        public response key. Centralises the field roster so the two
        lookup paths (bilinear + nearest) share the same coverage."""
        return [
            ("pm25", self.pm2_5),
            ("pm10", self.pm10),
            ("no2", self.no2),
            ("so2", self.so2),
            ("co", self.co),
            ("o3Surface", self.o3_surface),
        ]

    def _nearest_lat_idx(self, lat: float) -> int:
        return int(np.argmin(np.abs(self.lats - lat)))

    def _nearest_lon_idx(self, lon: float) -> int:
        return int(np.argmin(np.abs(self.lons - lon)))


def _consume_abandoned_pull(task: asyncio.Task[GridSnapshot]) -> None:
    """Retrieve any exception on an abandoned pull task so asyncio does not
    emit an unhandled-task-exception warning if the thread fails later."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug(
            "Abandoned CAMS pull eventually failed: %s",
            _redact_secrets(f"{type(exc).__name__}: {exc}"),
        )


class CamsCache:
    """Holds the latest grid snapshot, refreshed on a background task.

    Threading model: the background pull writes to `_snapshot` under a
    lock; readers grab the reference (atomic) and the snapshot itself is
    immutable, so no read lock is needed.

    Persistence: when `cache_dir` is set, the snapshot is saved as an
    npz on every successful pull and reloaded on startup so a process
    restart doesn't fall through to 503 for 30 s – 5 min while CDS
    queues the first request. Stale-on-disk snapshots are still loaded;
    `is_stale` reflects their age the same way fresh-pull snapshots do.
    """

    SNAPSHOT_FILENAME = "cams-snapshot.npz"
    # Reuse a timed-out pull task up to this many consecutive timeouts before
    # abandoning it. Prevents overlapping 500 MB downloads when CDS is merely
    # slow, while ensuring a permanently wedged socket cannot freeze refreshes
    # for the lifetime of the process.
    _MAX_PULL_TASK_TIMEOUTS = 2
    # Hard cap on total live pull threads (active + abandoned) so repeated
    # stalls cannot exhaust disk, RAM, or threadpool workers.
    _MAX_IN_FLIGHT_PULLS = 2

    def __init__(self, cache_dir: str | None = None) -> None:
        self._snapshot: GridSnapshot | None = None
        self._lock = asyncio.Lock()
        self._pull_task: asyncio.Task[GridSnapshot] | None = None
        self._pull_task_timeouts: int = 0
        self._in_flight_lock = threading.Lock()
        self._in_flight_threads: int = 0
        self._last_error: str | None = None
        self._last_pull_attempt: float = 0.0
        # Lifetime counters surfaced on /metrics so monitors can alert
        # on sustained failure (the boolean is_stale only flips after
        # 24h; the counter triggers immediately).
        self.pull_attempts: int = 0
        self.pull_successes: int = 0
        self.pull_failures: int = 0
        self._cache_dir = cache_dir
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
            _sweep_stale_staging(cache_dir)
            self._try_load_from_disk()

    @property
    def snapshot(self) -> GridSnapshot | None:
        return self._snapshot

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def is_stale(self) -> bool:
        if self._snapshot is None:
            return True
        # Snapshot considered stale when the underlying forecast has aged
        # past 24h (CAMS publishes every 12h; 24h covers a missed pull).
        return (time.time() - self._snapshot.pulled_at) > 86400

    async def refresh(self) -> bool:
        async with self._lock:
            self._last_pull_attempt = time.time()
            self.pull_attempts += 1
            try:
                # Bound the CDS-API call so a hung pull doesn't wedge the
                # background loop forever (no failures counted, no
                # retries fired). Default 10 min — covers the worst-case
                # CDS queue we've seen, well below any operator's idea
                # of "too slow." Reuse an in-flight worker task if a prior
                # attempt timed out so retries never stack concurrent pulls.
                timeout = float(os.environ.get("CAMS_PULL_TIMEOUT_SEC", "600"))
                if self._pull_task is None:
                    with self._in_flight_lock:
                        if self._in_flight_threads >= self._MAX_IN_FLIGHT_PULLS:
                            raise RuntimeError(
                                f"Refusing to start CAMS pull: {self._in_flight_threads} "
                                "pull threads are still running"
                            )
                        self._in_flight_threads += 1

                    def _run_pull() -> GridSnapshot:
                        try:
                            return _pull_cams_blocking(self._cache_dir)
                        finally:
                            with self._in_flight_lock:
                                self._in_flight_threads -= 1

                    self._pull_task = asyncio.create_task(asyncio.to_thread(_run_pull))
                    self._pull_task_timeouts = 0
                try:
                    snap = await asyncio.wait_for(asyncio.shield(self._pull_task), timeout=timeout)
                except TimeoutError:
                    self._pull_task_timeouts += 1
                    if self._pull_task_timeouts >= self._MAX_PULL_TASK_TIMEOUTS:
                        # Abandon a persistently wedged pull so the next retry
                        # spawns a fresh pull (up to _MAX_IN_FLIGHT_PULLS total).
                        abandoned = self._pull_task
                        self._pull_task = None
                        self._pull_task_timeouts = 0
                        abandoned.add_done_callback(_consume_abandoned_pull)
                        abandoned.cancel()
                    raise
                self._pull_task = None
                self._pull_task_timeouts = 0
                self._snapshot = snap
                self._last_error = None
                self.pull_successes += 1
                logger.info(
                    "CAMS pull OK: %s timesteps, %s lats, %s lons",
                    len(snap.times),
                    len(snap.lats),
                    len(snap.lons),
                )
                if self._cache_dir:
                    try:
                        self._save_to_disk(snap)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("Snapshot persist failed: %s", _redact_secrets(str(e)))
                return True
            except Exception as e:  # noqa: BLE001 — we WANT to keep serving stale on failure
                if self._pull_task is not None and self._pull_task.done():
                    self._pull_task = None
                    self._pull_task_timeouts = 0
                # Redact secrets BEFORE storing or logging — cdsapi
                # exception messages can contain a credential-bearing URL.
                # cdsapi-style errors have a documented history of
                # including the request URL with the API key embedded
                # in their .args; keep them out of unauthenticated
                # observability surfaces.
                self._last_error = _redact_secrets(f"{type(e).__name__}: {e}")
                self.pull_failures += 1
                logger.error("CAMS pull failed: %s", self._last_error)
                return False

    # ── Disk persistence ─────────────────────────────────────────────

    def _disk_path(self) -> str:
        return os.path.join(self._cache_dir or ".", self.SNAPSHOT_FILENAME)

    def _save_to_disk(self, snap: GridSnapshot) -> None:
        """Persist the snapshot as an npz so the next process boot can
        warm-start instead of waiting for CDS to queue a fresh request.

        np.savez owns the file handle (no manual `with open()` wrap) so
        the ZipFile inside savez can flush its central directory before
        the underlying file closes — passing our own handle had a
        documented "I/O on closed file" failure mode on some numpy +
        filesystem combinations. We let savez add its `.npz` suffix to
        the temp name, then rename to the canonical filename atomically.
        """
        path = self._disk_path()
        tmp_base = path + ".tmp"  # savez appends .npz → tmp_base.npz
        tmp_full = tmp_base + ".npz"
        payload: dict[str, np.ndarray] = {
            "pulled_at": np.float64(snap.pulled_at),
            "valid_from": np.float64(snap.valid_from),
            "valid_to": np.float64(snap.valid_to),
            "times": snap.times,
            "lats": snap.lats,
            "lons": snap.lons,
            "ozone_du": snap.ozone_du,
            "aod_550": snap.aod_550,
        }
        # AQ fields are optional — only persist when present so older
        # snapshots remain compatible with newer code that gates on
        # `key in archive` instead of unconditional reads.
        for name, arr in (
            ("uv_index", snap.uv_index),
            ("uv_index_clear_sky", snap.uv_index_clear_sky),
            ("pm2_5", snap.pm2_5),
            ("pm10", snap.pm10),
            ("no2", snap.no2),
            ("so2", snap.so2),
            ("co", snap.co),
            ("o3_surface", snap.o3_surface),
        ):
            if arr is not None:
                payload[name] = arr
        np.savez_compressed(tmp_base, **payload)
        os.replace(tmp_full, path)
        logger.info("Snapshot persisted to %s (%d AQ fields)", path, len(payload) - 8)

    def _try_load_from_disk(self) -> None:
        """Best-effort load of a previous snapshot at startup. Failure
        is logged + swallowed; the background pull will refresh anyway."""
        path = self._disk_path()
        if not os.path.exists(path):
            return
        try:
            with np.load(path, allow_pickle=False) as data:

                def _grid(key: str) -> np.ndarray:
                    # Persisted snapshots from older releases may be float64.
                    # Normalizing them on load halves steady-state RAM without
                    # changing any response field or interpolation behavior at
                    # meaningful atmospheric precision.
                    return np.asarray(data[key], dtype=np.float32)

                def _opt(key: str) -> np.ndarray | None:
                    # `key in data` is supported on NpzFile but cheap to be
                    # defensive — older snapshots predate optional fields.
                    return _grid(key) if key in data.files else None

                self._snapshot = GridSnapshot(
                    pulled_at=float(data["pulled_at"]),
                    valid_from=float(data["valid_from"]),
                    valid_to=float(data["valid_to"]),
                    times=np.asarray(data["times"], dtype=float),
                    lats=np.asarray(data["lats"], dtype=np.float32),
                    lons=np.asarray(data["lons"], dtype=np.float32),
                    ozone_du=_grid("ozone_du"),
                    aod_550=_grid("aod_550"),
                    uv_index=_opt("uv_index"),
                    uv_index_clear_sky=_opt("uv_index_clear_sky"),
                    pm2_5=_opt("pm2_5"),
                    pm10=_opt("pm10"),
                    no2=_opt("no2"),
                    so2=_opt("so2"),
                    co=_opt("co"),
                    o3_surface=_opt("o3_surface"),
                )
            age_h = (time.time() - self._snapshot.pulled_at) / 3600
            logger.info(
                "Loaded snapshot from disk: %.1f h old, %s timesteps",
                age_h,
                len(self._snapshot.times),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to load snapshot from %s: %s", path, e)


def _sweep_stale_staging(cache_dir: str) -> None:
    """Remove any orphan `cams-stage-*` dirs from a previous ungraceful
    shutdown. Safe at startup — no other process can be using them
    because we just booted. Bounded I/O: the volume only ever holds
    one staging dir at a time during normal operation."""
    try:
        entries = os.listdir(cache_dir)
    except OSError:
        return
    removed = 0
    failed = 0
    for name in entries:
        if not name.startswith(_PULL_STAGING_PREFIX):
            continue
        with _ACTIVE_STAGING_LOCK:
            if name in _ACTIVE_STAGING_DIRS:
                continue
        path = os.path.join(cache_dir, name)
        # No ignore_errors=True — we want exceptions to surface so the
        # except below can log them AND so removed only counts actual
        # successes (else "Swept N" lies when rmtree silently failed).
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError as e:
            failed += 1
            logger.warning("Failed to sweep stale staging dir %s: %s", path, e)
    if removed or failed:
        logger.info(
            "Staging sweep: %d removed, %d failed (in %s)",
            removed,
            failed,
            cache_dir,
        )


def _pull_cams_blocking(cache_dir: str | None = None) -> GridSnapshot:
    """Synchronous CAMS retrieve via the CDS-API. Run from a worker thread.

    `cache_dir` (when set) is used as the parent for the staging
    `TemporaryDirectory` so the unzipped netCDF lands on the persistent
    volume instead of the container writable layer. The `with` block
    still removes it on normal exit; the cache_dir placement only
    matters when the worker is killed (SIGKILL/OOM) before the
    finalizer runs — orphans then accumulate in a monitored volume
    and are cleaned up by `_sweep_stale_staging` at next startup,
    rather than silently bloating the container's overlay."""
    import cdsapi  # heavy import deferred to first pull
    import xarray as xr

    api_url = os.environ.get("CAMS_API_URL", "https://ads.atmosphere.copernicus.eu/api")
    api_key = os.environ.get("CAMS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "CAMS_API_KEY is not set. Register at "
            "https://ads.atmosphere.copernicus.eu and put your key in .env."
        )

    bbox = os.environ.get("CAMS_BBOX", "90,-180,-90,180")
    try:
        north, west, south, east = (float(x) for x in bbox.split(","))
    except ValueError as e:
        raise RuntimeError(f"CAMS_BBOX must be 'N,W,S,E' degrees; got {bbox!r}") from e

    client = cdsapi.Client(url=api_url, key=api_key, quiet=True, verify=True, timeout=60)

    # Forecast leadtime hours: 0..N where N = CAMS_FORECAST_HORIZON_HOURS
    # (default 120, max 120 — CAMS daily 00:00 cycle). Hourly through
    # the first 24h matches Open-Meteo's hourly resolution; 3-hourly
    # beyond that keeps payload manageable while still tracking the
    # diurnal cycle (~10-15 DU swing on ozone). App-side
    # `nearestHourIndex` snaps any in-between timestamp to the closest
    # available step.
    horizon_hours = int(os.environ.get("CAMS_FORECAST_HORIZON_HOURS", "120"))
    horizon_hours = max(24, min(120, horizon_hours))
    leadtimes_set: set[int] = set(range(25))
    leadtimes_set.update(range(27, horizon_hours + 1, 3))
    leadtimes = [str(h) for h in sorted(leadtimes_set)]

    # CAMS publishes forecasts up to ~5 days ahead of the current
    # real-world date, but the daily 00:00 UTC cycle isn't ready
    # immediately — there's a ~6-12h publication lag, during which
    # ADS rejects requests carrying TODAY's date with a generic
    # `400 invalid combination of values` (the actual reason — date
    # out of valid range — is hidden in the schema's `date` enum
    # under the constraints endpoint). Default to (UTC today - 1 day)
    # so we always sit safely inside the published window. Yesterday's
    # forecast still gives 4-5 days of forward coverage which is
    # enough for everything the consumer renders. Operators can
    # override with `CAMS_DATE_OVERRIDE=YYYY-MM-DD` for backfills
    # or smoke testing against a specific known-good past date.
    requested_date = os.environ.get("CAMS_DATE_OVERRIDE", "").strip() or _yesterday_utc_iso()

    # Keys match the new ADS portal contract directly. The legacy
    # cdsapi `format` key passes through `ecmwf-datastores-client`'s
    # compatibility shim, which on CAMS Atmospheric Composition
    # Forecasts auto-rewrote `format: 'netcdf_zip'` to
    # `data_format: 'netcdf'` AND injected `grid: [0.4, 0.4]` — the
    # combination ADS rejected with HTTP 400 "invalid combination of
    # values" (CAMS forecast products have a fixed native grid; an
    # explicit `grid` field is invalid for this dataset). Using the
    # ADS-native `data_format` key bypasses the shim. Scalar values
    # (`time`, `type`) are wrapped in lists to match what the ADS
    # form emits, since the shim's list-coercion path is the same
    # one that injected `grid`.
    request = {
        "variable": _CAMS_VARIABLES,
        "date": requested_date,
        "time": ["00:00"],  # most recent run; CDS auto-selects the published cycle
        "leadtime_hour": leadtimes,
        "type": ["forecast"],
        "data_format": "netcdf_zip",
        "area": [north, west, south, east],
    }

    with tempfile.TemporaryDirectory(prefix=_PULL_STAGING_PREFIX, dir=cache_dir) as td:
        stage_name = os.path.basename(td)
        with _ACTIVE_STAGING_LOCK:
            _ACTIVE_STAGING_DIRS.add(stage_name)
        try:
            out = Path(td) / "cams.bin"
            client.retrieve(_CAMS_DATASET, request, str(out))
            # CDS may return a raw .nc OR a zip wrapping one or more .nc
            # files (depends on dataset config + format param). Detect the
            # magic bytes and extract before xarray tries to open. Without
            # this, an `xr.open_dataset(zip)` call fails with the unhelpful
            # "did not find a match in any of xarray's currently installed
            # IO backends" error.
            nc_path = _materialize_netcdf(out, td)
            # cache=False is essential on the global grid: xarray must not retain
            # a second decoded copy of each field after we normalize it to
            # float32 below. Keeping both float64/raw and float32 grids was the
            # source of the production 1.5 GiB cgroup OOM loop.
            with xr.open_dataset(nc_path, decode_times=True, engine="netcdf4", cache=False) as ds:
                # Variable rename: CDS short names are stable but verbose; map to
                # our internal keys here so the rest of the code stays clean.
                var_map = {
                    "gtco3": "ozone_du",  # current CAMS short name (since 2023)
                    "tco3": "ozone_du",  # legacy short name
                    "go3": "ozone_du",  # alternate name some products use
                    "aod550": "aod_550",
                    "aod_550": "aod_550",  # already-correct passthrough
                    "t550aer": "aod_550",
                    "tau_550": "aod_550",  # forecast-product variant
                    "uvbed": "uv_bed",
                    "uv_biologically_effective_dose": "uv_bed",
                    "uvbedcs": "uv_bed_clear_sky",
                    "uv_biologically_effective_dose_clear_sky": "uv_bed_clear_sky",
                    # Air-quality (surface) — CAMS short names are stable for
                    # the AQ fields. Add aliases as Copernicus rotates them.
                    "pm2p5": "pm2_5",
                    "pm2_5": "pm2_5",
                    "pm10": "pm10",
                    "no2": "no2",
                    "so2": "so2",
                    "co": "co",
                    # Surface ozone (tropospheric) shares its short-name with
                    # total-column in some legacy products; the dataset variant
                    # we request keeps them disambiguated. If `go3` already got
                    # routed to ozone_du above, this branch is never hit.
                    "o3": "o3_surface",
                }
                renamed = {}
                for cds_name, our_name in var_map.items():
                    if cds_name in ds and cds_name != our_name:
                        renamed[cds_name] = our_name
                if renamed:
                    ds = ds.rename(renamed)

                if "ozone_du" not in ds or "aod_550" not in ds:
                    raise RuntimeError(
                        f"CAMS response missing expected variables. Got: {list(ds.data_vars)}"
                    )

                # CAMS units are kg/m² for total column ozone — convert to DU.
                # 1 DU = 2.1414e-5 kg/m² (NIST). So DU = ozone_kgm2 / 2.1414e-5.
                # If CAMS already returned DU (depends on dataset config) skip.
                # Squeeze ALL singleton dims (forecast/reference axes that drop
                # in when `time:'00:00'` is specified once); leaves us with
                # (T, LAT, LON) regardless of how many wrap dimensions CDS chose
                # to add. Without this an arbitrary singleton axis breaks the
                # (T, LAT, LON) assumption downstream.
                ozone = np.asarray(np.squeeze(ds["ozone_du"].values), dtype=np.float32)
                if ozone.ndim != 3:
                    raise RuntimeError(
                        f"CAMS ozone_du array has unexpected shape {ozone.shape} after squeeze; expected (T, LAT, LON)"
                    )
                units = ds["ozone_du"].attrs.get("units", "").lower()
                if "kg" in units:
                    if not ozone.flags.writeable:
                        ozone = ozone.copy()
                    ozone /= np.float32(2.1414e-5)

                aod = np.asarray(np.squeeze(ds["aod_550"].values), dtype=np.float32)
                if aod.ndim != 3:
                    raise RuntimeError(
                        f"CAMS aod_550 array has unexpected shape {aod.shape} after squeeze; expected (T, LAT, LON)"
                    )

                def _uvi(name: str) -> np.ndarray | None:
                    """Convert CAMS erythemal dose rate (W/m²) to WHO UVI.

                    CAMS names these fields "dose" but documents them as an
                    instantaneous biologically effective dose *rate*. One UVI
                    unit is 0.025 W/m², hence the fixed x40 conversion.
                    """
                    if name not in ds:
                        return None
                    arr = np.asarray(np.squeeze(ds[name].values), dtype=np.float32)
                    if arr.ndim != 3:
                        raise RuntimeError(
                            f"CAMS {name} array has unexpected shape {arr.shape} after squeeze; "
                            "expected (T, LAT, LON)"
                        )
                    if not arr.flags.writeable:
                        arr = arr.copy()
                    arr *= np.float32(40.0)
                    # Missing/fill values occasionally decode as huge finite
                    # numbers. Treat physically impossible UVI as unavailable;
                    # the merge layer can retain Open-Meteo for those cells.
                    arr[~np.isfinite(arr)] = np.nan
                    arr[(arr < 0) | (arr > 40)] = np.nan
                    return arr

                uv_index = _uvi("uv_bed")
                uv_index_clear_sky = _uvi("uv_bed_clear_sky")

                # Air-quality fields. CAMS units for these are kg/m³ at the
                # surface; convert to µg/m³ (1 kg/m³ = 1e9 µg/m³). Missing
                # variables (older snapshots, partial pulls) stay None — the
                # consumer skips them gracefully. Unit detection pins to the
                # expected per-volume form; matching just `"kg"` would also
                # accept `kg/m²` (column burden) which would silently produce
                # nonsense if CAMS ever changed its product.
                _KG_VOLUME_UNITS = ("kg m**-3", "kg/m**3", "kg/m^3", "kg m^-3", "kg.m-3")

                def _aq(name: str) -> np.ndarray | None:
                    if name not in ds:
                        return None
                    arr = np.asarray(np.squeeze(ds[name].values), dtype=np.float32)
                    if arr.ndim != 3:
                        return None
                    units = ds[name].attrs.get("units", "").lower().replace(" ", "")
                    if any(u.replace(" ", "") in units for u in _KG_VOLUME_UNITS):
                        if not arr.flags.writeable:
                            arr = arr.copy()
                        arr *= np.float32(1e9)
                    elif "kg" in units:
                        # Unknown kg-based unit — skip the convert + warn. The
                        # raw value still flows through; downstream consumers
                        # can still detect anomalies via range checks.
                        logger.warning(
                            "CAMS field %s has unrecognised kg-based unit %r; leaving raw",
                            name,
                            units,
                        )
                    return arr

                pm2_5 = _aq("pm2_5")
                pm10 = _aq("pm10")
                no2 = _aq("no2")
                so2 = _aq("so2")
                co = _aq("co")
                o3_surface = _aq("o3_surface")

                # Time axis: CAMS uses CDS-MAGICS conventions — `valid_time` is
                # the per-step timestamp we want (= forecast_reference_time +
                # forecast_period). When a request fixes `time: 00:00` and asks
                # for N leadtimes, `valid_time` arrives shaped (1, N) instead of
                # (N,). Flatten to a 1-D array so downstream code can index with
                # `times[i]` without runtime shape surprises. Also collapse the
                # corresponding lead dimension on the data variables below.
                time_var = "valid_time" if "valid_time" in ds else "time"
                raw_times = ds[time_var].values
                times = (
                    np.asarray(raw_times)
                    .reshape(-1)
                    .astype("datetime64[s]")
                    .astype(np.int64)
                    .astype(float)
                )
                lats = ds["latitude"].values.astype(np.float32)
                lons = ds["longitude"].values.astype(np.float32)

                # Sort lats descending (CAMS convention) so np.argmin behaves.
                # The same flip must reach every (T, LAT, LON) data array — UV
                # drivers AND AQ fields — otherwise their index math diverges.
                if lats[0] < lats[-1]:
                    lats = lats[::-1]
                    ozone = ozone[:, ::-1, :]
                    aod = aod[:, ::-1, :]
                    if uv_index is not None:
                        uv_index = uv_index[:, ::-1, :]
                    if uv_index_clear_sky is not None:
                        uv_index_clear_sky = uv_index_clear_sky[:, ::-1, :]
                    if pm2_5 is not None:
                        pm2_5 = pm2_5[:, ::-1, :]
                    if pm10 is not None:
                        pm10 = pm10[:, ::-1, :]
                    if no2 is not None:
                        no2 = no2[:, ::-1, :]
                    if so2 is not None:
                        so2 = so2[:, ::-1, :]
                    if co is not None:
                        co = co[:, ::-1, :]
                    if o3_surface is not None:
                        o3_surface = o3_surface[:, ::-1, :]

                # Sort the time axis ascending so np.searchsorted in lookup() is
                # sound. With mixed 1h/3h leadtimes (cams.py request shape),
                # CAMS happens to return them in order today, but xarray's
                # coordinate handling isn't a contract we should rely on — a
                # silently-unsorted axis would corrupt every per-hour lookup
                # with no error surfacing.
                if not np.all(np.diff(times) >= 0):
                    order = np.argsort(times)
                    times = times[order]
                    ozone = ozone[order, :, :]
                    aod = aod[order, :, :]
                    if uv_index is not None:
                        uv_index = uv_index[order, :, :]
                    if uv_index_clear_sky is not None:
                        uv_index_clear_sky = uv_index_clear_sky[order, :, :]
                    if pm2_5 is not None:
                        pm2_5 = pm2_5[order, :, :]
                    if pm10 is not None:
                        pm10 = pm10[order, :, :]
                    if no2 is not None:
                        no2 = no2[order, :, :]
                    if so2 is not None:
                        so2 = so2[order, :, :]
                    if co is not None:
                        co = co[order, :, :]
                    if o3_surface is not None:
                        o3_surface = o3_surface[order, :, :]

                return GridSnapshot(
                    pulled_at=time.time(),
                    valid_from=float(times[0]),
                    valid_to=float(times[-1]),
                    times=times,
                    lats=lats,
                    lons=lons,
                    ozone_du=ozone,
                    aod_550=aod,
                    uv_index=uv_index,
                    uv_index_clear_sky=uv_index_clear_sky,
                    pm2_5=pm2_5,
                    pm10=pm10,
                    no2=no2,
                    so2=so2,
                    co=co,
                    o3_surface=o3_surface,
                )
        finally:
            with _ACTIVE_STAGING_LOCK:
                _ACTIVE_STAGING_DIRS.discard(stage_name)


def _yesterday_utc_iso() -> str:
    """UTC `today - 1 day`, our default CAMS request date.

    The CAMS forecast for "today" isn't usually published until 6-12h
    after 00:00 UTC; ADS rejects a same-day request with a generic
    `invalid combination of values` (the real reason — date out of
    enum — only surfaces via the `/constraints` endpoint). Anchoring
    the default one day back keeps us inside the published window
    regardless of where in the publication cycle we hit.
    """
    import datetime as dt

    return (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).strftime("%Y-%m-%d")


def _materialize_netcdf(downloaded: Path, work_dir: str) -> Path:
    """Return a path to a usable .nc file, unzipping if CDS gave us a zip.

    Magic bytes:
      • zip   → 50 4b 03 04
      • HDF5  → 89 48 44 46 (modern netCDF-4)
      • CDF   → 43 44 46 01 / 43 44 46 02 (classic netCDF-3)
    """
    import zipfile

    with downloaded.open("rb") as f:
        head = f.read(4)
    if head[:4] == b"PK\x03\x04":
        work_root = Path(work_dir).resolve()
        with zipfile.ZipFile(downloaded) as zf:
            nc_members = [n for n in zf.namelist() if n.lower().endswith(".nc")]
            if not nc_members:
                raise RuntimeError(f"CAMS zip contains no .nc file. Members: {zf.namelist()}")
            # CDS occasionally splits per-variable into separate .nc files.
            # Prefer the largest one (the merged forecast); the small ones
            # are typically per-step companions we don't need.
            target = max(
                nc_members,
                key=lambda n: zf.getinfo(n).file_size,
            )
            member_path = Path(target)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise RuntimeError(f"Unsafe member path in CAMS zip: {target!r}")
            extracted = Path(zf.extract(target, work_dir)).resolve()
            if not extracted.is_relative_to(work_root):
                raise RuntimeError(f"Extracted CAMS member escapes staging dir: {target!r}")
            # Drop the zip the moment its contents are extracted. Holding
            # zip + extracted netCDF + old snapshot simultaneously is what
            # blew the host disk past the 20 GB cap twice in 24 h
            # (May 4 20:20 + May 5 04:30 UTC) — peak transient was ~840 MB.
            # Deleting the zip drops it to ~534 MB. The extracted file in
            # work_dir is what the rest of the pipeline reads from.
            try:
                downloaded.unlink()
            except OSError:
                logger.warning("Failed to delete extracted zip %s", downloaded)
            return extracted
    if head[:4] in (b"\x89HDF", b"CDF\x01", b"CDF\x02"):
        return downloaded
    # Anything else: peek at the first few bytes to surface a useful
    # error. If CDS returned an HTML/JSON error page, we want the
    # message visible in the logs rather than xarray's generic
    # "no IO backend" failure.
    with downloaded.open("rb") as f:
        preview = f.read(512)
    raise RuntimeError(
        f"Downloaded CAMS file is not a netCDF or zip. First bytes: {head!r}. "
        f"Full content (truncated): {preview!r}"
    )


async def background_pull_loop(cache: CamsCache, interval_sec: int) -> None:
    """Refresh `cache` every `interval_sec` seconds, with exponential
    backoff retries on failure so a transient CDS hiccup doesn't leave
    the grid stale for the full 6-hour interval.

    Backoff: 60 s → 120 s → 240 s → 480 s → 960 s → 1800 s (cap).
    Resets to 60 s after a successful pull. Capped to never exceed the
    nominal interval so the schedule still moves forward.
    """
    INITIAL_BACKOFF_SEC = 60
    MAX_BACKOFF_SEC = min(1800, interval_sec)

    # Periodic stage sweep — clean up orphan cams-stage-* dirs left by
    # crashed refreshes WITHOUT waiting for a container restart. Without
    # this, an OOM/SIGKILL during extract leaves ~534 MB orphan that
    # accumulates with every subsequent refresh attempt until the next
    # container restart finally sweeps them. Cheap (one listdir per
    # interval).
    #
    # Placement note: deliberately fires BEFORE refresh, not after the
    # sleep. If a refresh crashes mid-extract, the orphan should be
    # cleared before the NEXT refresh's transient peak hits — not 6 h
    # later after the next sleep. The redundant sweep on boot (after
    # CamsCache.__init__ already swept) is a one-shot listdir and
    # bounded; trading it for crash-recovery promptness is the right
    # call.
    #
    # Emits a DEBUG line every iteration so liveness is observable even
    # when there's nothing to remove. _sweep_stale_staging itself only
    # logs at INFO when something was actually swept.
    def _sweep_now() -> None:
        # getattr-with-default keeps test fixtures (FakeCache mocks etc)
        # decoupled from this internal attribute. CamsCache always has it.
        cache_dir = getattr(cache, "_cache_dir", None)
        if not cache_dir:
            return
        logger.debug("Periodic stage sweep starting in %s", cache_dir)
        try:
            _sweep_stale_staging(cache_dir)
        except Exception as e:  # noqa: BLE001
            logger.warning("Periodic stage sweep failed: %s", e)

    # Initial pull on boot — server should serve real data ASAP. Failure
    # is logged but doesn't kill the process; reads return 503 (or serve
    # the persisted snapshot if one was loaded from disk) until a
    # successful pull lands.
    backoff = INITIAL_BACKOFF_SEC
    while True:
        _sweep_now()
        ok = await cache.refresh()
        if ok:
            await asyncio.sleep(interval_sec)
            backoff = INITIAL_BACKOFF_SEC
            continue
        # Failure path: short retry sleep with exponential backoff,
        # capped so we never block longer than the nominal interval.
        logger.warning(
            "CAMS pull failed; retrying in %d s (next backoff: %d s)",
            backoff,
            min(backoff * 2, MAX_BACKOFF_SEC),
        )
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_SEC)
