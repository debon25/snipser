"""Independent evaluation harness, leakage guard, and 20/10/3 journal for Kufar Sniper v4.0.4.

Guarantees:
1. Source databases are ALWAYS opened strictly read-only (?mode=ro + PRAGMA query_only=ON).
2. Strict temporal split (t_eval > T_split) and point-in-time reconstruction (<= t0):
   no future price drops, no future unavailability, no future exposure duration, and no
   future listings can leak into an evaluation at t0.
3. Strict phone/relist cluster split within (model, memory) using shared image paths,
   normalized text similarity (RapidFuzz), and corroborated seller names from
   account_parameters_json (immune to rotating encrypted account_id).
4. Explicit separation between observed asking prices (at t0 and last reduced asking price)
   and confirmed transaction prices (prediction_log).
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import importlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Sequence

try:
    from rapidfuzz import fuzz as rf_fuzz
except ImportError:  # pragma: no cover
    rf_fuzz = None
    from difflib import SequenceMatcher


for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:
            pass


GENERIC_SELLER_NAMES = frozenset({
    "", ".", "..", "...", "-", "—", "_",
    "пользователь", "продавец", "имя", "частное лицо",
    "минск", "куфар", "kufar", "user", "none", "null",
})

MODEL_FAMILIES = (
    ("iPhone 11", ("iPhone 11",)),
    ("iPhone 12", ("iPhone 12",)),
    ("iPhone 13", ("iPhone 13",)),
    ("iPhone 14", ("iPhone 14",)),
    ("iPhone 15", ("iPhone 15",)),
    ("iPhone 16", ("iPhone 16",)),
)

ASKING_RANGE_LABEL = "разброс цен объявлений (P25–P75), не прогноз цены сделки"


class LeakageError(AssertionError):
    """Raised when temporal or phone-cluster data leakage is detected."""


@contextmanager
def open_readonly_db(db_path: str | os.PathLike[str]):
    """Open SQLite strictly in read-only URI mode and enforce query_only."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Read-only source database not found: {resolved}")
    uri = resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON;")
        yield conn
    finally:
        conn.close()


_LEGACY_HELPERS_CACHE: dict[str, Any] | None = None


def load_legacy_sniper_helpers() -> dict[str, Any]:
    """Load pure parsing/pricing functions from sniper.py without touching real DB files."""
    global _LEGACY_HELPERS_CACHE
    if _LEGACY_HELPERS_CACHE is not None:
        return _LEGACY_HELPERS_CACHE

    if "sniper" in sys.modules:
        mod = sys.modules["sniper"]
    else:
        old_db = os.environ.get("DB_FILE")
        old_allow = os.environ.get("SNIPER_ALLOW_NEW_DB")
        old_token = os.environ.get("TG_TOKEN")
        old_chat = os.environ.get("TG_CHAT_ID")
        temp_dir = tempfile.TemporaryDirectory()
        try:
            os.environ["DB_FILE"] = str(Path(temp_dir.name) / "_eval_import_dummy.db")
            os.environ["SNIPER_ALLOW_NEW_DB"] = "1"
            os.environ["TG_TOKEN"] = ""
            os.environ["TG_CHAT_ID"] = ""
            mod = importlib.import_module("sniper")
            mod.close_db()
        finally:
            if old_db is None:
                os.environ.pop("DB_FILE", None)
            else:
                os.environ["DB_FILE"] = old_db
            if old_allow is None:
                os.environ.pop("SNIPER_ALLOW_NEW_DB", None)
            else:
                os.environ["SNIPER_ALLOW_NEW_DB"] = old_allow
            if old_token is None:
                os.environ.pop("TG_TOKEN", None)
            else:
                os.environ["TG_TOKEN"] = old_token
            if old_chat is None:
                os.environ.pop("TG_CHAT_ID", None)
            else:
                os.environ["TG_CHAT_ID"] = old_chat
            try:
                temp_dir.cleanup()
            except OSError:
                pass

    _LEGACY_HELPERS_CACHE = {
        "MODELS_WHITELIST": mod.MODELS_WHITELIST,
        "HEAVY_COSMETIC_MARKERS": mod.HEAVY_COSMETIC_MARKERS,
        "clean_text": mod.clean_text,
        "has_marker_without_negation": mod.has_marker_without_negation,
        "check_ad_parameters_defects": mod.check_ad_parameters_defects,
        "check_ban_markers": mod.check_ban_markers,
        "extract_battery_health": mod.extract_battery_health,
        "extract_color": mod.extract_color,
        "detect_box_state": mod.detect_box_state,
        "normalize_phone": mod.normalize_phone,
        "get_model_sample_floor": mod.get_model_sample_floor,
        "weighted_median": mod.weighted_median,
        "adjust_lot_market_price": mod.adjust_lot_market_price,
    }
    return _LEGACY_HELPERS_CACHE


def text_similarity(a: str, b: str, score_cutoff: float = 0.0) -> float:
    """Return normalized similarity in [0, 100] using RapidFuzz C++ SIMD prefiltering."""
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    if rf_fuzz is not None:
        r1 = rf_fuzz.ratio(a, b, score_cutoff=score_cutoff)
        if r1 >= 90.0:
            return float(r1)
        r2 = rf_fuzz.token_sort_ratio(a, b, score_cutoff=score_cutoff)
        return float(max(r1, r2))
    val = SequenceMatcher(None, a, b).ratio() * 100.0
    return val if val >= score_cutoff else 0.0


def normalize_text_for_clustering(subject: str | None, body: str | None) -> str:
    text = f"{subject or ''} {body or ''}".lower().replace("ё", "е").replace("\u00a0", " ")
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[^\w\s%]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:700]


def extract_seller_name(account_parameters_json: str | list[dict[str, Any]] | None) -> str:
    """Extract normalized seller name from account_parameters_json, ignoring rotating account_id."""
    if not account_parameters_json:
        return ""
    if isinstance(account_parameters_json, str):
        try:
            params = json.loads(account_parameters_json)
        except (ValueError, TypeError):
            return ""
    else:
        params = account_parameters_json
    if not isinstance(params, list):
        return ""
    for item in params:
        if not isinstance(item, dict):
            continue
        if item.get("p") in ("name", "contact_person", "seller_name"):
            raw = str(item.get("v") or item.get("vl") or "").strip().lower().replace("ё", "е")
            raw = re.sub(r"\s+", " ", raw)
            if len(raw) < 2 or raw in GENERIC_SELLER_NAMES:
                return ""
            return raw
    return ""


def canonicalize_image_path(raw_img: Any) -> str:
    if isinstance(raw_img, dict):
        path = str(raw_img.get("path") or raw_img.get("id") or raw_img.get("url") or "").strip()
    elif isinstance(raw_img, str):
        path = raw_img.strip()
    else:
        return ""
    if not path:
        return ""
    path = path.split("?", 1)[0].strip().lower()
    for prefix in ("https://rms.kufar.by/v1/gallery/", "http://rms.kufar.by/v1/gallery/", "/v1/gallery/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
    return path


def extract_images_from_payload(payload_str: str | None) -> tuple[str, ...]:
    if not payload_str:
        return ()
    try:
        data = json.loads(payload_str)
    except (ValueError, TypeError):
        return ()
    if not isinstance(data, dict):
        return ()
    imgs = data.get("images") or []
    if not isinstance(imgs, list):
        return ()
    seen: list[str] = []
    for im in imgs:
        canon = canonicalize_image_path(im)
        if canon and canon not in seen:
            seen.append(canon)
    return tuple(seen)


def parse_json_list(raw: str | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def model_family(model: str | None) -> str:
    if not model:
        return "Unrecognized"
    for family_label, prefixes in MODEL_FAMILIES:
        if any(model.startswith(p) for p in prefixes):
            return family_label
    return "Android / Other"


@dataclass(frozen=True)
class PriceEvent:
    ts: int
    id: int
    price_byn: float
    source: str


@dataclass(frozen=True)
class HistoricalAdRecord:
    """Immutable historical representation of an ad with full event timelines."""
    ad_id: str
    subject: str
    body: str
    region: str
    district: str
    company_ad: int
    model: str | None
    memory: int | None
    is_assumed_mem: bool
    battery_health: int | None
    color: str
    has_box: int | None
    has_defects: bool
    initial_status: str  # 'active', 'banned', 'ignored' (never future 'unavailable')
    ban_reason: str | None
    first_price_byn: float
    final_observed_price_byn: float
    list_time_ts: int
    first_seen_ts: int
    ad_parameters: tuple[dict[str, Any], ...]
    account_parameters_json: str
    seller_name: str
    norm_text: str
    ad_link: str
    confirmed_sale_price_byn: float | None = None
    confirmed_sale_ts: int | None = None
    price_events: tuple[PriceEvent, ...] = ()
    unavailable_timestamps: tuple[int, ...] = ()
    activity_timestamps: tuple[int, ...] = ()
    revision_images: tuple[tuple[int, tuple[str, ...]], ...] = ()

    def exists_at(self, t0: int) -> bool:
        return self.first_seen_ts <= t0

    def price_at(self, t0: int) -> float | None:
        """Strictly causal asking price at timestamp t0 (ignores all events > t0)."""
        if self.first_seen_ts > t0:
            return None
        chosen: float | None = None
        for ev in self.price_events:
            if ev.ts <= t0:
                chosen = ev.price_byn
            else:
                break
        if chosen is not None and chosen > 0:
            return chosen
        return self.first_price_byn if self.first_price_byn > 0 else None

    def is_active_at(self, t0: int) -> bool:
        """Strictly causal availability check at timestamp t0."""
        if self.first_seen_ts > t0:
            return False
        if self.initial_status in ("banned", "ignored"):
            return False
        last_unavail: int | None = None
        for uts in self.unavailable_timestamps:
            if uts <= t0:
                last_unavail = uts
            else:
                break
        if last_unavail is None:
            return True
        # Re-activated after last_unavail and <= t0?
        for ev in self.price_events:
            if last_unavail < ev.ts <= t0:
                return True
        return False

    def last_seen_at(self, t0: int) -> int:
        """Latest causal observation timestamp <= t0, invariant to writes after t0."""
        if self.first_seen_ts > t0:
            raise LeakageError(f"Ad {self.ad_id} accessed before first_seen_ts ({self.first_seen_ts} > {t0})")
        idx = bisect_right(self.activity_timestamps, t0)
        if idx > 0:
            return max(self.first_seen_ts, self.activity_timestamps[idx - 1])
        return self.first_seen_ts

    def images_at(self, t0: int) -> frozenset[str]:
        """Image paths observed at or before t0."""
        if self.first_seen_ts > t0:
            return frozenset()
        collected: set[str] = set()
        for obs_ts, paths in self.revision_images:
            if obs_ts <= t0:
                collected.update(paths)
        return frozenset(collected)

    def exposure_days_at(self, t0: int) -> float:
        eff_list_ts = min(self.list_time_ts or self.first_seen_ts, t0)
        return max(0.0, (t0 - eff_list_ts) / 86400.0)


@dataclass(frozen=True)
class PointInTimeAdView:
    """Sanitized view of an ad at moment t0 — contains ZERO post-t0 fields."""
    ad_id: str
    cluster_id: str
    subject: str
    body: str
    region: str
    district: str
    company_ad: int
    model: str | None
    memory: int | None
    is_assumed_mem: bool
    battery_health: int | None
    color: str
    has_box: int | None
    has_defects: bool
    condition_bucket: str  # 'clean', 'defective', 'assumed_memory', 'banned_or_other'
    status_at_t0: str      # 'active', 'unavailable', 'banned', 'ignored'
    ban_reason: str | None
    price_byn_at_t0: float
    list_time_ts: int
    first_seen_ts: int
    last_seen_ts_at_t0: int
    exposure_days_at_t0: float
    seller_name: str
    image_paths: frozenset[str]
    ad_parameters: tuple[dict[str, Any], ...]
    account_parameters_json: str
    ad_link: str


@dataclass(frozen=True)
class PriceEstimateResult:
    estimator_name: str
    status: str  # 'ok', 'low_sample', 'insufficient_data', 'unsupported'
    point_byn: float | None
    showcase_byn: float | None = None
    p25_byn: float | None = None
    p75_byn: float | None = None
    sample_size: int = 0
    freshness_median_hours: float | None = None
    comparable_ad_ids: tuple[str, ...] = ()
    range_label: str = ASKING_RANGE_LABEL
    note: str = ""

    @property
    def has_numeric_estimate(self) -> bool:
        return (
            self.status in ("ok", "low_sample")
            and self.point_byn is not None
            and math.isfinite(self.point_byn)
            and self.point_byn > 0
        )


def classify_condition_bucket(
    status_at_t0: str,
    ban_reason: str | None,
    has_defects: bool,
    is_assumed_mem: bool,
) -> str:
    if status_at_t0 in ("banned", "ignored") or ban_reason:
        return "banned_or_other"
    if is_assumed_mem:
        return "assumed_memory"
    if has_defects:
        return "defective"
    return "clean"


class _UnionFind:
    def __init__(self, keys: Iterable[str]):
        self.parent = {k: k for k in keys}

    def find(self, x: str) -> str:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb


def is_distinctive_seller_name(name: str, global_name_counts: Counter[str], company_ad: int = 0) -> bool:
    if not name:
        return False
    if company_ad == 1:
        return True
    if " " in name or any(ch.isdigit() for ch in name):
        return True
    if any("a" <= ch <= "z" for ch in name):
        return True
    return global_name_counts.get(name, 0) <= 5


def build_phone_clusters(
    records: Sequence[HistoricalAdRecord] | list[HistoricalAdRecord],
    as_of_ts: int,
    text_sim_threshold: float = 88.0,
    corroborated_sim_threshold: float = 62.0,
    strict_same_seller_name: bool = False,
) -> dict[str, str]:
    """Cluster same-phone relists and multi-copy duplicates using ONLY observations <= as_of_ts.

    Links two ads within the same (model, memory) when ANY of the following holds:
    1. Shared canonical image path observed at <= as_of_ts.
    2. High normalized text similarity (RapidFuzz >= text_sim_threshold, min 20 chars).
    3. Matching non-generic seller name in account_parameters_json:
       - unconditionally if strict_same_seller_name=True or seller name is distinctive;
       - with corroboration (moderate text similarity >= 62%, or matching known district
         + battery/color, or matching explicit battery + similar asking price) when the
         seller name is a high-frequency first name across Minsk (e.g. 'александр').
    """
    eligible = [r for r in records if r.first_seen_ts <= as_of_ts]
    uf = _UnionFind(r.ad_id for r in eligible)

    global_name_counts: Counter[str] = Counter(
        r.seller_name for r in eligible if r.seller_name
    )

    by_mm: dict[tuple[str, int], list[HistoricalAdRecord]] = defaultdict(list)
    for r in eligible:
        if r.model is not None and r.memory is not None:
            by_mm[(r.model, int(r.memory))].append(r)

    images_cache = {r.ad_id: r.images_at(as_of_ts) for r in eligible}
    prices_cache = {r.ad_id: (r.price_at(as_of_ts) or r.first_price_byn) for r in eligible}

    # Fast exact index for image paths within (model, memory)
    for mm, group in by_mm.items():
        img_owner: dict[str, str] = {}
        for rec in group:
            for img_path in images_cache[rec.ad_id]:
                prev = img_owner.get(img_path)
                if prev is not None:
                    uf.union(prev, rec.ad_id)
                else:
                    img_owner[img_path] = rec.ad_id

        n = len(group)
        for i in range(n):
            a = group[i]
            a_text = a.norm_text
            a_len = len(a_text)
            a_price = prices_cache[a.ad_id]
            for j in range(i + 1, n):
                b = group[j]
                if uf.find(a.ad_id) == uf.find(b.ad_id):
                    continue

                b_text = b.norm_text
                b_len = len(b_text)
                same_seller = bool(a.seller_name and a.seller_name == b.seller_name)
                clean_a_body = normalize_text_for_clustering("", a.body)
                clean_b_body = normalize_text_for_clustering("", b.body)
                sim = 0.0
                if a_len >= 20 and b_len >= 20:
                    # Length ratio filter avoids pointless Levenshtein on unrelated texts
                    longer = max(a_len, b_len)
                    shorter = min(a_len, b_len)
                    if shorter / longer >= 0.45 or same_seller:
                        sim = text_similarity(a_text, b_text)

                body_sim = (
                    text_similarity(clean_a_body, clean_b_body)
                    if len(clean_a_body) >= 45 and len(clean_b_body) >= 45
                    else 0.0
                )
                if body_sim >= max(90.0, text_sim_threshold) or (same_seller and sim >= text_sim_threshold):
                    uf.union(a.ad_id, b.ad_id)
                    continue

                if a.seller_name and a.seller_name == b.seller_name:
                    if strict_same_seller_name or is_distinctive_seller_name(
                        a.seller_name, global_name_counts, max(a.company_ad, b.company_ad)
                    ):
                        uf.union(a.ad_id, b.ad_id)
                        continue

                    same_known_district = (
                        bool(a.district)
                        and a.district != "Не указан"
                        and a.district == b.district
                    )
                    same_battery = (
                        a.battery_health is not None
                        and a.battery_health == b.battery_health
                    )
                    same_known_color = (
                        bool(a.color)
                        and a.color != "не указан"
                        and a.color == b.color
                    )
                    close_price = abs(a_price - prices_cache[b.ad_id]) <= 20.0

                    if (
                        sim >= corroborated_sim_threshold
                        or (same_known_district and (same_battery or same_known_color))
                        or (same_battery and close_price)
                    ):
                        uf.union(a.ad_id, b.ad_id)

    clusters: dict[str, str] = {}
    for r in eligible:
        root = uf.find(r.ad_id)
        mm_prefix = f"{r.model or 'unknown'}_{r.memory or 0}GB"
        clusters[r.ad_id] = f"{mm_prefix}::cluster::{root}"
    return clusters


class HistoricalDataset:
    """Read-only loader and point-in-time snapshot builder for sniper.db."""

    def __init__(self, records: list[HistoricalAdRecord]):
        self.records: list[HistoricalAdRecord] = sorted(
            records, key=lambda r: (r.first_seen_ts, r.ad_id)
        )
        self._record_ts: list[int] = [r.first_seen_ts for r in self.records]
        self.by_id: dict[str, HistoricalAdRecord] = {r.ad_id: r for r in self.records}
        self._cluster_index_cache: dict[bool, tuple[list[tuple[int, str, str]], list[tuple[int, str, str]], dict[str, list[int]]]] = {}
        # Text/seller pair features depend only on immutable listing text, seller, district,
        # battery, color and first_seen_ts. They are cached separately so a black-box
        # pollution probe can reuse them while recomputing every time-dependent feature.
        self._text_index_cache: dict[bool, tuple[list[tuple[int, str, str]], list[tuple[int, str, str]]]] = {}

    def adopt_text_index_from(self, other: "HistoricalDataset") -> None:
        """Reuse immutable text-pair features of a dataset with identical listing texts.

        Only valid when every shared ad_id has identical subject/body/seller/district/
        battery/color/first_seen_ts (true for the future-pollution probe). Ads absent from
        `other` (e.g. injected future listings) get no text edges, which is irrelevant at t0
        because any edge with such an ad is born after t0.
        """
        for flag, payload in other._text_index_cache.items():
            self._text_index_cache[flag] = payload
        self._cluster_index_cache.clear()

    def _build_text_index(self, strict_same_seller_name: bool, by_mm: dict[tuple[str, int], list[HistoricalAdRecord]]):
        cached = self._text_index_cache.get(strict_same_seller_name)
        if cached is not None:
            return cached
        text_edges: list[tuple[int, str, str]] = []
        dynamic_pairs: list[tuple[int, str, str]] = []
        norm_body_map = {
            r.ad_id: normalize_text_for_clustering("", r.body)
            for r in self.records
            if r.model is not None
        }
        for _, group in by_mm.items():
            n = len(group)
            bodies_cache = [norm_body_map[r.ad_id] for r in group]
            body_lens = [len(s) for s in bodies_cache]
            for i in range(n):
                a = group[i]
                a_text = a.norm_text
                a_len = len(a_text)
                clean_a_body = bodies_cache[i]
                ca_len = body_lens[i]
                for j in range(i + 1, n):
                    b = group[j]
                    born_ts = max(a.first_seen_ts, b.first_seen_ts)
                    same_seller = bool(a.seller_name and a.seller_name == b.seller_name)
                    cb_len = body_lens[j]

                    # Cross-seller text-only merge requires a substantive description (>=45 chars)
                    body_sim = 0.0
                    if ca_len >= 45 and cb_len >= 45 and min(ca_len, cb_len) / max(ca_len, cb_len) >= 0.70:
                        body_sim = text_similarity(clean_a_body, bodies_cache[j], score_cutoff=90.0)
                    if body_sim >= 90.0:
                        text_edges.append((born_ts, a.ad_id, b.ad_id))
                        continue
                    if not same_seller:
                        continue

                    b_text = b.norm_text
                    sim = (
                        text_similarity(a_text, b_text, score_cutoff=62.0)
                        if a_len >= 20 and len(b_text) >= 20
                        else 0.0
                    )
                    static_distinctive = (
                        strict_same_seller_name
                        or max(a.company_ad, b.company_ad) == 1
                        or " " in a.seller_name
                        or any(ch.isdigit() or ("a" <= ch <= "z") for ch in a.seller_name)
                    )
                    same_known_district = bool(a.district) and a.district != "Не указан" and a.district == b.district
                    same_battery = a.battery_health is not None and a.battery_health == b.battery_health
                    same_known_color = bool(a.color) and a.color != "не указан" and a.color == b.color
                    if (
                        sim >= 62.0
                        or static_distinctive
                        or (same_known_district and (same_battery or same_known_color))
                    ):
                        text_edges.append((born_ts, a.ad_id, b.ad_id))
                    else:
                        dynamic_pairs.append((born_ts, a.ad_id, b.ad_id))
        result = (text_edges, dynamic_pairs)
        self._text_index_cache[strict_same_seller_name] = result
        return result

    def _ensure_cluster_index(self, strict_same_seller_name: bool):
        cached = self._cluster_index_cache.get(strict_same_seller_name)
        if cached is not None:
            return cached

        seller_ts_map: dict[str, list[int]] = defaultdict(list)
        by_mm: dict[tuple[str, int], list[HistoricalAdRecord]] = defaultdict(list)
        for r in self.records:
            if r.seller_name:
                seller_ts_map[r.seller_name].append(r.first_seen_ts)
            if r.model is not None and r.memory is not None:
                by_mm[(r.model, int(r.memory))].append(r)
        for s_list in seller_ts_map.values():
            s_list.sort()

        static_edges: list[tuple[int, str, str]] = []
        for _, group in by_mm.items():
            # 1. Exact image path birth timestamps (recomputed per dataset: time-dependent)
            img_births: dict[str, list[tuple[int, str]]] = defaultdict(list)
            for rec in group:
                earliest_per_img: dict[str, int] = {}
                for obs_ts, paths in rec.revision_images:
                    eff_ts = max(rec.first_seen_ts, obs_ts)
                    for p in paths:
                        if p not in earliest_per_img or eff_ts < earliest_per_img[p]:
                            earliest_per_img[p] = eff_ts
                for p, b_ts in earliest_per_img.items():
                    img_births[p].append((b_ts, rec.ad_id))

            for births in img_births.values():
                if len(births) > 1:
                    births.sort(key=lambda x: x[0])
                    t0_anchor, id_anchor = births[0]
                    for t_other, id_other in births[1:]:
                        static_edges.append((max(t0_anchor, t_other), id_anchor, id_other))

        # 2. Text similarity and seller linkages (immutable features)
        text_edges, dynamic_pairs = self._build_text_index(strict_same_seller_name, by_mm)
        static_edges.extend(e for e in text_edges if e[1] in self.by_id and e[2] in self.by_id)
        dyn = [d for d in dynamic_pairs if d[1] in self.by_id and d[2] in self.by_id]

        static_edges.sort(key=lambda x: x[0])
        dyn.sort(key=lambda x: x[0])
        result = (static_edges, dyn, seller_ts_map)
        self._cluster_index_cache[strict_same_seller_name] = result
        return result

    def clusters_at(self, as_of_ts: int, strict_same_seller_name: bool = False) -> dict[str, str]:
        """Exact causal phone clustering at as_of_ts using pre-indexed pairwise features."""
        static_edges, dynamic_pairs, seller_ts_map = self._ensure_cluster_index(strict_same_seller_name)
        hi = bisect_right(self._record_ts, as_of_ts)
        eligible = self.records[:hi]
        uf = _UnionFind(r.ad_id for r in eligible)

        for edge_ts, aid, bid in static_edges:
            if edge_ts > as_of_ts:
                break
            uf.union(aid, bid)

        for born_ts, aid, bid in dynamic_pairs:
            if born_ts > as_of_ts:
                break
            if uf.find(aid) == uf.find(bid):
                continue
            a = self.by_id[aid]
            b = self.by_id[bid]
            s_ts = seller_ts_map.get(a.seller_name, [])
            causal_freq = bisect_right(s_ts, as_of_ts)
            if causal_freq <= 5:
                uf.union(aid, bid)
                continue
            if a.battery_health is not None and a.battery_health == b.battery_health:
                pa = a.price_at(as_of_ts) or a.first_price_byn
                pb = b.price_at(as_of_ts) or b.first_price_byn
                if abs(pa - pb) <= 20.0:
                    uf.union(aid, bid)

        clusters: dict[str, str] = {}
        for r in eligible:
            root = uf.find(r.ad_id)
            mm_prefix = f"{r.model or 'unknown'}_{r.memory or 0}GB"
            clusters[r.ad_id] = f"{mm_prefix}::cluster::{root}"
        return clusters

    @classmethod
    def from_sqlite(cls, db_path: str | os.PathLike[str], region_filter: str | None = "Минск") -> "HistoricalDataset":
        with open_readonly_db(db_path) as conn:
            return cls.from_connection(conn, region_filter=region_filter)

    @classmethod
    def from_connection(cls, conn: sqlite3.Connection, region_filter: str | None = "Минск") -> "HistoricalDataset":
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "ml_ads" not in tables:
            raise ValueError("Database does not contain required table 'ml_ads'")

        ml_cols = {r[1] for r in conn.execute("PRAGMA table_info(ml_ads)").fetchall()}

        price_by_ad: dict[str, list[PriceEvent]] = defaultdict(list)
        activity_by_ad: dict[str, list[int]] = defaultdict(list)
        if "price_history" in tables:
            for row in conn.execute("SELECT id, ad_id, price_byn, ts, source FROM price_history ORDER BY ts ASC, id ASC"):
                aid = str(row["ad_id"])
                ts_val = int(row["ts"] or 0)
                price_by_ad[aid].append(
                    PriceEvent(
                        ts=ts_val,
                        id=int(row["id"]),
                        price_byn=float(row["price_byn"] or 0.0),
                        source=str(row["source"] or "feed"),
                    )
                )
                if ts_val > 0:
                    activity_by_ad[aid].append(ts_val)

        unavail_by_ad: dict[str, list[int]] = defaultdict(list)
        if "availability_history" in tables:
            for row in conn.execute(
                "SELECT ad_id, observed_ts, last_active_ts, observation FROM availability_history ORDER BY observed_ts ASC, id ASC"
            ):
                aid = str(row["ad_id"])
                obs_ts = int(row["observed_ts"] or 0)
                if row["observation"] == "unavailable" and obs_ts > 0:
                    unavail_by_ad[aid].append(obs_ts)
                last_act = row["last_active_ts"]
                if last_act is not None and int(last_act) > 0 and int(last_act) <= obs_ts:
                    activity_by_ad[aid].append(int(last_act))

        rev_images_by_ad: dict[str, list[tuple[int, tuple[str, ...]]]] = defaultdict(list)
        if "feed_inbox" in tables:
            for row in conn.execute("SELECT ad_id, observed_ts, payload FROM feed_inbox"):
                aid = str(row["ad_id"])
                obs_ts = int(row["observed_ts"] or 0)
                imgs = extract_images_from_payload(row["payload"])
                if imgs and obs_ts > 0:
                    rev_images_by_ad[aid].append((obs_ts, imgs))
                if obs_ts > 0:
                    activity_by_ad[aid].append(obs_ts)

        where_sql = "WHERE region = ?" if region_filter else ""
        params = (region_filter,) if region_filter else ()
        raw_ads = conn.execute(f"SELECT * FROM ml_ads {where_sql}", params).fetchall()

        has_revisions = "ad_revisions" in tables
        records: list[HistoricalAdRecord] = []

        for row in raw_ads:
            aid = str(row["ad_id"])
            first_seen = int(row["first_seen_ts"] or row["list_time_ts"] or 0)
            list_ts = int(row["list_time_ts"] or first_seen)
            raw_status = str(row["status"] or "active")
            ban_reason = row["ban_reason"] if "ban_reason" in ml_cols else None

            if raw_status in ("banned", "ignored"):
                initial_status = raw_status
            else:
                initial_status = "active"

            # Legacy migration unavailability <= unavailable_detected_ts
            if "unavailable_detected_ts" in ml_cols and row["unavailable_detected_ts"] is not None:
                udet = int(row["unavailable_detected_ts"])
                if udet > 0:
                    unavail_by_ad[aid].append(udet)

            if has_revisions and row["model"] is not None and aid not in rev_images_by_ad:
                rev_row = conn.execute(
                    "SELECT observed_ts, payload, source FROM ad_revisions WHERE ad_id=? ORDER BY observed_ts DESC LIMIT 1",
                    (aid,),
                ).fetchone()
                if rev_row and rev_row["source"] in ("feed", "detail"):
                    obs_ts = int(rev_row["observed_ts"] or first_seen)
                    imgs = extract_images_from_payload(rev_row["payload"])
                    if imgs:
                        rev_images_by_ad[aid].append((obs_ts, imgs))

            if has_revisions and row["model"] is not None:
                r_max = conn.execute(
                    "SELECT observed_ts FROM ad_revisions WHERE ad_id=? ORDER BY observed_ts DESC LIMIT 1",
                    (aid,),
                ).fetchone()
                if r_max and r_max[0] is not None and int(r_max[0]) > 0:
                    activity_by_ad[aid].append(int(r_max[0]))

            evs = price_by_ad.get(aid, [])
            first_price = float(
                row["first_price_byn"]
                or (evs[0].price_byn if evs else 0.0)
                or row["price_byn"]
                or 0.0
            )
            final_price = float(
                (evs[-1].price_byn if evs else 0.0)
                or row["price_byn"]
                or first_price
            )

            act_list = sorted(set([first_seen, *activity_by_ad.get(aid, [])]))
            unavail_list = sorted(set(unavail_by_ad.get(aid, [])))
            # Note: if an ad in a synthetic test DB has no revisions/price_history and last_seen_ts
            # was set at creation, only include last_seen_ts if no post-creation events exist and status='active'
            if not has_revisions and not evs and row["last_seen_ts"]:
                ls_val = int(row["last_seen_ts"])
                if ls_val >= first_seen:
                    act_list = sorted(set([*act_list, first_seen]))

            acc_json = str(row["account_parameters_json"] or "[]") if "account_parameters_json" in ml_cols else "[]"
            subj = str(row["subject"] or "")
            body = str(row["body"] or "")
            has_box_raw = row["has_box"] if "has_box" in ml_cols else None
            has_box = int(has_box_raw) if has_box_raw in (0, 1) else None

            confirmed_price = (
                float(row["confirmed_sale_price"])
                if ("confirmed_sale_price" in ml_cols and row["confirmed_sale_price"] is not None)
                else None
            )
            confirmed_ts = (
                int(row["confirmed_sale_ts"])
                if ("confirmed_sale_ts" in ml_cols and row["confirmed_sale_ts"] is not None)
                else None
            )

            rev_imgs_sorted = tuple(sorted(rev_images_by_ad.get(aid, []), key=lambda x: x[0]))

            records.append(
                HistoricalAdRecord(
                    ad_id=aid,
                    subject=subj,
                    body=body,
                    region=str(row["region"] or "Минск"),
                    district=str(row["district"] or "Не указан"),
                    company_ad=int(row["company_ad"] or 0) if row["company_ad"] is not None else 0,
                    model=row["model"],
                    memory=int(row["memory"]) if row["memory"] is not None else None,
                    is_assumed_mem=bool(row["is_assumed_mem"]) if row["is_assumed_mem"] is not None else True,
                    battery_health=int(row["battery_health"]) if row["battery_health"] is not None else None,
                    color=str(row["color"] or "не указан"),
                    has_box=has_box,
                    has_defects=bool(row["has_defects"]) if row["has_defects"] is not None else False,
                    initial_status=initial_status,
                    ban_reason=ban_reason,
                    first_price_byn=first_price,
                    final_observed_price_byn=final_price,
                    list_time_ts=list_ts,
                    first_seen_ts=first_seen,
                    ad_parameters=tuple(parse_json_list(row["ad_parameters_json"] if "ad_parameters_json" in ml_ads_col_check(ml_cols) else "[]")),
                    account_parameters_json=acc_json,
                    seller_name=extract_seller_name(acc_json),
                    norm_text=normalize_text_for_clustering(subj, body),
                    ad_link=str(row["ad_link"] or f"https://www.kufar.by/item/{aid}"),
                    confirmed_sale_price_byn=confirmed_price,
                    confirmed_sale_ts=confirmed_ts,
                    price_events=tuple(evs),
                    unavailable_timestamps=tuple(unavail_list),
                    activity_timestamps=tuple(act_list),
                    revision_images=rev_imgs_sorted,
                )
            )

        return cls(records)

    def choose_split_timestamp(self, quantile: float = 0.75) -> int:
        """Choose T_split on recognized valid ads so ~25% newest ads form the holdout period."""
        eligible_ts = sorted(
            r.first_seen_ts
            for r in self.records
            if r.model is not None and r.initial_status == "active" and r.first_seen_ts > 0
        )
        if not eligible_ts:
            raise ValueError("No eligible recognized ads found to determine T_split")
        idx = min(len(eligible_ts) - 1, max(0, int(len(eligible_ts) * quantile)))
        return eligible_ts[idx]

    def build_temporal_cluster_split(
        self,
        split_ts: int,
        strict_same_seller_name: bool = False,
    ) -> dict[str, Any]:
        """Split dataset at split_ts and purge ALL phone clusters touching Reference (<= split_ts)."""
        # Cluster over all observed ads up to max timestamp to detect cross-split relists
        max_ts = max((r.first_seen_ts for r in self.records), default=split_ts)
        global_clusters = self.clusters_at(
            as_of_ts=max_ts,
            strict_same_seller_name=strict_same_seller_name,
        )

        ref_records = [r for r in self.records if r.first_seen_ts <= split_ts]
        raw_eval_records = [r for r in self.records if r.first_seen_ts > split_ts]

        ref_clusters = {global_clusters[r.ad_id] for r in ref_records}

        leaked_relists_removed: list[str] = []
        intra_eval_duplicates_removed: list[str] = []
        seen_eval_clusters: set[str] = set()
        clean_eval_records: list[HistoricalAdRecord] = []

        helpers = load_legacy_sniper_helpers()
        get_floor = helpers["get_model_sample_floor"]

        for rec in sorted(raw_eval_records, key=lambda r: (r.first_seen_ts, r.ad_id)):
            if rec.model is None or rec.memory is None or rec.initial_status != "active":
                continue
            p0 = rec.price_at(rec.first_seen_ts)
            if p0 is None or p0 < get_floor(rec.model) or p0 > 5500:
                continue

            cid = global_clusters[rec.ad_id]
            if cid in ref_clusters:
                leaked_relists_removed.append(rec.ad_id)
                continue
            if cid in seen_eval_clusters:
                intra_eval_duplicates_removed.append(rec.ad_id)
                continue

            seen_eval_clusters.add(cid)
            clean_eval_records.append(rec)

        return {
            "split_ts": split_ts,
            "reference_records": ref_records,
            "raw_eval_count": len(raw_eval_records),
            "eval_records": clean_eval_records,
            "leaked_relists_removed": leaked_relists_removed,
            "intra_eval_duplicates_removed": intra_eval_duplicates_removed,
            "reference_clusters": ref_clusters,
            "eval_clusters": seen_eval_clusters,
            "global_clusters": global_clusters,
        }

    def snapshot_for_target(
        self,
        target_ad_id: str,
        t0: int | None = None,
        strict_same_seller_name: bool = False,
        model_filter: str | None = None,
    ) -> tuple[PointInTimeAdView, list[PointInTimeAdView]]:
        """Build causal point-in-time view at t0 with target and its entire phone cluster excluded."""
        target_rec = self.by_id[target_ad_id]
        eval_t0 = int(t0 if t0 is not None else target_rec.first_seen_ts)
        if eval_t0 < target_rec.first_seen_ts:
            raise LeakageError(
                f"Cannot evaluate target {target_ad_id} at t0={eval_t0} before its first_seen_ts={target_rec.first_seen_ts}"
            )

        hi = bisect_right(self._record_ts, eval_t0)
        causal_records = self.records[:hi]
        causal_clusters = self.clusters_at(
            as_of_ts=eval_t0,
            strict_same_seller_name=strict_same_seller_name,
        )
        target_cluster = causal_clusters[target_ad_id]
        target_view = self._to_view(target_rec, eval_t0, target_cluster)

        comparables: list[PointInTimeAdView] = []
        for rec in causal_records:
            if rec.ad_id == target_ad_id:
                continue
            if rec.model is None or rec.initial_status in ("banned", "ignored"):
                continue
            if model_filter is not None and rec.model != model_filter:
                continue
            cid = causal_clusters[rec.ad_id]
            if cid == target_cluster:
                continue
            view = self._to_view(rec, eval_t0, cid)
            if view.last_seen_ts_at_t0 > eval_t0 or view.first_seen_ts > eval_t0:
                raise LeakageError(f"Future timestamp leaked into view for {rec.ad_id}")
            comparables.append(view)

        return target_view, comparables

    @staticmethod
    def _to_view(rec: HistoricalAdRecord, t0: int, cluster_id: str) -> PointInTimeAdView:
        price_t0 = rec.price_at(t0)
        if price_t0 is None:
            raise LeakageError(f"Ad {rec.ad_id} has no causal price at t0={t0}")
        if rec.initial_status in ("banned", "ignored"):
            status_t0 = rec.initial_status
        else:
            status_t0 = "active" if rec.is_active_at(t0) else "unavailable"

        bucket = classify_condition_bucket(
            status_at_t0=status_t0,
            ban_reason=rec.ban_reason,
            has_defects=rec.has_defects,
            is_assumed_mem=rec.is_assumed_mem,
        )
        return PointInTimeAdView(
            ad_id=rec.ad_id,
            cluster_id=cluster_id,
            subject=rec.subject,
            body=rec.body,
            region=rec.region,
            district=rec.district,
            company_ad=rec.company_ad,
            model=rec.model,
            memory=rec.memory,
            is_assumed_mem=rec.is_assumed_mem,
            battery_health=rec.battery_health,
            color=rec.color,
            has_box=rec.has_box,
            has_defects=rec.has_defects,
            condition_bucket=bucket,
            status_at_t0=status_t0,
            ban_reason=rec.ban_reason,
            price_byn_at_t0=price_t0,
            list_time_ts=rec.list_time_ts,
            first_seen_ts=rec.first_seen_ts,
            last_seen_ts_at_t0=rec.last_seen_at(t0),
            exposure_days_at_t0=rec.exposure_days_at(t0),
            seller_name=rec.seller_name,
            image_paths=rec.images_at(t0),
            ad_parameters=rec.ad_parameters,
            account_parameters_json=rec.account_parameters_json,
            ad_link=rec.ad_link,
        )


def ml_ads_col_check(cols: set[str]) -> set[str]:
    return cols


def materialize_sanitized_sqlite(
    comparables: Iterable[PointInTimeAdView],
    t0: int,
) -> sqlite3.Connection:
    """Create an in-memory SQLite DB containing ONLY causal <= t0 comparables (zero future data)."""
    mem_conn = sqlite3.connect(":memory:")
    mem_conn.row_factory = sqlite3.Row
    mem_conn.executescript(
        """
        CREATE TABLE ml_ads (
            ad_id TEXT PRIMARY KEY,
            account_id TEXT,
            subject TEXT,
            body TEXT,
            price_byn REAL,
            first_price_byn REAL,
            price_usd REAL,
            currency TEXT,
            company_ad INTEGER,
            images_count INTEGER,
            region TEXT,
            district TEXT,
            ad_parameters_json TEXT,
            account_parameters_json TEXT,
            paid_services_json TEXT,
            model TEXT,
            memory INTEGER,
            is_assumed_mem INTEGER,
            battery_health INTEGER,
            color TEXT,
            has_box INTEGER,
            has_defects INTEGER,
            status TEXT,
            ban_reason TEXT,
            list_time_ts INTEGER,
            first_seen_ts INTEGER,
            last_seen_ts INTEGER,
            last_active_ts INTEGER,
            unavailable_detected_ts INTEGER,
            unavailable_reason TEXT,
            sold_ts INTEGER,
            days_on_market REAL,
            estimated_sold_price REAL,
            confirmed_sale_price REAL,
            confirmed_sale_ts INTEGER,
            price_drops_count INTEGER DEFAULT 0,
            ad_link TEXT
        );
        CREATE INDEX idx_mem_ml_model ON ml_ads(model, memory, status, last_seen_ts);
        """
    )
    rows_to_insert = []
    for c in comparables:
        if c.first_seen_ts > t0 or c.last_seen_ts_at_t0 > t0:
            raise LeakageError(f"Attempted to materialize post-t0 row {c.ad_id}")
        rows_to_insert.append(
            (
                c.ad_id,
                "",  # Rotating encrypted account_id intentionally blanked
                c.subject,
                c.body,
                c.price_byn_at_t0,
                c.price_byn_at_t0,
                None,
                "BYN",
                c.company_ad,
                len(c.image_paths),
                c.region,
                c.district,
                json.dumps(list(c.ad_parameters), ensure_ascii=False),
                c.account_parameters_json,
                "{}",
                c.model,
                c.memory,
                1 if c.is_assumed_mem else 0,
                c.battery_health,
                c.color,
                c.has_box,
                1 if c.has_defects else 0,
                c.status_at_t0,
                c.ban_reason,
                min(c.list_time_ts, t0),
                c.first_seen_ts,
                c.last_seen_ts_at_t0,
                c.last_seen_ts_at_t0 if c.status_at_t0 == "active" else None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                0,
                c.ad_link,
            )
        )
    mem_conn.executemany(
        """
        INSERT INTO ml_ads (
            ad_id, account_id, subject, body, price_byn, first_price_byn, price_usd, currency,
            company_ad, images_count, region, district, ad_parameters_json, account_parameters_json,
            paid_services_json, model, memory, is_assumed_mem, battery_health, color,
            has_box, has_defects, status, ban_reason, list_time_ts, first_seen_ts, last_seen_ts,
            last_active_ts, unavailable_detected_ts, unavailable_reason, sold_ts, days_on_market,
            estimated_sold_price, confirmed_sale_price, confirmed_sale_ts, price_drops_count, ad_link
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows_to_insert,
    )
    mem_conn.commit()
    return mem_conn


def quantile_linear(sorted_vals: list[float], q: float) -> float:
    """Linearly interpolated quantile (matches statistics.quantiles / numpy 'linear')."""
    if not sorted_vals:
        raise ValueError("Cannot compute quantile of empty sequence")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


class LegacyV403Estimator:
    """Point-in-time reconstruction of sniper.py v4.0.3 formula on causal snapshot <= t0."""

    name = "legacy_v403"

    def __init__(self, active_window_days: float = 14.0):
        self.active_window_days = active_window_days
        self.h = load_legacy_sniper_helpers()
        self.whitelist_map = {
            item[0]: {"type": item[1], "valid_memories": item[3]}
            for item in self.h["MODELS_WHITELIST"]
        }
        self._subject_ok_cache: dict[tuple[str, str, str], bool] = {}

    def _is_subject_clean_for_showcase(self, comp: PointInTimeAdView, phone_type: str, model: str) -> bool:
        key = (comp.ad_id, comp.subject, model)
        cached = self._subject_ok_cache.get(key)
        if cached is not None:
            return cached
        check_ban = self.h["check_ban_markers"]
        has_marker = self.h["has_marker_without_negation"]
        heavy_markers = self.h["HEAVY_COSMETIC_MARKERS"] + ["нюанс", "дефект", "срочно"]
        ok = not (
            check_ban(comp.subject, "", phone_type, model, list(comp.ad_parameters))
            or any(has_marker(comp.subject, m) for m in heavy_markers)
        )
        self._subject_ok_cache[key] = ok
        return ok

    def _raw_showcase_for_mem(
        self,
        model: str,
        phone_type: str,
        valid_memories: list[int],
        target_memory: int,
        comparables: list[PointInTimeAdView],
        t0: int,
    ) -> tuple[float | None, int, list[str], float | None, float | None]:
        min_floor = self.h["get_model_sample_floor"](model)
        window_cutoff = t0 - int(self.active_window_days * 86400)

        weighted_prices: list[tuple[float, float, str]] = []
        for comp in comparables:
            if comp.region != "Минск" or comp.status_at_t0 != "active":
                continue
            if comp.company_ad == 1:
                continue
            if comp.last_seen_ts_at_t0 < window_cutoff and comp.first_seen_ts < window_cutoff:
                continue
            if comp.model != model or comp.memory != target_memory:
                continue
            p_byn = comp.price_byn_at_t0
            if p_byn < min_floor or p_byn > 5500:
                continue
            if not self._is_subject_clean_for_showcase(comp, phone_type, model):
                continue

            days_old = comp.exposure_days_at_t0
            weight = max(0.30, 1.0 - 0.02 * days_old)
            if comp.is_assumed_mem and len(valid_memories) > 1:
                weight *= 0.5
            weighted_prices.append((p_byn, weight, comp.ad_id))

        n = len(weighted_prices)
        if n < 3:
            return None, n, [x[2] for x in weighted_prices], None, None

        weighted_prices.sort(key=lambda x: x[0])
        all_prices_sorted = [x[0] for x in weighted_prices]
        p25 = round(quantile_linear(all_prices_sorted, 0.25), 1)
        p75 = round(quantile_linear(all_prices_sorted, 0.75), 1)

        if n >= 7:
            cut_low = max(1, int(n * 0.05))
            cut_high = max(1, int(n * 0.35))
            core = weighted_prices[cut_low: n - cut_high] or weighted_prices
        else:
            core = weighted_prices

        raw_med = float(round(self.h["weighted_median"]([(p, w) for p, w, _ in core])))
        return raw_med, n, [x[2] for x in weighted_prices], p25, p75

    def estimate(
        self,
        target: PointInTimeAdView,
        comparables: list[PointInTimeAdView],
        t0: int,
    ) -> PriceEstimateResult:
        if not target.model or not target.memory or target.model not in self.whitelist_map:
            return PriceEstimateResult(self.name, "unsupported", None, note="unrecognized_model")

        meta = self.whitelist_map[target.model]
        phone_type = meta["type"]
        valid_mems = meta["valid_memories"]
        target_mem = int(target.memory)

        raw_val, n, comp_ids, p25, p75 = self._raw_showcase_for_mem(
            target.model, phone_type, valid_mems, target_mem, comparables, t0
        )

        base_mem = 128 if 128 in valid_mems else valid_mems[0]
        note_parts: list[str] = []
        if target_mem != base_mem:
            base_val, base_n, base_ids, _, _ = self._raw_showcase_for_mem(
                target.model, phone_type, valid_mems, base_mem, comparables, t0
            )
            if base_val is not None and base_n >= 5:
                mem_steps = {64: 0, 128: 1, 256: 2, 512: 3, 1024: 4}
                step_diff = mem_steps.get(target_mem, 1) - mem_steps.get(base_mem, 1)
                correlated_val = float(round(base_val * (1.0 + 0.08 * step_diff)))
                if raw_val is None or n < 3:
                    raw_val = correlated_val
                    n = base_n
                    comp_ids = base_ids
                    note_parts.append("memory_correlated")
                elif target_mem > base_mem and raw_val < round(base_val * 1.04):
                    raw_val = correlated_val
                    note_parts.append("memory_correlated")
                elif target_mem < base_mem and raw_val > round(base_val * 0.95):
                    raw_val = correlated_val
                    note_parts.append("memory_correlated")

        if raw_val is None or n < 3:
            return PriceEstimateResult(
                self.name,
                "insufficient_data",
                None,
                sample_size=n,
                comparable_ad_ids=tuple(comp_ids),
                note="мало данных (n<3)",
            )

        full_text = f"{target.subject}\n{target.body}"
        _, color_tier = self.h["extract_color"](target.subject, target.body)
        box_state = self.h["detect_box_state"](full_text)
        # Reproduces legacy v4.0.3 behavior where unknown box (-1) was treated as has_box=True
        legacy_has_box = box_state != 0
        param_status, param_defect_note = self.h["check_ad_parameters_defects"](list(target.ad_parameters))
        if param_status != "defect":
            param_defect_note = None

        adj_price, cond_note, _ = self.h["adjust_lot_market_price"](
            raw_val,
            full_text,
            phone_type,
            target.battery_health,
            color_tier,
            legacy_has_box,
            param_defect_note,
        )
        note_parts.append(cond_note)
        status = "low_sample" if n < 8 else "ok"
        return PriceEstimateResult(
            estimator_name=self.name,
            status=status,
            point_byn=float(adj_price),
            showcase_byn=float(raw_val),
            p25_byn=p25,
            p75_byn=p75,
            sample_size=n,
            comparable_ad_ids=tuple(comp_ids),
            note="; ".join(note_parts),
        )


class StratifiedClusterMedianEstimator:
    """Verifier's clean baseline: cluster-deduplicated Minsk asking median + P25–P75 by condition bucket."""

    name = "stratified_minsk_median"

    def __init__(
        self,
        window_days: float = 7.0,
        min_sample: int = 5,
        low_sample_warn: int = 8,
    ):
        self.window_days = window_days
        self.min_sample = min_sample
        self.low_sample_warn = low_sample_warn
        self.h = load_legacy_sniper_helpers()

    def estimate(
        self,
        target: PointInTimeAdView,
        comparables: list[PointInTimeAdView],
        t0: int,
    ) -> PriceEstimateResult:
        if not target.model or not target.memory:
            return PriceEstimateResult(self.name, "unsupported", None, note="unrecognized_model")

        min_floor = self.h["get_model_sample_floor"](target.model)
        cutoff = t0 - int(self.window_days * 86400)
        target_bucket = "defective" if target.has_defects else "clean"

        # Deduplicate comparable pool to 1 ad per phone cluster (freshest observation <= t0)
        by_cluster: dict[str, PointInTimeAdView] = {}
        for comp in comparables:
            if comp.region != "Минск" or comp.status_at_t0 != "active":
                continue
            if comp.company_ad == 1:
                continue
            if comp.model != target.model or comp.memory != target.memory:
                continue
            if comp.is_assumed_mem:
                continue
            if comp.last_seen_ts_at_t0 < cutoff:
                continue
            if comp.price_byn_at_t0 < min_floor or comp.price_byn_at_t0 > 5500:
                continue
            comp_bucket = "defective" if comp.has_defects else "clean"
            if comp_bucket != target_bucket:
                continue

            prev = by_cluster.get(comp.cluster_id)
            if prev is None or comp.last_seen_ts_at_t0 > prev.last_seen_ts_at_t0:
                by_cluster[comp.cluster_id] = comp

        chosen = sorted(by_cluster.values(), key=lambda c: c.price_byn_at_t0)
        n = len(chosen)
        comp_ids = tuple(c.ad_id for c in chosen)
        freshness_hours = (
            round(statistics.median(max(0.0, (t0 - c.last_seen_ts_at_t0) / 3600.0) for c in chosen), 2)
            if chosen
            else None
        )

        if n < self.min_sample:
            return PriceEstimateResult(
                estimator_name=self.name,
                status="insufficient_data",
                point_byn=None,
                sample_size=n,
                freshness_median_hours=freshness_hours,
                comparable_ad_ids=comp_ids,
                note=f"мало данных (n={n} < {self.min_sample}, бакет={target_bucket})",
            )

        prices = [c.price_byn_at_t0 for c in chosen]
        med = round(quantile_linear(prices, 0.50), 1)
        p25 = round(quantile_linear(prices, 0.25), 1)
        p75 = round(quantile_linear(prices, 0.75), 1)
        status = "low_sample" if n < self.low_sample_warn else "ok"

        return PriceEstimateResult(
            estimator_name=self.name,
            status=status,
            point_byn=med,
            showcase_byn=med,
            p25_byn=p25,
            p75_byn=p75,
            sample_size=n,
            freshness_median_hours=freshness_hours,
            comparable_ad_ids=comp_ids,
            note=f"бакет={target_bucket}; {ASKING_RANGE_LABEL}",
        )


class AuthorModuleEstimatorAdapter:
    """Adapter for Wave 2 verification of price_estimator.py on sanitized <= t0 snapshots."""

    name = "author_v404"

    def __init__(self, module: Any):
        self.module = module

    @classmethod
    def try_load(cls, module_dir: str | None = None) -> "AuthorModuleEstimatorAdapter | None":
        if module_dir:
            p = str(Path(module_dir).resolve())
            if p not in sys.path:
                sys.path.insert(0, p)
        try:
            mod = importlib.import_module("price_estimator")
            return cls(mod)
        except ImportError:
            return None

    def estimate(
        self,
        target: PointInTimeAdView,
        comparables: list[PointInTimeAdView],
        t0: int,
    ) -> PriceEstimateResult:
        mem_conn = materialize_sanitized_sqlite(comparables, t0=t0)
        try:
            res = self._invoke_author_api(mem_conn, target, t0)
        finally:
            mem_conn.close()
        return res

    def _invoke_author_api(
        self,
        conn: sqlite3.Connection,
        target: PointInTimeAdView,
        t0: int,
    ) -> PriceEstimateResult:
        mod = self.module
        for fn_name in ("estimate_ad_price", "estimate_market_price", "estimate_price", "evaluate_lot"):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                import inspect
                sig = inspect.signature(fn)
                kwargs: dict[str, Any] = {}
                param_names = set(sig.parameters.keys())
                if "conn" in param_names:
                    kwargs["conn"] = conn
                if "model" in param_names:
                    kwargs["model"] = target.model
                if "memory" in param_names:
                    kwargs["memory"] = target.memory
                if "has_defects" in param_names:
                    kwargs["has_defects"] = target.has_defects
                if "condition_bucket" in param_names:
                    kwargs["condition_bucket"] = "defective" if target.has_defects else "clean"
                if "battery_health" in param_names:
                    kwargs["battery_health"] = target.battery_health
                if "target_ad_id" in param_names:
                    kwargs["target_ad_id"] = target.ad_id
                elif "ad_id" in param_names:
                    kwargs["ad_id"] = target.ad_id
                if "now" in param_names:
                    kwargs["now"] = t0
                elif "now_ts" in param_names:
                    kwargs["now_ts"] = t0
                elif "as_of_ts" in param_names:
                    kwargs["as_of_ts"] = t0

                raw = fn(**kwargs)
                if isinstance(raw, dict):
                    status = str(raw.get("status") or ("ok" if raw.get("median_byn") else "insufficient_data"))
                    med = raw.get("median_byn")
                    return PriceEstimateResult(
                        estimator_name=self.name,
                        status=status,
                        point_byn=float(med) if med is not None else None,
                        showcase_byn=float(med) if med is not None else None,
                        p25_byn=float(raw["p25_byn"]) if raw.get("p25_byn") is not None else None,
                        p75_byn=float(raw["p75_byn"]) if raw.get("p75_byn") is not None else None,
                        sample_size=int(raw.get("sample_size") or 0),
                        freshness_median_hours=(
                            float(raw["freshness_median_hours"])
                            if raw.get("freshness_median_hours") is not None
                            else None
                        ),
                        comparable_ad_ids=tuple(str(x) for x in (raw.get("comparable_ad_ids") or ())),
                        note=str(raw.get("note") or raw.get("label") or ASKING_RANGE_LABEL),
                    )
        raise RuntimeError("price_estimator module has no recognized estimation entrypoint")


def verify_blackbox_no_future_leakage(
    base_dataset: HistoricalDataset,
    target_ad_id: str,
    estimator_fn: Callable[[PointInTimeAdView, list[PointInTimeAdView], int], PriceEstimateResult]
    | list[Callable[[PointInTimeAdView, list[PointInTimeAdView], int], PriceEstimateResult]],
) -> bool:
    """Prove estimator(s) produce identical output when the DB is polluted with post-t0 events."""
    fns = estimator_fn if isinstance(estimator_fn, list) else [estimator_fn]
    target_rec = base_dataset.by_id[target_ad_id]
    t0 = target_rec.first_seen_ts

    clean_target, clean_comps = base_dataset.snapshot_for_target(
        target_ad_id, t0=t0, model_filter=target_rec.model
    )
    clean_results = [fn(clean_target, clean_comps, t0) for fn in fns]

    # Create a heavily polluted copy of all records + future mutations at t0 + 300..1200
    polluted_records: list[HistoricalAdRecord] = []
    for rec in base_dataset.records:
        future_price_ev = PriceEvent(ts=t0 + 600, id=9999999, price_byn=19.0, source="future_drop")
        polluted_records.append(
            HistoricalAdRecord(
                ad_id=rec.ad_id,
                subject=rec.subject,
                body=rec.body,
                region=rec.region,
                district=rec.district,
                company_ad=rec.company_ad,
                model=rec.model,
                memory=rec.memory,
                is_assumed_mem=rec.is_assumed_mem,
                battery_health=rec.battery_health,
                color=rec.color,
                has_box=rec.has_box,
                has_defects=rec.has_defects,
                initial_status=rec.initial_status,
                ban_reason=rec.ban_reason,
                first_price_byn=rec.first_price_byn,
                final_observed_price_byn=19.0,
                list_time_ts=rec.list_time_ts,
                first_seen_ts=rec.first_seen_ts,
                ad_parameters=rec.ad_parameters,
                account_parameters_json=rec.account_parameters_json,
                seller_name=rec.seller_name,
                norm_text=rec.norm_text,
                ad_link=rec.ad_link,
                price_events=(*rec.price_events, future_price_ev),
                unavailable_timestamps=(*rec.unavailable_timestamps, t0 + 900),
                activity_timestamps=tuple(sorted(set([*rec.activity_timestamps, t0 + 600, t0 + 900]))),
                revision_images=(*rec.revision_images, (t0 + 1200, ("adim1/future_leak_bridge.jpg",))),
            )
        )
    # Also inject brand-new future listings at t0 + 300 with extreme prices
    for idx in range(6):
        polluted_records.append(
            HistoricalAdRecord(
                ad_id=f"future_injected_{idx}",
                subject=f"{target_rec.model} {target_rec.memory}GB идеал",
                body="Новый будущий лот после t0",
                region="Минск",
                district="Центральный",
                company_ad=0,
                model=target_rec.model,
                memory=target_rec.memory,
                is_assumed_mem=False,
                battery_health=99,
                color="черный",
                has_box=1,
                has_defects=target_rec.has_defects,
                initial_status="active",
                ban_reason=None,
                first_price_byn=4999.0,
                final_observed_price_byn=4999.0,
                list_time_ts=t0 + 300,
                first_seen_ts=t0 + 300,
                ad_parameters=(),
                account_parameters_json='[{"p":"name","v":"FutureSeller"}]',
                seller_name="futureseller",
                norm_text="новый будущий лот после t0",
                ad_link=f"https://www.kufar.by/item/future_{idx}",
                price_events=(PriceEvent(ts=t0 + 300, id=888888 + idx, price_byn=4999.0, source="feed"),),
                unavailable_timestamps=(),
                activity_timestamps=(t0 + 300,),
                revision_images=((t0 + 300, ("adim1/future_leak_bridge.jpg",)),),
            )
        )

    polluted_ds = HistoricalDataset(polluted_records)
    # Listing texts/sellers are unchanged by construction, so the expensive pairwise text
    # features are reused; all time-dependent features (prices, availability, activity,
    # image observations, seller frequencies, injected future ads) are rebuilt from scratch.
    polluted_ds.adopt_text_index_from(base_dataset)
    pol_target, pol_comps = polluted_ds.snapshot_for_target(
        target_ad_id, t0=t0, model_filter=target_rec.model
    )
    for fn, clean_res in zip(fns, clean_results):
        pol_res = fn(pol_target, pol_comps, t0)
        if (
            clean_res.status != pol_res.status
            or clean_res.point_byn != pol_res.point_byn
            or clean_res.p25_byn != pol_res.p25_byn
            or clean_res.p75_byn != pol_res.p75_byn
            or clean_res.comparable_ad_ids != pol_res.comparable_ad_ids
        ):
            raise LeakageError(
                f"Future leakage detected on {target_ad_id}: clean={clean_res} vs polluted={pol_res}"
            )
    return True


def compute_metrics_for_predictions(
    items: list[tuple[float, PriceEstimateResult]],
) -> dict[str, Any]:
    """Compute full accuracy, overestimation, and P25–P75 calibration metrics."""
    total_lots = len(items)
    if total_lots == 0:
        return {
            "total_lots": 0,
            "scored_count": 0,
            "insufficient_data_count": 0,
            "low_sample_count": 0,
            "coverage_pct": 0.0,
            "median_abs_error_byn": None,
            "mean_abs_error_byn": None,
            "median_rel_error_pct": None,
            "median_signed_bias_byn": None,
            "median_signed_bias_pct": None,
            "overest_gt_15pct_rate": None,
            "overest_gt_80byn_rate": None,
            "overest_gt_15pct_or_80byn_rate": None,
            "p25_p75_evaluated_count": 0,
            "p25_p75_coverage_pct": None,
            "below_p25_pct": None,
            "above_p75_pct": None,
            "median_iqr_width_pct": None,
        }

    scored = [(target, res) for target, res in items if res.has_numeric_estimate and target > 0]
    insuff_cnt = sum(1 for _, res in items if res.status == "insufficient_data")
    low_sample_cnt = sum(1 for _, res in items if res.status == "low_sample")
    m = len(scored)
    coverage_pct = round((m / total_lots) * 100.0, 2)

    if m == 0:
        return {
            "total_lots": total_lots,
            "scored_count": 0,
            "insufficient_data_count": insuff_cnt,
            "low_sample_count": low_sample_cnt,
            "coverage_pct": 0.0,
            "median_abs_error_byn": None,
            "mean_abs_error_byn": None,
            "median_rel_error_pct": None,
            "median_signed_bias_byn": None,
            "median_signed_bias_pct": None,
            "overest_gt_15pct_rate": None,
            "overest_gt_80byn_rate": None,
            "overest_gt_15pct_or_80byn_rate": None,
            "p25_p75_evaluated_count": 0,
            "p25_p75_coverage_pct": None,
            "below_p25_pct": None,
            "above_p75_pct": None,
            "median_iqr_width_pct": None,
        }

    signed_byn = [float(res.point_byn) - target for target, res in scored]  # type: ignore[arg-type]
    abs_byn = [abs(e) for e in signed_byn]
    signed_pct = [(e / target) * 100.0 for e, (target, _) in zip(signed_byn, scored)]
    abs_pct = [abs(p) for p in signed_pct]

    over_15 = sum(1 for p in signed_pct if p > 15.0)
    over_80 = sum(1 for e in signed_byn if e > 80.0)
    over_either = sum(1 for e, p in zip(signed_byn, signed_pct) if p > 15.0 or e > 80.0)

    with_iqr = [
        (target, res)
        for target, res in scored
        if res.p25_byn is not None and res.p75_byn is not None and res.p75_byn >= res.p25_byn
    ]
    iqr_n = len(with_iqr)
    if iqr_n > 0:
        in_iqr = sum(1 for target, res in with_iqr if res.p25_byn <= target <= res.p75_byn)  # type: ignore[operator]
        below_p25 = sum(1 for target, res in with_iqr if target < res.p25_byn)  # type: ignore[operator]
        above_p75 = sum(1 for target, res in with_iqr if target > res.p75_byn)  # type: ignore[operator]
        iqr_widths_pct = [
            ((res.p75_byn - res.p25_byn) / res.point_byn) * 100.0  # type: ignore[operator]
            for _, res in with_iqr
            if res.point_byn and res.point_byn > 0
        ]
        iqr_cov = round((in_iqr / iqr_n) * 100.0, 2)
        below_pct = round((below_p25 / iqr_n) * 100.0, 2)
        above_pct = round((above_p75 / iqr_n) * 100.0, 2)
        med_width_pct = round(statistics.median(iqr_widths_pct), 2) if iqr_widths_pct else None
    else:
        iqr_cov = None
        below_pct = None
        above_pct = None
        med_width_pct = None

    return {
        "total_lots": total_lots,
        "scored_count": m,
        "insufficient_data_count": insuff_cnt,
        "low_sample_count": low_sample_cnt,
        "coverage_pct": coverage_pct,
        "median_abs_error_byn": round(statistics.median(abs_byn), 2),
        "mean_abs_error_byn": round(statistics.mean(abs_byn), 2),
        "median_rel_error_pct": round(statistics.median(abs_pct), 2),
        "median_signed_bias_byn": round(statistics.median(signed_byn), 2),
        "median_signed_bias_pct": round(statistics.median(signed_pct), 2),
        "overest_gt_15pct_rate": round((over_15 / m) * 100.0, 2),
        "overest_gt_80byn_rate": round((over_80 / m) * 100.0, 2),
        "overest_gt_15pct_or_80byn_rate": round((over_either / m) * 100.0, 2),
        "p25_p75_evaluated_count": iqr_n,
        "p25_p75_coverage_pct": iqr_cov,
        "below_p25_pct": below_pct,
        "above_p75_pct": above_pct,
        "median_iqr_width_pct": med_width_pct,
    }


def slice_keys_for_view(view: PointInTimeAdView) -> list[str]:
    keys = ["overall", f"condition:{view.condition_bucket}"]
    fam = model_family(view.model)
    keys.append(f"family:{fam}")
    return keys


def evaluate_contour(
    eval_rows: list[dict[str, Any]],
    target_key: str,
) -> dict[str, Any]:
    """Compute full & paired comparison tables across all mandatory condition/model slices."""
    slices_order = [
        "overall",
        "condition:clean",
        "condition:defective",
        "condition:assumed_memory",
        "family:iPhone 11",
        "family:iPhone 12",
        "family:iPhone 13",
        "family:iPhone 14",
        "family:iPhone 15",
        "family:iPhone 16",
        "family:Android / Other",
    ]

    by_slice: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in eval_rows:
        target_val = item.get(target_key)
        if target_val is None or target_val <= 0:
            continue
        for sk in slice_keys_for_view(item["view"]):
            by_slice[sk].append(item)

    full_coverage_metrics: dict[str, Any] = {}
    paired_common_metrics: dict[str, Any] = {}
    legacy_only_when_new_insuff: dict[str, Any] = {}

    for sk in slices_order:
        rows = by_slice.get(sk, [])
        leg_all = [(float(r[target_key]), r["legacy"]) for r in rows]
        new_all = [(float(r[target_key]), r["new"]) for r in rows]
        full_coverage_metrics[sk] = {
            "legacy": compute_metrics_for_predictions(leg_all),
            "new": compute_metrics_for_predictions(new_all),
        }

        common = [
            r for r in rows
            if r["legacy"].has_numeric_estimate and r["new"].has_numeric_estimate
        ]
        paired_common_metrics[sk] = {
            "paired_count": len(common),
            "legacy": compute_metrics_for_predictions([(float(r[target_key]), r["legacy"]) for r in common]),
            "new": compute_metrics_for_predictions([(float(r[target_key]), r["new"]) for r in common]),
        }

        leg_only = [
            r for r in rows
            if r["legacy"].has_numeric_estimate and r["new"].status == "insufficient_data"
        ]
        legacy_only_when_new_insuff[sk] = {
            "count": len(leg_only),
            "legacy_on_low_data_groups": compute_metrics_for_predictions(
                [(float(r[target_key]), r["legacy"]) for r in leg_only]
            ),
        }

    return {
        "evaluated_lots_count": len(by_slice.get("overall", [])),
        "full_set_with_coverage": full_coverage_metrics,
        "paired_common_subset": paired_common_metrics,
        "legacy_where_new_insufficient_data": legacy_only_when_new_insuff,
    }


def run_backtest(
    db_path: str | os.PathLike[str],
    split_ts: int | None = None,
    split_quantile: float = 0.75,
    new_estimator_mode: str = "auto",
    module_dir: str | None = None,
    strict_same_seller_name: bool = False,
    blackbox_leakage_sample: int = 8,
) -> dict[str, Any]:
    """Execute full leakage-free temporal & phone-cluster backtest on a read-only SQLite DB."""
    started = time.perf_counter()
    dataset = HistoricalDataset.from_sqlite(db_path, region_filter="Минск")
    effective_split_ts = int(split_ts if split_ts is not None else dataset.choose_split_timestamp(split_quantile))
    split_info = dataset.build_temporal_cluster_split(
        effective_split_ts,
        strict_same_seller_name=strict_same_seller_name,
    )

    legacy_est = LegacyV403Estimator()
    author_adapter = (
        AuthorModuleEstimatorAdapter.try_load(module_dir=module_dir)
        if new_estimator_mode in ("auto", "author")
        else None
    )
    if new_estimator_mode == "author" and author_adapter is None:
        raise RuntimeError("Requested --new-estimator=author, but price_estimator.py was not found")

    new_est = author_adapter if author_adapter is not None else StratifiedClusterMedianEstimator()

    eval_records: list[HistoricalAdRecord] = split_info["eval_records"]
    ref_clusters: set[str] = split_info["reference_clusters"]
    eval_clusters: set[str] = split_info["eval_clusters"]

    # Self-audit 1: zero overlap between reference phone clusters and eval phone clusters
    cluster_intersection = ref_clusters & eval_clusters
    if cluster_intersection:
        raise LeakageError(f"Cluster split violated: {len(cluster_intersection)} clusters in both ref and eval")

    eval_rows: list[dict[str, Any]] = []
    temporal_violations = 0
    self_or_cluster_in_comparables = 0

    for rec in eval_records:
        t0 = rec.first_seen_ts
        if t0 <= effective_split_ts:
            temporal_violations += 1
            raise LeakageError(f"Eval record {rec.ad_id} has first_seen_ts={t0} <= split_ts={effective_split_ts}")

        target_view, comps = dataset.snapshot_for_target(
            rec.ad_id,
            t0=t0,
            strict_same_seller_name=strict_same_seller_name,
            model_filter=rec.model if author_adapter is None else None,
        )
        comp_cluster_map = {c.ad_id: c.cluster_id for c in comps}
        if any(c.first_seen_ts > t0 or c.last_seen_ts_at_t0 > t0 for c in comps):
            temporal_violations += 1
            raise LeakageError(f"Post-t0 comparable detected for {rec.ad_id}")

        leg_res = legacy_est.estimate(target_view, comps, t0)
        new_res = new_est.estimate(target_view, comps, t0)

        for res in (leg_res, new_res):
            for cid_ad in res.comparable_ad_ids:
                if cid_ad == rec.ad_id or comp_cluster_map.get(cid_ad) == target_view.cluster_id:
                    self_or_cluster_in_comparables += 1
                    raise LeakageError(f"Target/cluster leakage in comparable_ad_ids for {rec.ad_id}")

        reduced_asking: float | None = None
        if rec.first_price_byn - rec.final_observed_price_byn >= 5.0 and rec.final_observed_price_byn > 0:
            reduced_asking = rec.final_observed_price_byn

        eval_rows.append(
            {
                "ad_id": rec.ad_id,
                "t0": t0,
                "view": target_view,
                "asking_at_t0": target_view.price_byn_at_t0,
                "last_reduced_asking": reduced_asking,
                "confirmed_sale_price": rec.confirmed_sale_price_byn,
                "legacy": leg_res,
                "new": new_res,
            }
        )

    # Black-box mutation check on a sample of evaluated lots
    probed_ids = [r["ad_id"] for r in eval_rows[: max(0, blackbox_leakage_sample)]]
    for pid in probed_ids:
        verify_blackbox_no_future_leakage(dataset, pid, [legacy_est.estimate, new_est.estimate])

    confirmed_rows = [r for r in eval_rows if r["confirmed_sale_price"] is not None]
    total_confirmed_in_db = sum(1 for r in dataset.records if r.confirmed_sale_price_byn is not None)

    contour_a1 = evaluate_contour(eval_rows, target_key="asking_at_t0")
    contour_a2 = evaluate_contour(eval_rows, target_key="last_reduced_asking")

    # Gate checks (pre-registered in docs/EVALUATION_CRITERIA_AND_BACKTEST.md)
    paired_def = contour_a1["paired_common_subset"]["condition:defective"]
    paired_clean = contour_a1["paired_common_subset"]["condition:clean"]

    leakage_audit = {
        "passed": temporal_violations == 0 and self_or_cluster_in_comparables == 0 and len(cluster_intersection) == 0,
        "temporal_violations": temporal_violations,
        "cross_split_cluster_overlap": len(cluster_intersection),
        "comparable_pool_self_or_cluster_leaks": self_or_cluster_in_comparables,
        "blackbox_future_mutation_probes": len(probed_ids),
        "purged_cross_split_relists_count": len(split_info["leaked_relists_removed"]),
        "purged_intra_eval_duplicates_count": len(split_info["intra_eval_duplicates_removed"]),
    }

    gates = evaluate_gate_criteria(leakage_audit, paired_clean, paired_def, contour_a1)

    elapsed = round(time.perf_counter() - started, 3)
    return {
        "schema_version": "v4.0.4-eval-1",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": elapsed,
        "source_db": os.path.basename(str(db_path)),
        "estimators": {
            "legacy": legacy_est.name,
            "new": new_est.name,
        },
        "honesty_statement": {
            "confirmed_sales_in_entire_db": total_confirmed_in_db,
            "asking_vs_sale_warning": (
                "Все метрики контуров A1 и A2 рассчитаны по наблюдаемым ценам объявлений (asking prices). "
                "Сниженная цена продавца в A2 и исчезновение объявления (404) НЕ являются подтверждённой ценой сделки."
            ),
            "range_definition": ASKING_RANGE_LABEL,
        },
        "split_summary": {
            "split_ts": effective_split_ts,
            "split_utc": datetime.fromtimestamp(effective_split_ts, timezone.utc).isoformat(),
            "total_minsk_records": len(dataset.records),
            "reference_records_le_split": len(split_info["reference_records"]),
            "raw_post_split_records": split_info["raw_eval_count"],
            "purged_cross_split_relists": len(split_info["leaked_relists_removed"]),
            "purged_intra_eval_duplicates": len(split_info["intra_eval_duplicates_removed"]),
            "final_independent_eval_lots": len(eval_rows),
        },
        "leakage_audit": leakage_audit,
        "contour_a1_asking_at_t0": {
            "target_description": "Наблюдаемая цена объявления Минска в момент его первого появления t0 (asking price at t0)",
            **contour_a1,
        },
        "contour_a2_last_reduced_asking": {
            "target_description": (
                "Последняя наблюдавшаяся сниженная цена продавца (снижение >= 5 BYN от старта); "
                "верхняя граница готовности уступить на витрине, НЕ цена реальной сделки"
            ),
            **contour_a2,
        },
        "contour_b_confirmed_sales": {
            "status": "ready" if confirmed_rows else "no_confirmed_sales",
            "confirmed_sales_in_eval": len(confirmed_rows),
            "confirmed_sales_in_entire_db": total_confirmed_in_db,
            "metrics": evaluate_contour(confirmed_rows, target_key="confirmed_sale_price") if confirmed_rows else None,
            "note": (
                "Подтверждённых сделок в БД пока 0. Для накопления используйте prediction_log и 14-дневный регламент 20/10/3."
                if not confirmed_rows
                else "Метрики по подтверждённым сделкам."
            ),
        },
        "gate_criteria": gates,
    }


def evaluate_gate_criteria(
    leakage_audit: dict[str, Any],
    paired_clean: dict[str, Any],
    paired_def: dict[str, Any],
    contour_a1: dict[str, Any],
) -> dict[str, Any]:
    leg_def = paired_def["legacy"]
    new_def = paired_def["new"]
    leg_clean = paired_clean["legacy"]
    new_clean = paired_clean["new"]
    full_clean_new = contour_a1["full_set_with_coverage"]["condition:clean"]["new"]

    def_improved = False
    if leg_def["scored_count"] > 0 and new_def["scored_count"] > 0:
        def_improved = (
            new_def["overest_gt_15pct_rate"] <= leg_def["overest_gt_15pct_rate"]
            and new_def["overest_gt_80byn_rate"] <= leg_def["overest_gt_80byn_rate"]
        )

    clean_non_inferior = False
    if leg_clean["scored_count"] > 0 and new_clean["scored_count"] > 0:
        clean_non_inferior = (
            new_clean["median_rel_error_pct"] <= leg_clean["median_rel_error_pct"] + 1.0
        )

    iqr_cov = full_clean_new.get("p25_p75_coverage_pct")
    iqr_calibrated = iqr_cov is not None and 35.0 <= iqr_cov <= 65.0

    checks = {
        "zero_leakage": bool(leakage_audit["passed"]),
        "defective_overestimation_reduced": def_improved,
        "clean_accuracy_non_inferior": clean_non_inferior,
        "clean_p25_p75_interval_calibrated": iqr_calibrated,
    }
    return {
        "all_passed": all(checks.values()),
        "checks": checks,
    }


def format_backtest_markdown(report: dict[str, Any]) -> str:
    sp = report["split_summary"]
    lk = report["leakage_audit"]
    a1_paired = report["contour_a1_asking_at_t0"]["paired_common_subset"]
    a1_full = report["contour_a1_asking_at_t0"]["full_set_with_coverage"]
    a2_paired = report["contour_a2_last_reduced_asking"]["paired_common_subset"]

    lines = [
        f"# Независимый отчёт ретроспективной проверки (`{report['estimators']['legacy']}` vs `{report['estimators']['new']}`)",
        "",
        f"- Время расчёта (UTC): `{report['generated_utc']}` (`{report['elapsed_seconds']}s`)",
        f"- Отсечка времени `T_split`: `{sp['split_ts']}` (`{sp['split_utc']}`)",
        f"- Опорный период (`<= T_split`): `{sp['reference_records_le_split']}` объявлений Минска",
        f"- Отсеяно перевыставлений из опорного периода (Cluster Purge): `{sp['purged_cross_split_relists']}`",
        f"- Отсеяно внутрипериодных дублей в `Eval`: `{sp['purged_intra_eval_duplicates']}`",
        f"- Независимых проверочных лотов `Eval` (`> T_split`): **`{sp['final_independent_eval_lots']}`**",
        f"- Проверка отсутствия утечек (`Leakage Audit`): **{'PASS' if lk['passed'] else 'FAIL'}** "
        f"(временных нарушений: `{lk['temporal_violations']}`, пересечений кластеров: `{lk['cross_split_cluster_overlap']}`, "
        f"black-box проб мутации будущего: `{lk['blackbox_future_mutation_probes']}`)",
        f"- Подтверждённых сделок в БД: **`{report['honesty_statement']['confirmed_sales_in_entire_db']}`** "
        f"*(контуры A1/A2 оценивают цены объявлений, не цены сделок)*",
        "",
        "## Контур A1. Свежие отложенные объявления Минска на момент `t0` (парное сравнение на одинаковых лотах)",
        "",
        "| Срез | Общих лотов | Покрытие старая / новая | MedAE BYN (стар. -> нов.) | MedAPE % (стар. -> нов.) | Завышение >15% (стар. -> нов.) | Завышение >80 BYN (стар. -> нов.) | Покрытие P25–P75 (нов.) |",
        "|---|---:|---|---:|---:|---:|---:|---:|",
    ]

    for sk, label in (
        ("overall", "Все лоты (`overall`)"),
        ("condition:clean", "Без заявл. дефектов (`clean`)"),
        ("condition:defective", "С дефектами/АКБ<80% (`defective`)"),
        ("condition:assumed_memory", "Додуманная память (`assumed_mem`)"),
        ("family:iPhone 11", "iPhone 11 серия"),
        ("family:iPhone 12", "iPhone 12 серия"),
        ("family:iPhone 13", "iPhone 13 серия"),
        ("family:iPhone 14", "iPhone 14 серия"),
        ("family:iPhone 15", "iPhone 15 серия"),
        ("family:iPhone 16", "iPhone 16 серия"),
        ("family:Android / Other", "Android / прочие"),
    ):
        p = a1_paired[sk]
        f = a1_full[sk]
        leg = p["legacy"]
        new = p["new"]
        cov_str = f"{f['legacy']['coverage_pct']}% / {f['new']['coverage_pct']}%"
        if p["paired_count"] == 0:
            lines.append(f"| {label} | 0 | {cov_str} | — | — | — | — | — |")
            continue
        lines.append(
            f"| {label} | {p['paired_count']} | {cov_str} | "
            f"{leg['median_abs_error_byn']} -> **{new['median_abs_error_byn']}** | "
            f"{leg['median_rel_error_pct']}% -> **{new['median_rel_error_pct']}%** | "
            f"{leg['overest_gt_15pct_rate']}% -> **{new['overest_gt_15pct_rate']}%** | "
            f"{leg['overest_gt_80byn_rate']}% -> **{new['overest_gt_80byn_rate']}%** | "
            f"{new['p25_p75_coverage_pct']}% |"
        )

    a2_ov = a2_paired["overall"]
    a2_def = a2_paired["condition:defective"]
    lines.extend(
        [
            "",
            "## Контур A2. Подвыборка лотов с последующим снижением цены продавцом (`>= 5 BYN`, НЕ цена сделки)",
            "",
            f"- Всего отложенных лотов со снижением цены: `{report['contour_a2_last_reduced_asking']['evaluated_lots_count']}` "
            f"(парно оценено: `{a2_ov['paired_count']}`).",
        ]
    )
    if a2_ov["paired_count"] > 0:
        lines.append(
            f"- `overall`: MedAPE `{a2_ov['legacy']['median_rel_error_pct']}%` -> **`{a2_ov['new']['median_rel_error_pct']}%`**, "
            f"сильные завышения `>15%`: `{a2_ov['legacy']['overest_gt_15pct_rate']}%` -> **`{a2_ov['new']['overest_gt_15pct_rate']}%`**, "
            f"`>80 BYN`: `{a2_ov['legacy']['overest_gt_80byn_rate']}%` -> **`{a2_ov['new']['overest_gt_80byn_rate']}%`**."
        )
    if a2_def["paired_count"] > 0:
        lines.append(
            f"- `defective` со снижением (`n={a2_def['paired_count']}`): завышения `>15%`: "
            f"`{a2_def['legacy']['overest_gt_15pct_rate']}%` -> **`{a2_def['new']['overest_gt_15pct_rate']}%`**, "
            f"`>80 BYN`: `{a2_def['legacy']['overest_gt_80byn_rate']}%` -> **`{a2_def['new']['overest_gt_80byn_rate']}%`**."
        )

    lines.extend(
        [
            "",
            "## Проверка пороговых критериев (`Gate Criteria`)",
            "",
            f"- Общий статус: **{'PASS' if report['gate_criteria']['all_passed'] else 'CHECK REQUIRED'}**",
        ]
    )
    for k, val in report["gate_criteria"]["checks"].items():
        lines.append(f"  - `{k}`: `{'PASS' if val else 'FAIL'}`")
    return "\n".join(lines) + "\n"


# ================= ЖУРНАЛ ПРОГНОЗОВ ДО ИСХОДА И ВОРОНКИ 20 / 10 / 3 =================

JOURNAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS prediction_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    predicted_ts INTEGER NOT NULL,
    algo_version TEXT NOT NULL,
    ad_id TEXT NOT NULL,
    ad_link TEXT,
    asking_price_byn REAL NOT NULL,
    model TEXT,
    memory INTEGER,
    is_assumed_mem INTEGER,
    condition_grade TEXT,
    has_defects INTEGER,
    battery_health INTEGER,
    has_box INTEGER,
    defect_tags_json TEXT DEFAULT '[]',
    legacy_showcase_byn REAL,
    legacy_adjusted_byn REAL,
    legacy_sample_size INTEGER,
    new_status TEXT,
    new_median_byn REAL,
    new_p25_byn REAL,
    new_p75_byn REAL,
    new_sample_size INTEGER,
    freshness_median_hours REAL,
    comparable_ids_json TEXT DEFAULT '[]',
    ml_experimental_byn REAL,
    confirmed_sale_price_byn REAL,
    confirmed_sale_ts INTEGER,
    confirmed_sale_note TEXT,
    UNIQUE(ad_id, algo_version, asking_price_byn)
);

CREATE TABLE IF NOT EXISTS inspection_20_10_3 (
    ad_id TEXT PRIMARY KEY,
    prediction_log_id INTEGER,
    stage TEXT NOT NULL DEFAULT 'selected',
    contact_ts INTEGER,
    seller_reply_status TEXT,
    chat_disclosed_defects TEXT,
    chat_floor_price_byn REAL,
    inspected_ts INTEGER,
    actual_battery_health INTEGER,
    undisclosed_defects_json TEXT DEFAULT '[]',
    physical_condition_verdict TEXT,
    in_person_floor_price_byn REAL,
    decision TEXT,
    buy_price_byn REAL,
    repair_and_logistics_byn REAL DEFAULT 0,
    updated_ts INTEGER NOT NULL,
    FOREIGN KEY(prediction_log_id) REFERENCES prediction_log(id)
);

CREATE INDEX IF NOT EXISTS idx_pred_log_ad ON prediction_log(ad_id, predicted_ts);
CREATE INDEX IF NOT EXISTS idx_pred_log_confirmed ON prediction_log(confirmed_sale_price_byn);
"""


def init_journal_db(journal_db_path: str | os.PathLike[str]) -> Path:
    path = Path(journal_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20)
    try:
        conn.executescript(JOURNAL_SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
    return path


def freeze_candidates_to_journal(
    source_db_path: str | os.PathLike[str],
    journal_db_path: str | os.PathLike[str],
    algo_version: str = "v4.0.4-verifier-shadow",
    limit: int = 25,
) -> dict[str, Any]:
    """Read fresh active Minsk candidates from read-only source DB and freeze predictions before outcome."""
    init_journal_db(journal_db_path)
    dataset = HistoricalDataset.from_sqlite(source_db_path, region_filter="Минск")
    now_obs = max((r.first_seen_ts for r in dataset.records), default=int(time.time()))

    legacy_est = LegacyV403Estimator()
    author_adapter = AuthorModuleEstimatorAdapter.try_load()
    new_est = author_adapter if author_adapter is not None else StratifiedClusterMedianEstimator()
    get_floor = load_legacy_sniper_helpers()["get_model_sample_floor"]

    # Choose newest active recognized candidates in Minsk without modifying source DB
    candidates = [
        r for r in sorted(dataset.records, key=lambda x: (x.first_seen_ts, x.ad_id), reverse=True)
        if r.model is not None
        and r.memory is not None
        and r.initial_status == "active"
        and r.is_active_at(now_obs)
        and (r.price_at(now_obs) or 0) >= get_floor(r.model)
    ][: max(1, limit)]

    inserted = 0
    skipped = 0
    jconn = sqlite3.connect(journal_db_path, timeout=20)
    try:
        for rec in candidates:
            target_view, comps = dataset.snapshot_for_target(rec.ad_id, t0=now_obs)
            leg_res = legacy_est.estimate(target_view, comps, now_obs)
            new_res = new_est.estimate(target_view, comps, now_obs)

            cond_grade = (
                "defective"
                if target_view.has_defects
                else ("used_stated_ok" if target_view.battery_health and target_view.battery_health >= 80 else "condition_unverified")
            )
            cur = jconn.execute(
                """
                INSERT OR IGNORE INTO prediction_log (
                    predicted_ts, algo_version, ad_id, ad_link, asking_price_byn,
                    model, memory, is_assumed_mem, condition_grade, has_defects,
                    battery_health, has_box, defect_tags_json,
                    legacy_showcase_byn, legacy_adjusted_byn, legacy_sample_size,
                    new_status, new_median_byn, new_p25_byn, new_p75_byn,
                    new_sample_size, freshness_median_hours, comparable_ids_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    int(time.time()),
                    algo_version,
                    rec.ad_id,
                    rec.ad_link,
                    target_view.price_byn_at_t0,
                    target_view.model,
                    target_view.memory,
                    1 if target_view.is_assumed_mem else 0,
                    cond_grade,
                    1 if target_view.has_defects else 0,
                    target_view.battery_health,
                    target_view.has_box,
                    "[]",
                    leg_res.showcase_byn,
                    leg_res.point_byn,
                    leg_res.sample_size,
                    new_res.status,
                    new_res.point_byn,
                    new_res.p25_byn,
                    new_res.p75_byn,
                    new_res.sample_size,
                    new_res.freshness_median_hours,
                    json.dumps(list(new_res.comparable_ad_ids), ensure_ascii=False),
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1
        jconn.commit()
    finally:
        jconn.close()

    return {
        "candidates_scanned": len(candidates),
        "frozen_inserted": inserted,
        "already_frozen_skipped": skipped,
        "algo_version": algo_version,
        "range_label": ASKING_RANGE_LABEL,
    }


def record_inspection_entry(
    journal_db_path: str | os.PathLike[str],
    ad_id: str,
    stage: str,
    seller_reply_status: str | None = None,
    chat_disclosed_defects: str | None = None,
    chat_floor_price_byn: float | None = None,
    actual_battery_health: int | None = None,
    undisclosed_defects: list[str] | None = None,
    physical_condition_verdict: str | None = None,
    in_person_floor_price_byn: float | None = None,
    decision: str | None = None,
) -> dict[str, Any]:
    valid_stages = ("selected", "chat_checked", "inspected", "completed_deal")
    if stage not in valid_stages:
        raise ValueError(f"Invalid stage '{stage}', expected one of {valid_stages}")

    init_journal_db(journal_db_path)
    now_ts = int(time.time())
    conn = sqlite3.connect(journal_db_path, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        pred_row = conn.execute(
            "SELECT id, predicted_ts FROM prediction_log WHERE ad_id=? ORDER BY id DESC LIMIT 1",
            (str(ad_id),),
        ).fetchone()
        if pred_row is None:
            raise ValueError(
                f"Cannot record inspection for ad_id={ad_id}: no frozen prediction exists in prediction_log! "
                "Freeze the prediction BEFORE recording dialogue/inspection outcomes."
            )
        conn.execute(
            """
            INSERT INTO inspection_20_10_3 (
                ad_id, prediction_log_id, stage, contact_ts, seller_reply_status,
                chat_disclosed_defects, chat_floor_price_byn, inspected_ts,
                actual_battery_health, undisclosed_defects_json, physical_condition_verdict,
                in_person_floor_price_byn, decision, updated_ts
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ad_id) DO UPDATE SET
                stage = excluded.stage,
                contact_ts = COALESCE(inspection_20_10_3.contact_ts, excluded.contact_ts),
                seller_reply_status = COALESCE(excluded.seller_reply_status, inspection_20_10_3.seller_reply_status),
                chat_disclosed_defects = COALESCE(excluded.chat_disclosed_defects, inspection_20_10_3.chat_disclosed_defects),
                chat_floor_price_byn = COALESCE(excluded.chat_floor_price_byn, inspection_20_10_3.chat_floor_price_byn),
                inspected_ts = COALESCE(excluded.inspected_ts, inspection_20_10_3.inspected_ts),
                actual_battery_health = COALESCE(excluded.actual_battery_health, inspection_20_10_3.actual_battery_health),
                undisclosed_defects_json = CASE
                    WHEN excluded.undisclosed_defects_json != '[]' THEN excluded.undisclosed_defects_json
                    ELSE inspection_20_10_3.undisclosed_defects_json END,
                physical_condition_verdict = COALESCE(excluded.physical_condition_verdict, inspection_20_10_3.physical_condition_verdict),
                in_person_floor_price_byn = COALESCE(excluded.in_person_floor_price_byn, inspection_20_10_3.in_person_floor_price_byn),
                decision = COALESCE(excluded.decision, inspection_20_10_3.decision),
                updated_ts = excluded.updated_ts
            """,
            (
                str(ad_id),
                int(pred_row["id"]),
                stage,
                now_ts if stage in ("chat_checked", "inspected", "completed_deal") else None,
                seller_reply_status,
                chat_disclosed_defects,
                chat_floor_price_byn,
                now_ts if stage in ("inspected", "completed_deal") else None,
                actual_battery_health,
                json.dumps(undisclosed_defects or [], ensure_ascii=False),
                physical_condition_verdict,
                in_person_floor_price_byn,
                decision,
                now_ts,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ad_id": str(ad_id), "stage": stage, "prediction_log_id": int(pred_row["id"])}


def record_confirmed_sale(
    journal_db_path: str | os.PathLike[str],
    ad_id: str,
    confirmed_sale_price_byn: float,
    note: str,
    confirmed_sale_ts: int | None = None,
    buy_price_byn: float | None = None,
    expenses_byn: float = 0.0,
) -> dict[str, Any]:
    """Record a verified transaction price on an existing frozen prediction (never from 404!)."""
    if confirmed_sale_price_byn <= 0:
        raise ValueError("confirmed_sale_price_byn must be positive")
    note_clean = (note or "").strip()
    if not note_clean or any(bad in note_clean.lower() for bad in ("404", "http_404", "исчез", "удалил без")):
        raise ValueError(
            "Disappearance / HTTP 404 is NOT a confirmed transaction. Provide real transaction confirmation in --note."
        )

    init_journal_db(journal_db_path)
    sale_ts = int(confirmed_sale_ts or time.time())
    conn = sqlite3.connect(journal_db_path, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        pred_row = conn.execute(
            "SELECT id, predicted_ts FROM prediction_log WHERE ad_id=? ORDER BY id DESC LIMIT 1",
            (str(ad_id),),
        ).fetchone()
        if pred_row is None:
            raise ValueError(
                f"No frozen prediction found for ad_id={ad_id}. Predictions must be logged BEFORE sale outcome."
            )
        if sale_ts < int(pred_row["predicted_ts"]):
            raise LeakageError(
                f"confirmed_sale_ts ({sale_ts}) cannot precede predicted_ts ({pred_row['predicted_ts']})"
            )

        # Update ONLY outcome columns; frozen prediction columns are never modified
        conn.execute(
            """
            UPDATE prediction_log
            SET confirmed_sale_price_byn = ?, confirmed_sale_ts = ?, confirmed_sale_note = ?
            WHERE id = ?
            """,
            (float(confirmed_sale_price_byn), sale_ts, note_clean, int(pred_row["id"])),
        )
        conn.execute(
            """
            INSERT INTO inspection_20_10_3 (
                ad_id, prediction_log_id, stage, buy_price_byn, repair_and_logistics_byn, decision, updated_ts
            ) VALUES (?, ?, 'completed_deal', ?, ?, 'bought', ?)
            ON CONFLICT(ad_id) DO UPDATE SET
                stage = 'completed_deal',
                buy_price_byn = COALESCE(excluded.buy_price_byn, inspection_20_10_3.buy_price_byn),
                repair_and_logistics_byn = excluded.repair_and_logistics_byn,
                decision = COALESCE(inspection_20_10_3.decision, 'bought'),
                updated_ts = excluded.updated_ts
            """,
            (str(ad_id), int(pred_row["id"]), buy_price_byn, float(expenses_byn or 0.0), sale_ts),
        )
        conn.commit()
    finally:
        conn.close()

    net_profit = (
        round(confirmed_sale_price_byn - buy_price_byn - expenses_byn, 2)
        if buy_price_byn is not None
        else None
    )
    return {
        "ad_id": str(ad_id),
        "prediction_log_id": int(pred_row["id"]),
        "confirmed_sale_price_byn": float(confirmed_sale_price_byn),
        "confirmed_sale_ts": sale_ts,
        "net_profit_byn": net_profit,
    }


def generate_journal_report(journal_db_path: str | os.PathLike[str]) -> dict[str, Any]:
    init_journal_db(journal_db_path)
    conn = sqlite3.connect(journal_db_path, timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        total_frozen = conn.execute("SELECT COUNT(*) FROM prediction_log").fetchone()[0]
        stages = dict(conn.execute("SELECT stage, COUNT(*) FROM inspection_20_10_3 GROUP BY stage").fetchall())
        chat_cnt = sum(
            stages.get(s, 0) for s in ("chat_checked", "inspected", "completed_deal")
        )
        inspected_cnt = sum(stages.get(s, 0) for s in ("inspected", "completed_deal"))
        deals_cnt = conn.execute(
            "SELECT COUNT(*) FROM prediction_log WHERE confirmed_sale_price_byn IS NOT NULL"
        ).fetchone()[0]

        hidden_defect_cnt = conn.execute(
            "SELECT COUNT(*) FROM inspection_20_10_3 WHERE physical_condition_verdict = 'major_hidden_defect'"
        ).fetchone()[0]

        confirmed_rows = conn.execute(
            """
            SELECT p.*, i.buy_price_byn, i.repair_and_logistics_byn, i.in_person_floor_price_byn
            FROM prediction_log p
            LEFT JOIN inspection_20_10_3 i ON i.prediction_log_id = p.id
            WHERE p.confirmed_sale_price_byn IS NOT NULL
            """
        ).fetchall()

        leg_pairs: list[tuple[float, PriceEstimateResult]] = []
        new_pairs: list[tuple[float, PriceEstimateResult]] = []
        net_profits: list[float] = []
        for r in confirmed_rows:
            sale_p = float(r["confirmed_sale_price_byn"])
            leg_val = r["legacy_adjusted_byn"]
            new_val = r["new_median_byn"]
            leg_pairs.append(
                (
                    sale_p,
                    PriceEstimateResult(
                        "legacy_v403",
                        "ok" if leg_val is not None else "insufficient_data",
                        float(leg_val) if leg_val is not None else None,
                        sample_size=int(r["legacy_sample_size"] or 0),
                    ),
                )
            )
            new_pairs.append(
                (
                    sale_p,
                    PriceEstimateResult(
                        "new_v404",
                        str(r["new_status"] or ("ok" if new_val is not None else "insufficient_data")),
                        float(new_val) if new_val is not None else None,
                        p25_byn=float(r["new_p25_byn"]) if r["new_p25_byn"] is not None else None,
                        p75_byn=float(r["new_p75_byn"]) if r["new_p75_byn"] is not None else None,
                        sample_size=int(r["new_sample_size"] or 0),
                    ),
                )
            )
            if r["buy_price_byn"] is not None:
                net_profits.append(
                    sale_p - float(r["buy_price_byn"]) - float(r["repair_and_logistics_byn"] or 0.0)
                )
    finally:
        conn.close()

    return {
        "total_frozen_predictions": total_frozen,
        "funnel_20_10_3": {
            "target": {"dialogues": 20, "inspections": 10, "confirmed_outcomes": 3},
            "actual": {
                "dialogues_at_least": chat_cnt,
                "inspections_at_least": inspected_cnt,
                "confirmed_sales": deals_cnt,
            },
            "quota_met": chat_cnt >= 20 and inspected_cnt >= 10 and deals_cnt >= 3,
            "major_hidden_defects_on_inspection": hidden_defect_cnt,
        },
        "confirmed_sales_accuracy": {
            "count": deals_cnt,
            "legacy_vs_confirmed_sale": compute_metrics_for_predictions(leg_pairs),
            "new_vs_confirmed_sale": compute_metrics_for_predictions(new_pairs),
            "median_realized_net_profit_byn": round(statistics.median(net_profits), 2) if net_profits else None,
        },
        "range_note": ASKING_RANGE_LABEL,
    }


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Независимая проверка ценовой оценки и журнал 14-дневного теста 20/10/3 (v4.0.4)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    bt = sub.add_parser("backtest", help="Прогнать ретроспективный тест без утечки будущего и кластеров")
    bt.add_argument("--db", required=True, help="Путь к read-only SQLite базе")
    bt.add_argument("--split-ts", type=int, help="Явный Unix timestamp отсечки T_split")
    bt.add_argument("--split-quantile", type=float, default=0.75, help="Квантиль времени для T_split (по умолч. 0.75)")
    bt.add_argument("--new-estimator", choices=("auto", "author", "reference"), default="auto")
    bt.add_argument("--module-dir", help="Путь к каталогу с price_estimator.py (для проверки ветки автора)")
    bt.add_argument("--strict-seller-name", action="store_true", help="Склеивать любые тёзки в (model, memory)")
    bt.add_argument("--out", help="Сохранить полный JSON-отчёт по указанному пути")
    bt.add_argument("--md-out", help="Сохранить Markdown-сводку по указанному пути")

    ij = sub.add_parser("init-journal", help="Создать локальную БД журнала prediction_log + 20/10/3")
    ij.add_argument("--journal-db", required=True)

    fc = sub.add_parser("freeze-candidates", help="Заморозить прогнозы по свежим лотам из read-only копии БД")
    fc.add_argument("--source-db", required=True)
    fc.add_argument("--journal-db", required=True)
    fc.add_argument("--algo-version", default="v4.0.4-verifier-shadow")
    fc.add_argument("--limit", type=int, default=25)

    ri = sub.add_parser("record-inspection", help="Записать итог переписки / очного осмотра (воронка 20/10)")
    ri.add_argument("--journal-db", required=True)
    ri.add_argument("--ad-id", required=True)
    ri.add_argument("--stage", choices=("selected", "chat_checked", "inspected", "completed_deal"), required=True)
    ri.add_argument("--reply-status")
    ri.add_argument("--chat-defects")
    ri.add_argument("--chat-floor", type=float)
    ri.add_argument("--actual-battery", type=int)
    ri.add_argument("--undisclosed", default="")
    ri.add_argument("--verdict", choices=("matches_ad", "minor_mismatch", "major_hidden_defect"))
    ri.add_argument("--in-person-floor", type=float)
    ri.add_argument("--decision", choices=("bought", "passed_overpriced", "passed_hidden_defect", "seller_backed_out"))

    rs = sub.add_parser("record-sale", help="Записать подтверждённую цену реальной сделки (этап 3)")
    rs.add_argument("--journal-db", required=True)
    rs.add_argument("--ad-id", required=True)
    rs.add_argument("--confirmed-price", type=float, required=True)
    rs.add_argument("--buy-price", type=float)
    rs.add_argument("--expenses", type=float, default=0.0)
    rs.add_argument("--sale-ts", type=int)
    rs.add_argument("--note", required=True)

    jr = sub.add_parser("journal-report", help="Сводка прогресса 20/10/3 и сверка замороженных прогнозов с исходами")
    jr.add_argument("--journal-db", required=True)
    jr.add_argument("--out")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)

    if args.command == "backtest":
        report = run_backtest(
            db_path=args.db,
            split_ts=args.split_ts,
            split_quantile=args.split_quantile,
            new_estimator_mode=args.new_estimator,
            module_dir=args.module_dir,
            strict_same_seller_name=args.strict_seller_name,
        )
        json_text = json.dumps(report, ensure_ascii=False, indent=2)
        md_text = format_backtest_markdown(report)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(json_text, encoding="utf-8")
        if args.md_out:
            Path(args.md_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.md_out).write_text(md_text, encoding="utf-8")
        print(md_text)
        return 0

    if args.command == "init-journal":
        path = init_journal_db(args.journal_db)
        print(json.dumps({"ok": True, "journal_db": str(path)}, ensure_ascii=False))
        return 0

    if args.command == "freeze-candidates":
        res = freeze_candidates_to_journal(
            source_db_path=args.source_db,
            journal_db_path=args.journal_db,
            algo_version=args.algo_version,
            limit=args.limit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "record-inspection":
        undisclosed_list = [x.strip() for x in args.undisclosed.split(",") if x.strip()] if args.undisclosed else []
        res = record_inspection_entry(
            journal_db_path=args.journal_db,
            ad_id=args.ad_id,
            stage=args.stage,
            seller_reply_status=args.reply_status,
            chat_disclosed_defects=args.chat_defects,
            chat_floor_price_byn=args.chat_floor,
            actual_battery_health=args.actual_battery,
            undisclosed_defects=undisclosed_list,
            physical_condition_verdict=args.verdict,
            in_person_floor_price_byn=args.in_person_floor,
            decision=args.decision,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "record-sale":
        res = record_confirmed_sale(
            journal_db_path=args.journal_db,
            ad_id=args.ad_id,
            confirmed_sale_price_byn=args.confirmed_price,
            note=args.note,
            confirmed_sale_ts=args.sale_ts,
            buy_price_byn=args.buy_price,
            expenses_byn=args.expenses,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "journal-report":
        res = generate_journal_report(args.journal_db)
        out_str = json.dumps(res, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(out_str, encoding="utf-8")
        print(out_str)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
