"""Audio fingerprinting + AcoustID verification.

Compares the actual audio content of files in the library against the
AcoustID/MusicBrainz database, so we can find tracks where the metadata
matches but the sound is wrong (fan-uploads, covers, live versions,
30-second previews, etc.).

Deliberately dependency-light: Chromaprint is called through ctypes and
decoding goes through the ffmpeg binary. The previous implementation
needed numpy plus the `acoustid` and `audioread` Python packages, which
made the import fail on a minimal deployment — and the pipeline swallowed
that ImportError, silently skipping verification entirely.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_LIB = None

#: Where distro packages and manual builds put libchromaprint.
_LIB_CANDIDATES = (
    "libchromaprint.so.1",
    "libchromaprint.so",
    os.path.expanduser("~/.local/bin/libchromaprint.so.1"),
    "/usr/lib/x86_64-linux-gnu/libchromaprint.so.1",
    "/usr/lib/libchromaprint.so.1",
    "/usr/local/lib/libchromaprint.so.1",
)

ACOUSTID_LOOKUP = "https://api.acoustid.org/v2/lookup"


def _load_lib():
    global _LIB
    if _LIB is not None:
        return _LIB
    errors = []
    for cand in (ctypes.util.find_library("chromaprint"),) + _LIB_CANDIDATES:
        if not cand:
            continue
        try:
            lib = ctypes.CDLL(cand, mode=ctypes.RTLD_GLOBAL)
        except OSError as e:
            errors.append(f"{cand}: {e}")
            continue
        _bind(lib)
        _LIB = lib
        return _LIB
    raise RuntimeError("libchromaprint not found (" + "; ".join(errors[:3]) + ")")


def _bind(lib) -> None:
    lib.chromaprint_get_version.restype = ctypes.c_char_p
    lib.chromaprint_new.argtypes = [ctypes.c_int]
    lib.chromaprint_new.restype = ctypes.c_void_p
    lib.chromaprint_free.argtypes = [ctypes.c_void_p]
    lib.chromaprint_start.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.chromaprint_start.restype = ctypes.c_int
    lib.chromaprint_feed.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    lib.chromaprint_feed.restype = ctypes.c_int
    lib.chromaprint_finish.argtypes = [ctypes.c_void_p]
    lib.chromaprint_finish.restype = ctypes.c_int
    lib.chromaprint_get_fingerprint.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)
    ]
    lib.chromaprint_get_fingerprint.restype = ctypes.c_int
    lib.chromaprint_dealloc.argtypes = [ctypes.c_void_p]


@dataclass
class VerificationResult:
    path: Path
    expected: tuple[str, str]  # (artist, title) from filename
    matched: bool
    acoustid_score: float  # 0.0..1.0; 0 if no match
    found_artist: str = ""
    found_title: str = ""
    found_duration: float = 0.0  # in seconds
    recording_id: str = ""  # MusicBrainz recording ID
    decision: str = ""  # "match" / "mismatch" / "unknown" / "preview"
    reason: str = ""
    file_duration: float = 0.0


# ---------------------------------------------------------------------------
# Decoding + fingerprinting
# ---------------------------------------------------------------------------

def _ffmpeg() -> str:
    for cand in ("ffmpeg", "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg",
                 os.path.expanduser("~/.local/bin/ffmpeg")):
        path = shutil.which(cand) if not os.path.isabs(cand) else cand
        if path and os.path.exists(path):
            return path
    raise RuntimeError("ffmpeg not found")


def _ffprobe_duration(path: Path) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return float((r.stdout or "").strip() or 0.0)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def _decode_to_pcm(path: Path, max_seconds: int = 120) -> tuple[bytes, int, int, float]:
    """Decode a file to mono int16 PCM at 11025 Hz.

    Returns (pcm_bytes, sample_rate, channels, duration_seconds).
    AcoustID only fingerprints the first 120 seconds; decoding more is
    wasted work and produces a fingerprint the service rejects.
    """
    sr, ch = 11025, 1
    proc = subprocess.run(
        [_ffmpeg(), "-v", "error", "-i", str(path),
         "-t", str(max_seconds),
         "-ac", str(ch), "-ar", str(sr), "-f", "s16le", "-"],
        capture_output=True, timeout=300,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"")[-200:].decode("utf-8", "replace")
        raise RuntimeError(f"decode failed: {err}")
    duration = _ffprobe_duration(path) or len(proc.stdout) / 2 / sr
    return proc.stdout, sr, ch, duration


def _fingerprint_pcm(pcm: bytes, sr: int, ch: int) -> str:
    """Chromaprint fingerprint of raw int16 PCM."""
    lib = _load_lib()
    # CHROMAPRINT_ALGORITHM_TEST2 (1) is what AcoustID expects; TEST1 (0)
    # is rejected by the lookup service as an invalid fingerprint.
    ctx = lib.chromaprint_new(1)
    if not ctx:
        raise RuntimeError("chromaprint_new failed")
    try:
        if lib.chromaprint_start(ctx, sr, ch) != 1:
            raise RuntimeError("chromaprint_start failed")
        buf = ctypes.create_string_buffer(pcm, len(pcm))
        if lib.chromaprint_feed(ctx, buf, len(pcm) // 2) != 1:
            raise RuntimeError("chromaprint_feed failed")
        if lib.chromaprint_finish(ctx) != 1:
            raise RuntimeError("chromaprint_finish failed")
        out = ctypes.c_char_p()
        if lib.chromaprint_get_fingerprint(ctx, ctypes.byref(out)) != 1 or not out.value:
            raise RuntimeError("chromaprint_get_fingerprint failed")
        fp = out.value.decode("ascii")
        lib.chromaprint_dealloc(out)
        return fp
    finally:
        lib.chromaprint_free(ctx)


def _acoustid_lookup(api_key: str, fingerprint: str, duration: int) -> dict:
    """POST a fingerprint to the AcoustID web service.

    chromaprint_get_fingerprint() already returns the wire format
    (base64 of the zlib-compressed data), so the string goes out as-is.
    Compressing it again makes the service answer 400 "invalid
    fingerprint".
    """
    import requests

    r = requests.post(
        ACOUSTID_LOOKUP,
        data={
            "format": "json",
            "client": api_key,
            "fingerprint": fingerprint,
            "duration": str(duration),
            "meta": "recordings releasegroups",
        },
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {(r.text or '')[:200]}")
    return r.json()


def _parse_filename(path: Path) -> tuple[str, str]:
    """Extract (artist, title) from 'Artist/Album/Artist - Title.opus'."""
    stem = path.stem
    if " - " in stem:
        a, t = stem.split(" - ", 1)
        return a.strip(), t.strip()
    return path.parent.parent.name, stem


_LIVE_RE = None


def _live_re():
    global _LIVE_RE
    if _LIVE_RE is None:
        import re
        _LIVE_RE = re.compile(r"\blive\b|\bconcert\b|\bвживую\b|\bконцерт", re.I)
    return _LIVE_RE


def _releasegroup_titles(rec: dict) -> list[str]:
    return [g.get("title") or "" for g in (rec.get("releasegroups") or [])]


def _is_live_recording(rec: dict) -> bool:
    """True when the matched MusicBrainz recording is a live performance.

    Signals: the recording's disambiguation says "live", or every release
    group it appears on is a live album. A recording that also appears on
    a studio release is not treated as live (some live takes get reissued).
    """
    rx = _live_re()
    if rx.search(rec.get("disambiguation") or ""):
        return True
    groups = [g for g in _releasegroup_titles(rec) if g]
    return bool(groups) and all(rx.search(g) for g in groups)


def _wants_live(title: str) -> bool:
    """True when the requested title itself asks for a live version."""
    return bool(_live_re().search(title or ""))


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def verify_file(
    path: Path,
    api_key: str,
    min_score: float = 0.5,
    expected: Optional[tuple[str, str]] = None,
) -> VerificationResult:
    """Verify one file: fingerprint it, look up in AcoustID, score the match."""
    expected = expected or _parse_filename(path)
    result = VerificationResult(path=path, expected=expected, matched=False, acoustid_score=0.0)

    try:
        pcm, sr, ch, file_dur = _decode_to_pcm(path)
    except Exception as e:
        result.reason = f"decode error: {e}"
        result.decision = "unknown"
        return result
    result.file_duration = file_dur

    if file_dur < 35:
        # 30-second previews: not necessarily a mismatch — could be a real
        # short track, but very unlikely. Mark as preview for review.
        result.decision = "preview"
        result.reason = f"{file_dur:.1f}s — likely preview"
        # still try to identify it

    try:
        fp = _fingerprint_pcm(pcm, sr, ch)
    except Exception as e:
        result.reason = f"fingerprint error: {e}"
        result.decision = "preview" if result.decision == "preview" else "unknown"
        return result

    try:
        lookup = _acoustid_lookup(api_key, fp, int(file_dur))
    except Exception as e:
        result.reason = f"lookup error: {e}"
        result.decision = "preview" if result.decision == "preview" else "unknown"
        return result

    if lookup.get("status") == "error" or "error" in lookup:
        result.reason = f"API error: {lookup.get('error')}"
        result.decision = "preview" if result.decision == "preview" else "unknown"
        return result

    results = lookup.get("results", [])
    if not results:
        if result.decision != "preview":
            result.decision = "unknown"
            result.reason = "no AcoustID match"
        return result

    best = results[0]
    if isinstance(best, dict):
        best_score = best.get("score", 0.0)
        rec = (best.get("recordings") or [{}])[0] or best
    else:
        # Legacy tuple format: (score, recording_dict)
        best_score = best[0]
        rec = (best[1].get("recordings") or [{}])[0]
    result.acoustid_score = best_score
    result.found_artist = (rec.get("artists") or [{}])[0].get("name", "")
    result.found_title = rec.get("title", "")
    result.found_duration = rec.get("duration", 0)
    result.recording_id = rec.get("id", "")

    # A fingerprint can match the right song but the wrong *performance*:
    # a live recording is a separate MusicBrainz recording, and AcoustID
    # pins it to its live release groups. If everything we matched points
    # at live releases while the request asks for the studio track, this
    # is the wrong recording.
    live_found = _is_live_recording(rec)
    live_wanted = _wants_live(expected[1])
    if live_found and not live_wanted:
        result.matched = False
        result.decision = "mismatch"
        groups = ", ".join(_releasegroup_titles(rec)[:2]) or "live release"
        result.reason = f"live recording ({groups})"
        return result

    # Score-match against expected. Titles compare exactly (after
    # punctuation/feat-clause normalisation): "Magic" and "Magic (Live)"
    # are different recordings, and a substring match would let a live
    # version pass as the studio track.
    import re as _re

    def _key(s: str) -> str:
        return "".join(ch for ch in (s or "").lower() if ch.isalnum())

    def _title_key(s: str) -> str:
        s = _re.sub(r"[\(\[][^\)\]]*\bfeat\b[^\)\]]*[\)\]]", " ", s or "", flags=_re.I)
        return _key(s)

    exp_a, exp_t = expected
    ka, kf = _key(exp_a), _key(result.found_artist)
    artist_ok = bool(ka) and (ka == kf or ka in kf or kf in ka)
    title_ok = bool(_title_key(exp_t)) and _title_key(exp_t) == _title_key(result.found_title)

    if best_score >= min_score and artist_ok and title_ok:
        result.matched = True
        result.decision = "match"
    elif best_score >= min_score:
        result.matched = False
        result.decision = "mismatch"
        result.reason = f"got {result.found_artist} - {result.found_title} (score {best_score:.2f})"
    else:
        result.matched = False
        result.decision = "mismatch"
        result.reason = f"low score {best_score:.2f}: {result.found_artist} - {result.found_title}"

    return result


# ---------------------------------------------------------------------------
# CLI: verify a whole library
# ---------------------------------------------------------------------------

def _parse_args():
    import argparse
    p = argparse.ArgumentParser(description="Verify library against AcoustID")
    p.add_argument("library", nargs="?", default="./library", type=Path)
    p.add_argument("--api-key", default=os.environ.get("ACOUSTID_API_KEY", ""))
    p.add_argument("--min-score", type=float, default=0.5, help="Match threshold (default 0.5)")
    p.add_argument("--delete", action="store_true", help="Delete mismatched files (default: report only)")
    p.add_argument("--delete-previews", action="store_true", help="Delete 30s previews too")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--limit", type=int, default=0, help="Process only N files (for testing)")
    return p.parse_args()


def main():
    from concurrent.futures import ThreadPoolExecutor, as_completed
    args = _parse_args()
    if not args.api_key:
        print("ERROR: provide --api-key or set ACOUSTID_API_KEY env")
        return 1

    _load_lib()

    files = sorted(args.library.rglob("*.opus")) + sorted(args.library.rglob("*.mp3"))
    if args.limit:
        files = files[: args.limit]
    print(f"verifying {len(files)} files...")

    results: list[VerificationResult] = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(verify_file, f, args.api_key, args.min_score): f for f in files}
        for i, fut in enumerate(as_completed(futs), 1):
            r = fut.result()
            results.append(r)
            tag = {"match": "✓", "mismatch": "✗", "preview": "?", "unknown": " "}.get(r.decision, " ")
            print(f"  {tag} {r.path.name}  score={r.acoustid_score:.2f}  found={r.found_artist} - {r.found_title}" + (f"  [{r.reason}]" if r.reason else ""))
            if i % 20 == 0:
                rate = i / (time.time() - t0)
                eta = (len(files) - i) / rate
                print(f"  --- {i}/{len(files)}  {rate:.1f}/s  ETA {eta/60:.1f}m ---")

    n_match = sum(1 for r in results if r.decision == "match")
    n_mis = sum(1 for r in results if r.decision == "mismatch")
    n_prev = sum(1 for r in results if r.decision == "preview")
    n_unk = sum(1 for r in results if r.decision == "unknown")
    print(f"\n=== {len(results)} files in {(time.time()-t0)/60:.1f} min ===")
    print(f"  match:    {n_match} ({100*n_match/len(results):.0f}%)")
    print(f"  mismatch: {n_mis}  ← these are wrong")
    print(f"  preview:  {n_prev}  (≤35s, may be real short tracks)")
    print(f"  unknown:  {n_unk}  (not in AcoustID)")

    if args.delete or args.delete_previews:
        targets = [r for r in results if r.decision == "mismatch"]
        if args.delete_previews:
            targets += [r for r in results if r.decision == "preview"]
        if not targets:
            print("\nno files to delete")
            return 0
        print(f"\ndeleting {len(targets)} files...")
        for r in targets:
            r.path.unlink()
            print(f"  ✗ {r.path.name}")
        for d in sorted(args.library.rglob("*"), reverse=True):
            if d.is_dir() and not any(d.iterdir()) and not d.name.startswith("."):
                try:
                    d.rmdir()
                except OSError:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
