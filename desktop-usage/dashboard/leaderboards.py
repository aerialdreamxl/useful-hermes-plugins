"""desktop-usage — leaderboard fetch + merge backend (v0.5, read-only).

Implements docs/LEADERBOARDS-CONTRACT.md (frozen 2026-11-29):

- ``GET /leaderboards`` data pipeline: LMArena text-overall Elo (HF parquet via
  hf-mirror -> huggingface.co -> datasets-server) + Artificial Analysis
  Intelligence Index (official free API with ``AA_API_KEY`` -> CI mirror chain).
- 24h JSON cache under ``$HERMES_HOME/plugin-data/desktop-usage/``; stale
  fallback with ``stale:true`` + errors; 30s refresh budget / 90s first fetch,
  per-URL timeout <= 12s.
- Merge: arena union + unmatched AA points; local state.db models attach to the
  best-quality point (effort > cross-version > base-only).

Self-contained: stdlib only, no imports from outside this plugin. The parquet
decoder (compact Thrift + Snappy + RLE/bit-pack) is ported verbatim from the
pyarrow-validated ``Nest/leaderboard-fetch/fetch_leaderboards.py`` recipe;
``norm``/``datetag`` are line-equivalent ports of ``Nest/killline/killline_live.py``
(lines 456-481). Neither the AA key nor raw URLs ever enter responses or logs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

CACHE_TTL = 86400.0          # 24h freshness window (contract)
REFRESH_BUDGET = 30.0        # total seconds for a refresh with a cache present
FIRST_FETCH_BUDGET = 90.0    # total seconds when no cache exists yet
URL_TIMEOUT = 12.0           # per-URL cap (contract: <= 12s)

UA = {"User-Agent": "Mozilla/5.0 (desktop-usage-leaderboards/1.0)", "Accept": "*/*"}

ARENA_PARQUET_TMPL = [
    "https://hf-mirror.com/datasets/lmarena-ai/leaderboard-dataset/resolve/main/{board}/latest-00000-of-00001.parquet",
    "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset/resolve/main/{board}/latest-00000-of-00001.parquet",
]
DS_ROWS_URL = ("https://datasets-server.huggingface.co/rows?dataset=lmarena-ai%2Fleaderboard-dataset"
               "&config={board}&split=latest&offset={off}&length=100")
AA_ENDPOINT = "https://artificialanalysis.ai/api/v2/language/models/free?page={page}"
AA_MIRROR_URLS = [
    "https://cdn.jsdelivr.net/gh/terryds/bestvaluemodel@main/data/models.json",
    "https://raw.githubusercontent.com/terryds/bestvaluemodel/main/data/models.json",
    "https://ghfast.top/https://raw.githubusercontent.com/terryds/bestvaluemodel/main/data/models.json",
    "https://gh-proxy.com/https://raw.githubusercontent.com/terryds/bestvaluemodel/main/data/models.json",
]

ARENA_COLS = ["model_name", "organization", "rating", "rating_lower", "rating_upper",
              "vote_count", "rank", "category", "leaderboard_publish_date"]


class LeaderboardsUnavailable(RuntimeError):
    """Whole chain failed and no cache exists -> HTTP 503."""


class BudgetExhausted(TimeoutError):
    """The shared fetch budget ran out; stop the fallback chain."""


_URL_RE = re.compile(r"https?://\S+")


def _safe_error(host: str, exc: BaseException, key: str = "") -> str:
    """Error line safe for responses/logs: host + type, never raw URLs or keys."""
    msg = str(exc) or type(exc).__name__
    msg = _URL_RE.sub("<url>", msg)
    if key:
        msg = msg.replace(key, "<redacted>")
    return "%s: %s: %s" % (host, type(exc).__name__, msg[:200])


def http_get(url: str, deadline: float, headers: dict[str, str] | None = None) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BudgetExhausted("fetch budget exhausted")
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=min(URL_TIMEOUT, remaining)) as r:
        return r.read()


# ---------------------------------------------------------------------------
# Minimal parquet reader (compact Thrift footer + Snappy + RLE dict indices)
# Ported from Nest/leaderboard-fetch/fetch_leaderboards.py (pyarrow-validated).
# ---------------------------------------------------------------------------

def _varint(b: bytes, i: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        x = b[i]
        i += 1
        val |= (x & 0x7F) << shift
        if not x & 0x80:
            return val, i
        shift += 7


def _zig(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


class CompactThrift:
    """Tiny compact-protocol struct reader: returns {field_id: value}."""

    def __init__(self, b: bytes, i: int = 0):
        self.b = b
        self.i = i

    def byte(self) -> int:
        v = self.b[self.i]
        self.i += 1
        return v

    def varint(self) -> int:
        v, self.i = _varint(self.b, self.i)
        return v

    def zigzag(self) -> int:
        return _zig(self.varint())

    def binary(self) -> bytes:
        n = self.varint()
        v = self.b[self.i:self.i + n]
        self.i += n
        return v

    def value(self, typ: int) -> Any:
        if typ == 1:
            return True
        if typ == 2:
            return False
        if typ == 3:
            return self.byte()
        if typ == 4:
            return _zig(self.varint())          # i16
        if typ == 5:
            return self.zigzag()                # i32
        if typ == 6:
            return self.zigzag()                # i64
        if typ == 7:
            v = struct.unpack_from("<d", self.b, self.i)[0]
            self.i += 8
            return v
        if typ == 8:
            return self.binary()
        if typ == 9:                            # list
            h = self.byte()
            size = h >> 4
            et = h & 0xF
            if size == 15:
                size = self.varint()
            return [self.value(et) for _ in range(size)]
        if typ == 10:                           # set
            return self.value(9)
        if typ == 11:                           # map
            n = self.varint()
            if n == 0:
                return {}
            kv = self.byte()
            kt, vt = kv >> 4, kv & 0xF
            return {self.value(kt): self.value(vt) for _ in range(n)}
        if typ == 12:                           # struct
            return self.struct()
        raise ValueError("thrift type %d unsupported" % typ)

    def struct(self) -> dict[int, Any]:
        out: dict[int, Any] = {}
        last = 0
        while True:
            x = self.byte()
            if x == 0:
                return out
            delta, typ = x >> 4, x & 0xF
            fid = last + delta if delta else self.zigzag()
            last = fid
            out[fid] = self.value(typ)


def snappy_decompress(data: bytes) -> bytes:
    """Pure-python Snappy block format (parquet uses raw blocks, no framing)."""
    n, i = _varint(data, 0)
    out = bytearray()
    while i < len(data):
        tag = data[i]
        i += 1
        t = tag & 3
        if t == 0:                              # literal
            ln = (tag >> 2) + 1
            if ln > 60:
                extra = ln - 60
                ln = int.from_bytes(data[i:i + extra], "little") + 1
                i += extra
            out += data[i:i + ln]
            i += ln
        else:
            if t == 1:                          # copy1: len 4..11, offset 11bit
                ln = ((tag >> 2) & 7) + 4
                off = ((tag >> 5) << 8) | data[i]
                i += 1
            elif t == 2:                        # copy2: len 1..64, offset 16bit
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[i:i + 2], "little")
                i += 2
            else:                               # copy4: offset 32bit
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[i:i + 4], "little")
                i += 4
            if off == 0 or off > len(out):
                raise ValueError("snappy bad copy offset")
            start = len(out) - off
            for k in range(ln):                 # overlapping copies allowed
                out.append(out[start + k])
    if len(out) != n:
        raise ValueError("snappy length mismatch %d != %d" % (len(out), n))
    return bytes(out)


def _bitpack_values(b: bytes, i: int, bit_width: int, count: int) -> tuple[list[int], int]:
    vals = []
    acc = 0
    accbits = 0
    mask = (1 << bit_width) - 1
    for _ in range(count):
        while accbits < bit_width:
            acc |= b[i] << accbits
            i += 1
            accbits += 8
        vals.append(acc & mask)
        acc >>= bit_width
        accbits -= bit_width
    return vals, i


def _hybrid_runs(b: bytes, i: int, bit_width: int, num_values: int) -> tuple[list[int], int]:
    """RLE / bit-packed hybrid runs (no length prefix), returns list of ints."""
    vals: list[int] = []
    while len(vals) < num_values:
        header, i = _varint(b, i)
        if header & 1:                          # bit-packed run
            groups = header >> 1
            count = groups * 8
            got, i = _bitpack_values(b, i, bit_width, count)
            vals.extend(got)
        else:                                   # RLE run
            count = header >> 1
            nbytes = (bit_width + 7) // 8
            v = int.from_bytes(b[i:i + nbytes], "little")
            i += nbytes
            vals.extend([v] * count)
    return vals[:num_values], i


def read_parquet_columns(buf: bytes, wanted: list[str]) -> dict[str, list[Any]]:
    """Decode named columns from a parquet file produced by parquet-cpp/arrow.

    Supports: SNAPPY|UNCOMPRESSED codec, PLAIN + RLE_DICTIONARY pages,
    DOUBLE / INT32 / INT64 / BYTE_ARRAY physical types, definition levels via
    RLE hybrid (max_def_level 1). Enough for the LMArena leaderboard dataset.
    """
    if buf[:4] != b"PAR1" or buf[-4:] != b"PAR1":
        raise ValueError("not a parquet file")
    flen = struct.unpack_from("<I", buf, len(buf) - 8)[0]
    footer = CompactThrift(buf, len(buf) - 8 - flen).struct()
    schema = footer[2]                          # FileMetaData: 1=version, 2=schema, 3=num_rows, 4=row_groups
    colmeta: dict[str, dict[str, Any]] = {}
    for el in schema[1:]:
        name = el[4].decode()
        colmeta[name] = {"type": el.get(1), "repetition": el.get(3)}
    columns: dict[str, list[Any]] = {w: [] for w in wanted}  # accumulate across ALL row groups
    for rg in footer[4]:                        # row_groups
        for cc in rg[1]:                        # columns
            cm = cc[3]                          # ColumnMetaData
            path = ".".join(x.decode() for x in cm[3])
            if path not in wanted:
                continue
            codec = cm[4]                       # 0=UNCOMPRESSED 1=SNAPPY 2=GZIP ...
            total = cm[7]                       # total_compressed_size
            start = cm.get(11) or cm.get(9)     # dictionary_page_offset first, else data_page_offset
            raw = buf[start:start + total]
            pos = 0
            values: list[Any] = []
            dict_vals = None
            while pos < len(raw):
                ph = CompactThrift(raw, pos)
                header = ph.struct()
                pos = ph.i
                ptype = header[1]               # 0=DATA_PAGE 2=DICTIONARY_PAGE 3=DATA_PAGE_V2
                uncomp = header[2]
                comp = header[3]
                payload = raw[pos:pos + comp]
                pos += comp
                phys = cm[1]                    # 1=INT32 2=INT64 5=DOUBLE 6=BYTE_ARRAY

                def unpack_plain(data: bytes, nv: int) -> list[Any]:
                    if phys == 6:
                        vals = []
                        j = 0
                        for _ in range(nv):
                            ln = struct.unpack_from("<I", data, j)[0]
                            j += 4
                            vals.append(data[j:j + ln].decode("utf-8", "replace"))
                            j += ln
                        return vals
                    if phys == 5:
                        return list(struct.unpack_from("<%dd" % nv, data, 0))
                    if phys == 2:
                        return list(struct.unpack_from("<%dq" % nv, data, 0))
                    if phys == 1:
                        return list(struct.unpack_from("<%di" % nv, data, 0))
                    raise ValueError("plain phys %s unsupported" % phys)

                def inflate(data: bytes) -> bytes:
                    if codec == 1:
                        return snappy_decompress(data)
                    if codec != 0:
                        raise ValueError("codec %d unsupported" % codec)
                    return data

                if ptype == 2:                  # dictionary page
                    payload = inflate(payload)
                    n = header[7][1]
                    dict_vals = unpack_plain(payload, n)
                    continue
                if ptype == 3:                  # data page v2: levels raw/uncompressed, data maybe compressed
                    dp = header[8]
                    n = dp[1]
                    num_def = dp[3]
                    enc_data = dp[4]
                    deflen, replen = dp[5], dp[6]
                    iscomp = dp.get(7, True)
                    defraw = payload[:deflen]
                    data = payload[deflen + replen:]
                    if iscomp:
                        data = inflate(data)
                    nulls = [False] * n
                    if colmeta[path]["repetition"] == 1 and num_def:
                        defs, _ = _hybrid_runs(defraw, 0, 1, num_def)
                        nulls = [d == 0 for d in defs]
                elif ptype == 0:                # data page v1
                    payload = inflate(payload)
                    if len(payload) != uncomp:
                        raise ValueError("page size mismatch")
                    dp = header[5]              # 1=num_values 2=encoding 3=def_enc 4=rep_enc
                    n = dp[1]
                    enc_data, enc_def = dp[2], dp[3]
                    num_def = n
                    j = 0
                    nulls = [False] * n
                    if colmeta[path]["repetition"] == 1 and num_def:
                        if enc_def == 3:        # RLE: 4-byte length prefix + bit-width-1 hybrid
                            dlen = struct.unpack_from("<I", payload, j)[0]
                            j += 4
                            defs, _ = _hybrid_runs(payload, j, 1, num_def)
                            j += dlen
                        elif enc_def == 0:      # PLAIN int32 levels (rare)
                            defs = list(struct.unpack_from("<%di" % num_def, payload, j))
                            j += 4 * num_def
                        else:
                            raise ValueError("def encoding %s unsupported" % enc_def)
                        nulls = [d == 0 for d in defs]
                    data = payload[j:]
                else:
                    raise ValueError("page type %s unsupported" % ptype)

                num_vals = n - sum(nulls)
                if enc_data in (2, 8):          # PLAIN_DICTIONARY / RLE_DICTIONARY
                    if dict_vals is None:
                        raise ValueError("dictionary page missing")
                    bw = data[0]
                    idxs, _ = _hybrid_runs(data, 1, bw, num_vals)
                    vals = [dict_vals[k] for k in idxs]
                elif enc_data == 0:             # PLAIN
                    vals = unpack_plain(data, num_vals)
                elif enc_data == 3 and phys in (1, 2, 5):
                    raise ValueError("RLE value encoding unsupported")
                else:
                    raise ValueError("encoding %s unsupported" % enc_data)
                it = iter(vals)
                values.extend(None if nul else next(it) for nul in nulls)
            columns[path].extend(values)
    missing = [w for w in wanted if not columns[w]]
    if missing:
        raise ValueError("columns missing: %s" % missing)
    return columns


def arena_overall(cols: dict[str, list[Any]]) -> tuple[list[dict[str, Any]], str]:
    """文件叠了多个发布日 x 多个 category; 只取当期 overall 总榜, 按 rank 排序。"""
    n = len(cols["model_name"])
    dates = cols["leaderboard_publish_date"]
    cats = cols["category"]
    present = [d for d in dates if d]
    if not present:
        raise ValueError("no leaderboard_publish_date values")
    maxd = max(present)
    rows = []
    for i in range(n):
        if cats[i] == "overall" and dates[i] == maxd:
            rows.append({c: cols[c][i] for c in ARENA_COLS})
    rows.sort(key=lambda r: (r["rank"] if r["rank"] is not None else 1e9))
    return rows, maxd


# ---------------------------------------------------------------------------
# Acquisition (budget-aware fallback chains; errors carry hosts, never URLs)
# ---------------------------------------------------------------------------

def fetch_arena(deadline: float, board: str = "text") -> tuple[list[dict[str, Any]] | None, str | None, str | None, list[str]]:
    """Return (overall_rows, publish_date, source_host, errors); rows None = chain failed."""
    errors: list[str] = []
    for tmpl in ARENA_PARQUET_TMPL:
        url = tmpl.format(board=board)
        host = url.split("/")[2]
        try:
            buf = http_get(url, deadline)
            cols = read_parquet_columns(buf, ARENA_COLS)
            rows, pub = arena_overall(cols)
            return rows, pub, host, errors
        except BudgetExhausted as exc:
            errors.append(_safe_error(host, exc))
            return None, None, None, errors
        except Exception as exc:
            errors.append(_safe_error(host, exc))
    host = "datasets-server.huggingface.co"
    try:
        raw_rows: list[dict[str, Any]] = []
        off = 0
        while True:
            d = json.loads(http_get(DS_ROWS_URL.format(board=board, off=off), deadline))
            rr = d.get("rows", [])
            raw_rows.extend(r["row"] for r in rr)
            if not rr or len(raw_rows) >= d.get("num_rows_total", 0):
                break
            off += len(rr)
        cols = {c: [r.get(c) for r in raw_rows] for c in ARENA_COLS}
        rows, pub = arena_overall(cols)
        return rows, pub, host, errors
    except BudgetExhausted as exc:
        errors.append(_safe_error(host, exc))
    except Exception as exc:
        errors.append(_safe_error(host, exc))
    return None, None, None, errors


def _aa_official_entry(raw: dict[str, Any]) -> dict[str, Any]:
    ev = raw.get("evaluations") or {}
    pr = raw.get("pricing") or {}
    cost = ((raw.get("artificial_analysis_intelligence_index_cost") or {})
            .get("cost_per_task") or {}).get("total_cost")
    inp = pr.get("price_1m_input_tokens")
    outp = pr.get("price_1m_output_tokens")
    blended = (3 * inp + outp) / 4 if inp is not None and outp is not None else None
    return {
        "name": raw.get("name"), "slug": raw.get("slug"),
        "creator": (raw.get("model_creator") or {}).get("name", "Unknown"),
        "index": ev.get("artificial_analysis_intelligence_index"),
        "task": cost if cost else None,
        "input": inp, "output": outp, "blended": blended,
    }


def fetch_aa(deadline: float) -> tuple[list[dict[str, Any]] | None, str | None, str | None, list[str]]:
    """Return (models, snapshot_at, source_host, errors); models None = chain failed.

    With AA_API_KEY: official paged API first (snapshot_at None per contract).
    Without key / on failure: the CI mirror chain. The key never leaves the
    request header — errors are scrubbed before they are returned or logged.
    """
    key = os.environ.get("AA_API_KEY", "").strip()
    errors: list[str] = []
    if key:
        host = "artificialanalysis.ai"
        try:
            models: list[dict[str, Any]] = []
            prev_len: int | None = None
            for page in range(1, 51):
                d = json.loads(http_get(AA_ENDPOINT.format(page=page), deadline,
                                        headers={"x-api-key": key, "accept": "application/json"}))
                data = d.get("data") or []
                if not data:
                    break
                models.extend(_aa_official_entry(raw) for raw in data)
                pagination = d.get("pagination") or {}
                if pagination and not pagination.get("has_more"):
                    break
                if prev_len is not None and len(data) < prev_len:
                    break                       # short page = last page
                prev_len = len(data)
            if models:
                return models, None, host, errors
            errors.append("%s: empty response" % host)
        except BudgetExhausted as exc:
            errors.append(_safe_error(host, exc, key))
            return None, None, None, errors
        except Exception as exc:
            errors.append(_safe_error(host, exc, key))
    for url in AA_MIRROR_URLS:
        host = url.split("/")[2]
        try:
            j = json.loads(http_get(url, deadline))
            if not isinstance(j, dict) or "models" not in j:
                raise ValueError("unexpected mirror payload shape")
            return j["models"], j.get("fetched_at"), host, errors
        except BudgetExhausted as exc:
            errors.append(_safe_error(host, exc, key))
            return None, None, None, errors
        except Exception as exc:
            errors.append(_safe_error(host, exc, key))
    return None, None, None, errors


# ---------------------------------------------------------------------------
# Name normalization — line-equivalent port of killline_live.py:456-481
# ---------------------------------------------------------------------------

EFFORTS = ("max", "xhigh", "high", "medium", "minimal", "low", "none", "thinking", "reasoning", "default")


def norm(name: str) -> tuple[str, str | None]:
    n = name.lower()
    n = re.sub(r"\(\s*default fallback\s*\)", "", n)
    effort = None
    m = re.search(r"\(([^)]*)\)", n)
    if m:
        for e in EFFORTS:
            if re.search(r"\b" + e + r"\b", m.group(1)):
                effort = e
                break
        n = n[:m.start()] + " " + n[m.end():]
    n = re.sub(r"\b20\d{6}\b", " ", n)
    n = re.sub(r"\s*\b\d{4}\b\s*$", " ", n)
    n = re.sub(r"[^a-z0-9.]+", " ", n).strip()
    n = re.sub(r"\s+", " ", n)
    return n, effort


def datetag(name: str) -> str | None:
    m = re.search(r"(20(\d{2})(\d{2})(\d{2}))|\b(\d{4})\b(?![0-9])", name.lower())
    if not m:
        return None
    return m.group(3) + m.group(4) if m.group(1) else m.group(5)


# ---------------------------------------------------------------------------
# Merge (contract «合并规则» 1-5)
# ---------------------------------------------------------------------------

_QUALITY_RANK = {"effort": 3, "cross-version": 2, "base-only": 1}


def _name_parts(name: str) -> tuple[str, str | None, str | None]:
    base, effort = norm(name or "")
    return base, effort, datetag(name or "")


def _local_quality(lp: tuple[str, str | None, str | None],
                   pp: tuple[str, str | None, str | None]) -> str | None:
    """Local-model ↔ point-name match quality (effort > cross-version > base-only)."""
    lb, le, ld = lp
    pb, pe, pd = pp
    if lb != pb:
        return None
    if le != pe:
        return "base-only"
    if ld and pd:
        return "effort" if ld == pd else "cross-version"
    if ld or pd:
        return "base-only"      # one side carries a date tag the other lacks
    return "effort"             # identical normalized names, no effort/date noise


def _arena_payload(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "rating": round(r["rating"], 1) if r.get("rating") is not None else None,
        "lower": round(r["rating_lower"], 1) if r.get("rating_lower") is not None else None,
        "upper": round(r["rating_upper"], 1) if r.get("rating_upper") is not None else None,
        "votes": int(r.get("vote_count") or 0),
        "rank": int(r["rank"]) if r.get("rank") is not None else None,
    }


def _aa_payload(m: dict[str, Any]) -> dict[str, Any]:
    return {"name": m.get("name"), "index": m.get("index"), "task": m.get("task"),
            "blended": m.get("blended"), "input": m.get("input"), "output": m.get("output")}


def build_points(arena_rows: list[dict[str, Any]], aa_models: list[dict[str, Any]],
                 local_models: list[dict[str, Any]],
                 configured_models: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Union of all arena rows + unmatched AA entries; local models only attach."""
    aa_by_base: dict[str, list[tuple[str | None, int]]] = {}
    for i, m in enumerate(aa_models):
        b, e = norm(m.get("name") or "")
        aa_by_base.setdefault(b, []).append((e, i))

    points: list[dict[str, Any]] = []
    arena_parts: list[tuple[str, str | None, str | None] | None] = []
    aa_parts: list[tuple[str, str | None, str | None] | None] = []
    consumed: set[int] = set()
    joined = 0
    for r in arena_rows:
        b, e = norm(r["model_name"])
        variants = aa_by_base.get(b)
        hit: dict[str, Any] | None = None
        how: str | None = None
        if variants:
            # killline recipe: effort full hit first, else a base-only fallback.
            idx = next((i for ev, i in variants if ev and ev == e), None)
            if idx is not None:
                how = "effort"
                da, dd = datetag(r["model_name"]), datetag(aa_models[idx].get("name") or "")
                if da and dd and da != dd:
                    how = "cross-version"
            else:
                idx = next((i for ev, i in variants if ev in ("default", "max", "high")),
                           variants[0][1])
                how = "base-only"
            hit = aa_models[idx]
            consumed.add(idx)
            joined += 1
        org = r.get("organization") or (hit.get("creator") if hit else None) or None
        points.append({
            "name": r["model_name"], "org": org,
            "arena": _arena_payload(r),
            "aa": _aa_payload(hit) if hit is not None else None,
            "match": how, "local": None,
        })
        arena_parts.append(_name_parts(r["model_name"]))
        aa_parts.append(_name_parts(hit.get("name") or "") if hit is not None else None)
    for i, m in enumerate(aa_models):
        if i in consumed:
            continue
        points.append({
            "name": m.get("name"), "org": m.get("creator") or None,
            "arena": None, "aa": _aa_payload(m), "match": None, "local": None,
        })
        arena_parts.append(None)
        aa_parts.append(_name_parts(m.get("name") or ""))

    # Local join: one local model attaches to exactly one best-quality point.
    attached: dict[int, dict[str, Any]] = {}
    local_matched = 0
    for lm in local_models:
        lp = _name_parts(lm["model"])
        best: tuple[int, float, int, str] | None = None
        for pi in range(len(points)):
            q: str | None = None
            ap, aap = arena_parts[pi], aa_parts[pi]
            if ap is not None:
                q = _local_quality(lp, ap)
            if aap is not None:
                q2 = _local_quality(lp, aap)
                if q2 is not None and (q is None or _QUALITY_RANK[q2] > _QUALITY_RANK[q]):
                    q = q2
            if q is None:
                continue
            rating = (points[pi]["arena"] or {}).get("rating")
            cand = (_QUALITY_RANK[q], rating if rating is not None else float("-inf"), -pi, q)
            if best is None or cand[:3] > best[:3]:
                best = cand
        if best is None:
            continue
        local_matched += 1
        pi = -best[2]
        slot = attached.setdefault(pi, {"tokens": 0, "calls": 0, "match": best[3], "routes": {}, "models": []})
        slot["tokens"] += lm["tokens"]
        slot["calls"] += lm["calls"]
        if lm.get("model") not in slot["models"]:
            slot["models"].append(lm.get("model"))
        if _QUALITY_RANK[best[3]] > _QUALITY_RANK[slot["match"]]:
            slot["match"] = best[3]
        for route in lm.get("routes", []):
            r = slot["routes"].setdefault(route.get("name"), {"name": route.get("name"), "tokens": 0, "calls": 0})
            r["tokens"] += route["tokens"]
            r["calls"] += route["calls"]
    for pi, slot in attached.items():
        routes = sorted(slot["routes"].values(), key=lambda r: (-r["tokens"], r["name"] or ""))
        points[pi]["local"] = {"tokens": slot["tokens"], "calls": slot["calls"],
                               "match": slot["match"], "routes": routes,
                               "models": sorted(slot["models"])}

    # Configured join (v0.5.1): config.yaml provider model lists attach a
    # provider set to the best-quality point; raw ids may carry routing
    # prefixes ("cn:kimi-k3.1-pro") or org namespaces ("deepseek-ai/DeepSeek-…"),
    # so each raw id also tries its last "/"- and ":"-segment variants.
    config_attached: dict[int, dict[str, Any]] = {}
    configured_matched = 0
    for cm in configured_models or []:
        raw = cm.get("model") or ""
        variants = [raw]
        for sep in ("/", ":"):
            if sep in raw:
                variants.append(raw.rsplit(sep, 1)[-1])
        best: tuple[int, float, int, str] | None = None
        for cand_raw in variants:
            lp = _name_parts(cand_raw)
            for pi in range(len(points)):
                q: str | None = None
                ap, aap = arena_parts[pi], aa_parts[pi]
                if ap is not None:
                    q = _local_quality(lp, ap)
                if aap is not None:
                    q2 = _local_quality(lp, aap)
                    if q2 is not None and (q is None or _QUALITY_RANK[q2] > _QUALITY_RANK[q]):
                        q = q2
                if q is None:
                    continue
                rating = (points[pi]["arena"] or {}).get("rating")
                cand = (_QUALITY_RANK[q], rating if rating is not None else float("-inf"), -pi, q)
                if best is None or cand[:3] > best[:3]:
                    best = cand
            if best is not None and best[0] == _QUALITY_RANK["effort"]:
                break  # full hit; no need to try the stripped variants
        if best is None:
            continue
        configured_matched += 1
        pi = -best[2]
        slot = config_attached.setdefault(pi, {"providers": [], "match": best[3]})
        provider = cm.get("provider")
        if provider not in slot["providers"]:
            slot["providers"].append(provider)
        if _QUALITY_RANK[best[3]] > _QUALITY_RANK[slot["match"]]:
            slot["match"] = best[3]
    for pi, slot in config_attached.items():
        points[pi]["config"] = {"providers": sorted(slot["providers"], key=lambda n: n or ""),
                                "match": slot["match"]}

    for i, p in enumerate(points):
        p["key"] = "p%d" % i
    ordered = [{"key": p["key"], "name": p["name"], "org": p["org"], "arena": p["arena"],
                "aa": p["aa"], "match": p["match"], "local": p["local"],
                "config": p.get("config")} for p in points]
    stats = {"joined": joined, "localModels": len(local_models),
             "localMatched": local_matched, "localUnmatched": len(local_models) - local_matched,
             "configuredModels": len(configured_models or []),
             "configuredMatched": configured_matched}
    return ordered, stats


# ---------------------------------------------------------------------------
# Local state.db aggregation (all history, per model; four token buckets)
# ---------------------------------------------------------------------------

def aggregate_local_models(con: Any, names: dict[str, str],
                           normalize_url: Callable[[Any], str]) -> list[dict[str, Any]]:
    """Distinct models over ALL history: tokens = input+output+cache_read+cache_write.

    Route attribution reuses the /report recipe (billing_base_url -> configured
    provider name); routes sharing a display name are merged for the tooltip.
    """
    columns = {row[1] for row in con.execute("PRAGMA table_info(session_model_usage)")}
    required = {"model", "input_tokens", "output_tokens", "cache_read_tokens",
                "cache_write_tokens", "api_call_count"}
    if not required <= columns:
        raise ValueError("state.db usage schema unavailable")
    endpoint = "billing_base_url" if "billing_base_url" in columns else "NULL"
    raw = con.execute(
        f"""
        SELECT model, {endpoint} AS route_url,
               COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)
                          + COALESCE(cache_read_tokens, 0) + COALESCE(cache_write_tokens, 0)), 0),
               COALESCE(SUM(api_call_count), 0)
        FROM session_model_usage
        WHERE model IS NOT NULL AND TRIM(model) != ''
        GROUP BY model, route_url
        """
    )
    per_model: dict[str, dict[str, Any]] = {}
    for model, route_url, tokens, calls in raw:
        name = names.get(normalize_url(route_url))
        m = per_model.setdefault(model, {"model": model, "tokens": 0, "calls": 0, "routes": {}})
        m["tokens"] += int(tokens)
        m["calls"] += int(calls)
        r = m["routes"].setdefault(name, {"name": name, "tokens": 0, "calls": 0})
        r["tokens"] += int(tokens)
        r["calls"] += int(calls)
    out = []
    for m in per_model.values():
        routes = sorted(m["routes"].values(), key=lambda r: (-r["tokens"], r["name"] or ""))
        out.append({"model": m["model"], "tokens": m["tokens"], "calls": m["calls"], "routes": routes})
    return out


# ---------------------------------------------------------------------------
# Cache + response orchestration
# ---------------------------------------------------------------------------

def default_cache_path() -> Path:
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        home = os.environ.get("HERMES_HOME")
        if not home:
            raise LeaderboardsUnavailable("Hermes home not found")
        base = Path(home)
    else:
        base = Path(get_hermes_home())
    return base / "plugin-data" / "desktop-usage" / "leaderboards-cache.json"


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("desktop-usage leaderboards cache unreadable: %s", type(exc).__name__)
        return None
    return data if isinstance(data, dict) else None


def _write_cache(path: Path, arena: dict[str, Any] | None, aa: dict[str, Any] | None) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "arena": arena, "aa": aa}, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("desktop-usage leaderboards cache write failed: %s", type(exc).__name__)


_FALSE_WORDS = ("false", "0", "no", "off")


def _fallback_provider_enabled(entry: Any) -> bool:
    flag = entry.get("enabled", True) if isinstance(entry, dict) else True
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str):
        return flag.strip().lower() not in _FALSE_WORDS
    return bool(flag)


def _host_provider_normalizers() -> tuple[Any, Any]:
    """(normalize_models, is_provider_enabled) from the host, or a lenient pair.

    The host path keeps the highlight in lockstep with the /model picker
    (list/dict model forms, sentinel keys, enabled gating). Without the host
    module (standalone tests) fall back to a close mirror: dict keys plus
    list rows by id/name, bool/"false" gating — never crashing on garbage.
    """
    try:
        from hermes_cli.config_providers import _normalize_provider_models, is_provider_enabled
        return _normalize_provider_models, is_provider_enabled
    except ImportError:  # 宿主模块缺席（独立测试环境）才降级；真依赖错误要暴露
        return None, _fallback_provider_enabled


def collect_configured_models(config: Any) -> list[dict[str, Any]]:
    """v0.5.1: model ids configured on this gateway, from the read-only config.

    Sources: enabled ``providers`` and legacy ``custom_providers`` entries.
    Use the host's model-list normalization without resolving routes, so this
    only reads model IDs and selectors from the parsed config dict.
    """
    if not isinstance(config, dict):
        return []
    normalize_models, provider_enabled = _host_provider_normalizers()

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def remember(model: Any, provider: Any) -> None:
        if not isinstance(model, str) or not model.strip():
            return
        label = provider.strip() if isinstance(provider, str) and provider.strip() else None
        key = (model.strip(), label or "")
        if key in seen:
            return
        seen.add(key)
        out.append({"model": model.strip(), "provider": label})

    def collect(entry: Any, key: Any = None) -> None:
        if not isinstance(entry, dict) or not provider_enabled(entry):
            return
        label = entry.get("name") or key
        if normalize_models is None:
            raw = entry.get("models")
            if isinstance(raw, dict):
                models = {k: {} for k in raw if isinstance(k, str)
                          and k not in ("__discovered_model_catalog__",
                                        "__explicit_model_allowlist__")}
            elif isinstance(raw, list):
                models = {}
                for item in raw:
                    if isinstance(item, str) and item.strip():
                        models[item.strip()] = {}
                    elif isinstance(item, dict):
                        mid = item.get("id") or item.get("name")
                        if isinstance(mid, str) and mid.strip():
                            models[mid.strip()] = {}
            else:
                models = {}
        else:
            models, _ = normalize_models(entry.get("models"))
        for model_id in models:
            remember(model_id, label)
        remember(entry.get("model"), label)
        remember(entry.get("default_model"), label)

    providers = config.get("providers")
    if isinstance(providers, dict):
        for key, entry in providers.items():
            collect(entry, key)
    legacy = config.get("custom_providers")
    if isinstance(legacy, list):
        for entry in legacy:
            collect(entry)
    return out


def build_response(local_models: list[dict[str, Any]], *, refresh: bool = False,
                   cache_path: Path | str | None = None,
                   now: float | None = None,
                   configured_models: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Contract response: fresh cache short-circuits fetching but the local join
    is always recomputed; expired sources refresh within a shared budget; failed
    refreshes fall back to stale cache; no cache + total failure raises."""
    now = time.time() if now is None else now
    path = Path(cache_path) if cache_path is not None else default_cache_path()
    cache = _read_cache(path)
    arena_entry = (cache or {}).get("arena")
    aa_entry = (cache or {}).get("aa")

    def _fresh(entry: dict[str, Any] | None) -> bool:
        return entry is not None and now - float(entry.get("fetchedAt") or 0) <= CACHE_TTL

    need_arena = refresh or not _fresh(arena_entry)
    need_aa = refresh or not _fresh(aa_entry)
    arena_stale = False
    aa_stale = False
    if need_arena or need_aa:
        has_data = arena_entry is not None or aa_entry is not None
        budget = REFRESH_BUDGET if has_data else FIRST_FETCH_BUDGET
        deadline = time.monotonic() + budget
        if need_arena:
            rows, pub, src, errs = fetch_arena(deadline)
            if rows is not None:
                arena_entry = {"board": "text", "publishDate": pub, "fetchedAt": now,
                               "source": src, "errors": errs, "rows": rows}
            elif arena_entry is not None:
                arena_stale = True
                arena_entry = {**arena_entry, "errors": errs}
            else:
                logger.warning("desktop-usage leaderboards arena unavailable: %s", "; ".join(errs))
        if need_aa:
            models, snap, src, errs = fetch_aa(deadline)
            if models is not None:
                aa_entry = {"fetchedAt": now, "snapshotAt": snap, "source": src,
                            "errors": errs, "models": models}
            elif aa_entry is not None:
                aa_stale = True
                aa_entry = {**aa_entry, "errors": errs}
            else:
                logger.warning("desktop-usage leaderboards aa unavailable: %s", "; ".join(errs))
        if arena_entry is not None or aa_entry is not None:
            _write_cache(path, arena_entry, aa_entry)
    if arena_entry is None and aa_entry is None:
        raise LeaderboardsUnavailable("leaderboard data unavailable")

    arena_rows = arena_entry["rows"] if arena_entry else []
    aa_models = aa_entry["models"] if aa_entry else []
    points, join_stats = build_points(arena_rows, aa_models, local_models, configured_models)
    arena_meta = None
    if arena_entry is not None:
        arena_meta = {"board": arena_entry.get("board", "text"),
                      "publishDate": arena_entry.get("publishDate"),
                      "fetchedAt": arena_entry.get("fetchedAt"),
                      "source": "stale-cache" if arena_stale else arena_entry.get("source"),
                      "stale": arena_stale, "errors": arena_entry.get("errors", [])}
    aa_meta = None
    if aa_entry is not None:
        aa_meta = {"fetchedAt": aa_entry.get("fetchedAt"),
                   "snapshotAt": aa_entry.get("snapshotAt"),
                   "source": "stale-cache" if aa_stale else aa_entry.get("source"),
                   "stale": aa_stale, "errors": aa_entry.get("errors", [])}
    return {
        "generatedAt": now,
        "arena": arena_meta,
        "aa": aa_meta,
        "points": points,
        "stats": {"arenaCount": len(arena_rows), "aaCount": len(aa_models), **join_stats},
    }
