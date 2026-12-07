"""Comparable-based asking-price estimator and pre-outcome prediction log (v4.0.4).

Shadow-mode pricing module: reads accumulated SQLite observations (`ml_ads`),
deduplicates same-phone relists/reseller copies without relying on Kufar's
salted `account_id`, computes Minsk comparable statistics (median, P25–P75),
and freezes pre-outcome predictions in `prediction_log` for later verification
against manually confirmed transactions.

No network calls on import and no side effects on `sniper.py` thresholds.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import math
import os
import re
import sqlite3
import statistics
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from rapidfuzz import fuzz as _rf_fuzz
    HAS_RAPIDFUZZ = True
except ImportError:
    _rf_fuzz = None
    HAS_RAPIDFUZZ = False


ALGO_VERSION = "v4.0.4-comparables-shadow"
RANGE_DISCLAIMER = "разброс цен объявлений (P25–P75), не прогноз цены сделки"
INSUFFICIENT_DATA_LABEL = "мало данных"

MIN_SAMPLE_OK = 8
MIN_SAMPLE_LOW = 5
DEFAULT_WINDOW_DAYS = 7
DEFAULT_MAX_PRICE_BYN = 5500.0
MINSK_REGION = "Минск"

# Имена по умолчанию в Kufar, по которым нельзя связывать разных людей без сходства текста
GENERIC_SELLER_NAMES = {
    "", "пользователь", "user", "продавец", "владелец", "телефон",
    "..", ".", "-", "_", "none", "null", "unknown", "частное лицо",
}

# Признаки явных коммерческих/магазинных объявлений в тексте или имени продавца
COMMERCIAL_SELLER_MARKERS = (
    "магазин", "ломбард", "скупка", "trade-in", "trade in", "трейд-ин",
    "трейд ин", "сервисный центр", "рассрочк", "кредит", "опт", "оптом",
    "витринн", "в наличии все модели", "доставка по рб", "гарантия 12 мес",
    "ooo ", "ооо ", "ип ", "чтуп", "унп ",
)

# Запрещённые источники для confirmed_sale_price_byn (404/недоступность != сделка)
FORBIDDEN_SALE_NOTE_MARKERS = (
    "404", "410", "unavailable", "недоступ", "исчез", "удален", "удалён",
    "graveyard", "legacy_inference", "api_inactive",
)


def get_model_sample_floor(model_name: str) -> float:
    """Нижний порог цены (BYN) для отсечения мусора/скама (зеркало sniper.py)."""
    name = model_name or ""
    if name.startswith("iPhone 16"):
        return 650.0
    if name.startswith("iPhone 15"):
        return 500.0
    if name.startswith("iPhone 14"):
        return 380.0
    if name.startswith("iPhone 13"):
        return 300.0
    if name.startswith("iPhone 12"):
        return 240.0
    if name.startswith("iPhone 11"):
        return 200.0
    if name.startswith(("Samsung S25", "Samsung S24 Ultra", "Pixel 9 Pro")):
        return 500.0
    if name.startswith(("Samsung S24", "Samsung S23 Ultra", "Pixel 9", "Pixel 8 Pro")):
        return 350.0
    if name.startswith(("Samsung S23", "Pixel 8")):
        return 260.0
    return 130.0


def extract_seller_name(account_parameters_json: Any) -> str:
    """Извлекает имя продавца из `account_parameters_json` (вместо плавающего `account_id`)."""
    if not account_parameters_json:
        return ""
    params = account_parameters_json
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (ValueError, TypeError):
            return ""
    if not isinstance(params, list):
        return ""
    for item in params:
        if isinstance(item, dict) and item.get("p") == "name":
            val = str(item.get("v") or item.get("vl") or "").strip()
            return val
    return ""


def normalize_seller_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (name or "").strip().lower().replace("ё", "е"))
    return cleaned


def is_generic_seller_name(name: str) -> bool:
    norm = normalize_seller_name(name)
    if norm in GENERIC_SELLER_NAMES or len(norm) < 2:
        return True
    if not re.search(r"[a-zа-я0-9]", norm):
        return True
    return False


def normalize_text_for_dedup(subject: Optional[str], body: Optional[str]) -> str:
    """Нормализует заголовок и описание для поиска дублей и перевыставлений."""
    raw = f"{subject or ''} {body or ''}".lower().replace("ё", "е")
    raw = re.sub(r"https?://\S+", " ", raw)
    raw = re.sub(r"[^a-zа-я0-9%]+", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


def _text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    if HAS_RAPIDFUZZ and _rf_fuzz is not None:
        return float(_rf_fuzz.token_set_ratio(a, b))
    tokens_a = set(a.split())
    tokens_b = set(b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    inter = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return 100.0 * inter / union


def is_commercial_listing(row: Dict[str, Any]) -> bool:
    """Определяет явные магазинные/коммерческие объявления."""
    if row.get("company_ad") == 1:
        return True
    seller_norm = normalize_seller_name(extract_seller_name(row.get("account_parameters_json")))
    text_low = f"{row.get('subject') or ''} {row.get('body') or ''}".lower().replace("ё", "е")
    if any(m in seller_norm for m in ("магазин", "ломбард", "скупка", "store", "shop", "gsm", "apple_")):
        return True
    hits = sum(1 for m in COMMERCIAL_SELLER_MARKERS if m in text_low)
    return hits >= 2


def condition_bucket_from_row(row: Dict[str, Any]) -> Optional[str]:
    """Определяет ценовой бакет: 'clean', 'defective' или None (если бан/невалидно)."""
    status = str(row.get("status") or "").lower()
    if status == "banned":
        return None
    if row.get("ban_reason"):
        return None
    grade = str(row.get("condition_grade") or "").lower()
    if grade == "banned_or_parts":
        return None
    if grade == "defective":
        return "defective"
    has_defects = row.get("has_defects")
    if has_defects in (1, True):
        return "defective"
    if has_defects in (0, False) or grade in ("used_stated_ok", "condition_unverified", "clean"):
        return "clean"
    # Если has_defects is None, не относим молча к clean
    return None


def battery_bucket_from_health(battery_health: Optional[int]) -> str:
    """Группировка АКБ для опциональной детализации внутри бакета clean."""
    if battery_health is None:
        return "unknown"
    try:
        val = int(battery_health)
    except (ValueError, TypeError):
        return "unknown"
    if val >= 85:
        return "ge_85"
    if 80 <= val <= 84:
        return "80_84"
    return "lt_80"


def _rows_are_same_phone(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Проверяет, являются ли два объявления одной (model, memory) вероятным дублем/перевыставлением."""
    if str(a.get("ad_id") or "") and str(a.get("ad_id")) == str(b.get("ad_id")):
        return True

    text_a = a["_norm_text"]
    text_b = b["_norm_text"]
    body_a = a["_norm_body"]
    body_b = b["_norm_body"]

    # 1. Точное совпадение содержательного описания
    if len(body_a) >= 25 and body_a == body_b:
        return True

    seller_a = a["_seller_norm"]
    seller_b = b["_seller_norm"]
    same_named_seller = (
        bool(seller_a)
        and seller_a == seller_b
        and not a["_seller_generic"]
    )

    price_a = float(a.get("price_byn") or 0.0)
    price_b = float(b.get("price_byn") or 0.0)
    max_p = max(price_a, price_b, 1.0)
    price_close_5 = abs(price_a - price_b) / max_p <= 0.05
    price_close_12 = abs(price_a - price_b) / max_p <= 0.12

    bat_a = a.get("battery_health")
    bat_b = b.get("battery_health")
    same_bat = (bat_a is not None and bat_b is not None and int(bat_a) == int(bat_b))

    # 2. Тот же нешаблонный продавец + (тот же АКБ и близкая цена, либо высокий текстовый матч)
    if same_named_seller:
        if same_bat and price_close_12:
            return True
        if len(text_a) >= 20 and len(text_b) >= 20:
            sim = _text_similarity(text_a, text_b)
            if sim >= 85.0:
                return True
            if sim >= 72.0 and price_close_5:
                return True
        if price_a == price_b and a.get("_norm_subject") == b.get("_norm_subject") and len(a.get("_norm_subject") or "") >= 10:
            return True

    # 3. Очень высокое совпадение длинного описания (даже при имени «Пользователь» или смене аккаунта)
    if len(body_a) >= 45 and len(body_b) >= 45:
        sim_body = _text_similarity(body_a, body_b)
        distinct_named_sellers = (
            bool(seller_a) and bool(seller_b)
            and not a["_seller_generic"] and not b["_seller_generic"]
            and seller_a != seller_b
        )
        strict_thresh = 96.0 if distinct_named_sellers else 92.0
        if sim_body >= strict_thresh:
            return True
        if not distinct_named_sellers and sim_body >= 86.0 and (same_bat or price_close_5):
            return True

    return False


def _prepare_dedup_record(row: Dict[str, Any]) -> Dict[str, Any]:
    rec = dict(row)
    seller_raw = row.get("seller_name") or extract_seller_name(row.get("account_parameters_json"))
    seller_norm = normalize_seller_name(seller_raw)
    rec["_seller_norm"] = seller_norm
    rec["_seller_generic"] = is_generic_seller_name(seller_raw)
    rec["_norm_subject"] = normalize_text_for_dedup(row.get("subject"), "")
    rec["_norm_body"] = normalize_text_for_dedup("", row.get("body"))
    rec["_norm_text"] = normalize_text_for_dedup(row.get("subject"), row.get("body"))
    return rec


def deduplicate_comparables(
    rows: Sequence[Dict[str, Any]],
    target_row: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Дедуплицирует аналоги внутри `(model, memory)` и исключает сам оцениваемый лот и его дубли.

    Из каждого кластера дублей оставляет 1 наиболее свежего представителя
    (по `last_seen_ts`, затем `list_time_ts`, затем `ad_id` для детерминизма).
    """
    prepared_target = _prepare_dedup_record(target_row) if target_row else None
    target_ad_id = str(target_row.get("ad_id") or "") if target_row else ""

    prepared = [_prepare_dedup_record(r) for r in rows]
    # Сортируем от самых свежих к более старым, чтобы представитель кластера был самым свежим
    prepared.sort(
        key=lambda r: (
            int(r.get("last_seen_ts") or 0),
            int(r.get("list_time_ts") or 0),
            str(r.get("ad_id") or ""),
        ),
        reverse=True,
    )

    representatives: List[Dict[str, Any]] = []
    removed_count = 0

    for cand in prepared:
        cand_id = str(cand.get("ad_id") or "")
        if target_ad_id and cand_id == target_ad_id:
            removed_count += 1
            continue
        if prepared_target is not None and _rows_are_same_phone(cand, prepared_target):
            removed_count += 1
            continue

        is_dup = False
        for rep in representatives:
            if _rows_are_same_phone(cand, rep):
                is_dup = True
                break
        if is_dup:
            removed_count += 1
        else:
            representatives.append(cand)

    return representatives, removed_count


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Линейная интерполяция квантиля q in [0, 1] на отсортированном списке."""
    n = len(sorted_vals)
    if n == 0:
        raise ValueError("Empty sequence")
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _compute_price_stats(
    rows: Sequence[Dict[str, Any]],
    as_of_ts: int,
    window_days: int,
) -> Dict[str, Any]:
    n = len(rows)
    comparable_ids = [str(r["ad_id"]) for r in rows]
    seen_ages_h = [max(0.0, (as_of_ts - int(r.get("last_seen_ts") or as_of_ts)) / 3600.0) for r in rows]
    list_ages_h = [
        max(0.0, (as_of_ts - int(r.get("list_time_ts") or r.get("first_seen_ts") or as_of_ts)) / 3600.0)
        for r in rows
    ]
    fresh_24h = sum(1 for h in list_ages_h if h <= 24.0)
    fresh_72h = sum(1 for h in list_ages_h if h <= 72.0)

    freshness_med_h = round(statistics.median(seen_ages_h), 1) if seen_ages_h else None
    listing_age_med_h = round(statistics.median(list_ages_h), 1) if list_ages_h else None

    if n < MIN_SAMPLE_LOW:
        return {
            "status": "insufficient_data",
            "status_label": INSUFFICIENT_DATA_LABEL,
            "median_byn": None,
            "p25_byn": None,
            "p75_byn": None,
            "sample_size": n,
            "freshness_median_hours": freshness_med_h,
            "listing_age_median_hours": listing_age_med_h,
            "fresh_24h_count": fresh_24h,
            "fresh_72h_count": fresh_72h,
            "window_days": window_days,
            "comparable_ad_ids": comparable_ids,
            "range_disclaimer": RANGE_DISCLAIMER,
        }

    prices = sorted(float(r["price_byn"]) for r in rows)
    p25 = round(_percentile(prices, 0.25), 1)
    med = round(_percentile(prices, 0.50), 1)
    p75 = round(_percentile(prices, 0.75), 1)

    status = "ok" if n >= MIN_SAMPLE_OK else "low_sample"
    status_label = "достаточно данных" if status == "ok" else f"мало аналогов (n={n}, предупреждение)"

    return {
        "status": status,
        "status_label": status_label,
        "median_byn": med,
        "p25_byn": p25,
        "p75_byn": p75,
        "sample_size": n,
        "freshness_median_hours": freshness_med_h,
        "listing_age_median_hours": listing_age_med_h,
        "fresh_24h_count": fresh_24h,
        "fresh_72h_count": fresh_72h,
        "window_days": window_days,
        "comparable_ad_ids": comparable_ids,
        "range_disclaimer": RANGE_DISCLAIMER,
    }


def _fetch_candidate_rows(
    conn: sqlite3.Connection,
    model: str,
    memory: int,
    as_of_ts: int,
    window_days: int,
    region: str = MINSK_REGION,
    historical_mode: bool = False,
) -> List[Dict[str, Any]]:
    cutoff_ts = as_of_ts - int(window_days) * 86400
    floor_price = get_model_sample_floor(model)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(ml_ads)").fetchall()}
    has_unavail_col = "unavailable_detected_ts" in cols

    if historical_mode:
        # Для бэктеста без утечки из будущего:
        # берём только объявления, появившиеся <= as_of_ts, свежие в окне [cutoff_ts, as_of_ts],
        # и ещё не ставшие недоступными на момент as_of_ts.
        unavail_clause = (
            "AND (unavailable_detected_ts IS NULL OR unavailable_detected_ts > ?)"
            if has_unavail_col else ""
        )
        params: List[Any] = [
            region, model, int(memory), floor_price, DEFAULT_MAX_PRICE_BYN,
            as_of_ts, cutoff_ts,
        ]
        if has_unavail_col:
            params.append(as_of_ts)
        sql = f"""
            SELECT ad_id, subject, body, price_byn, first_price_byn, company_ad,
                   region, district, account_parameters_json, ad_parameters_json,
                   model, memory, is_assumed_mem, battery_health, color, has_box,
                   has_defects, status, ban_reason, list_time_ts, first_seen_ts, last_seen_ts
            FROM ml_ads
            WHERE region = ?
              AND model = ?
              AND memory = ?
              AND COALESCE(is_assumed_mem, 1) = 0
              AND status != 'banned'
              AND ban_reason IS NULL
              AND price_byn >= ?
              AND price_byn <= ?
              AND first_seen_ts <= ?
              AND COALESCE(last_seen_ts, first_seen_ts) >= ?
              {unavail_clause}
        """
    else:
        sql = """
            SELECT ad_id, subject, body, price_byn, first_price_byn, company_ad,
                   region, district, account_parameters_json, ad_parameters_json,
                   model, memory, is_assumed_mem, battery_health, color, has_box,
                   has_defects, status, ban_reason, list_time_ts, first_seen_ts, last_seen_ts
            FROM ml_ads
            WHERE status = 'active'
              AND region = ?
              AND model = ?
              AND memory = ?
              AND COALESCE(is_assumed_mem, 1) = 0
              AND ban_reason IS NULL
              AND price_byn >= ?
              AND price_byn <= ?
              AND last_seen_ts >= ?
              AND last_seen_ts <= ?
        """
        params = [region, model, int(memory), floor_price, DEFAULT_MAX_PRICE_BYN, cutoff_ts, as_of_ts]

    conn_factory_prev = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.row_factory = conn_factory_prev

    if historical_mode:
        # В историческом режиме подставляем цену, известную на момент <= as_of_ts (без будущих снижений!)
        has_ph = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_history'"
        ).fetchone() is not None
        if has_ph and rows:
            for r in rows:
                ph = conn.execute(
                    "SELECT price_byn FROM price_history WHERE ad_id = ? AND ts <= ? ORDER BY ts DESC, id DESC LIMIT 1",
                    (r["ad_id"], as_of_ts),
                ).fetchone()
                if ph is not None and ph[0] is not None:
                    r["price_byn"] = float(ph[0])
                elif r.get("first_price_byn") is not None:
                    r["price_byn"] = float(r["first_price_byn"])
            rows = [r for r in rows if floor_price <= float(r["price_byn"] or 0) <= DEFAULT_MAX_PRICE_BYN]

    return rows


def estimate_market_price(
    conn: sqlite3.Connection,
    model: str,
    memory: Optional[int],
    condition_bucket: str = "clean",
    *,
    target_ad_id: Optional[str] = None,
    target_ad: Optional[Dict[str, Any]] = None,
    battery_health: Optional[int] = None,
    is_assumed_mem: bool = False,
    window_days: int = DEFAULT_WINDOW_DAYS,
    as_of_ts: Optional[int] = None,
    region: str = MINSK_REGION,
    exclude_commercial: bool = True,
    historical_mode: bool = False,
) -> Dict[str, Any]:
    """Оценивает рыночный диапазон цен объявлений по свежим уникальным аналогам Минска.

    Работает параллельно старой формуле (shadow mode).
    Всегда исключает `target_ad_id` и вероятные дубли/перевыставления того же телефона.
    """
    now_ts = int(as_of_ts if as_of_ts is not None else time.time())
    bucket = "defective" if condition_bucket == "defective" else "clean"
    bat_bucket = battery_bucket_from_health(battery_health)

    base_meta = {
        "algo_version": ALGO_VERSION,
        "model": model,
        "memory": int(memory) if memory is not None else None,
        "region": region,
        "condition_bucket": bucket,
        "battery_bucket": bat_bucket,
        "is_assumed_mem": bool(is_assumed_mem),
        "as_of_ts": now_ts,
        "window_days": int(window_days),
    }

    if not model or memory is None:
        empty = _compute_price_stats([], now_ts, window_days)
        return {
            **base_meta,
            **empty,
            "raw_candidates_count": 0,
            "dedup_removed_count": 0,
            "battery_subbucket_estimate": None,
            "reason": "missing_model_or_memory",
        }

    candidates = _fetch_candidate_rows(
        conn, model, int(memory), now_ts, window_days, region=region, historical_mode=historical_mode
    )

    # Фильтруем по condition_bucket и коммерческим объявлениям
    filtered: List[Dict[str, Any]] = []
    for r in candidates:
        if condition_bucket_from_row(r) != bucket:
            continue
        if exclude_commercial and is_commercial_listing(r):
            continue
        filtered.append(r)

    target_payload: Optional[Dict[str, Any]] = None
    if target_ad is not None:
        target_payload = dict(target_ad)
        if target_ad_id and not target_payload.get("ad_id"):
            target_payload["ad_id"] = str(target_ad_id)
    elif target_ad_id:
        target_payload = {"ad_id": str(target_ad_id)}

    unique_comps, removed_cnt = deduplicate_comparables(filtered, target_row=target_payload)
    stats = _compute_price_stats(unique_comps, now_ts, window_days)

    # Опциональная детализация по АКБ внутри clean (если известен АКБ и есть >=5 аналогов в подгруппе)
    bat_sub_est: Optional[Dict[str, Any]] = None
    if bucket == "clean" and bat_bucket in ("ge_85", "80_84"):
        sub_rows = [r for r in unique_comps if battery_bucket_from_health(r.get("battery_health")) == bat_bucket]
        if len(sub_rows) >= MIN_SAMPLE_LOW:
            bat_sub_est = _compute_price_stats(sub_rows, now_ts, window_days)
            bat_sub_est["battery_bucket"] = bat_bucket

    return {
        **base_meta,
        **stats,
        "raw_candidates_count": len(filtered),
        "dedup_removed_count": removed_cnt,
        "battery_subbucket_estimate": bat_sub_est,
    }


estimate_asking_market = estimate_market_price


def format_telegram_shadow_block(estimate: Dict[str, Any]) -> str:
    """Форматирует блок параллельной (shadow) оценки для Telegram-карточки (HTML)."""
    n = int(estimate.get("sample_size") or 0)
    bucket_ru = "с дефектами / слабым АКБ" if estimate.get("condition_bucket") == "defective" else "без распознанных дефектов"
    window_days = int(estimate.get("window_days") or DEFAULT_WINDOW_DAYS)

    if estimate.get("status") == "insufficient_data" or estimate.get("median_byn") is None:
        return (
            f"🧪 <b>Новая оценка (shadow, Минск, {window_days} дн., {bucket_ru}):</b> "
            f"<i>{INSUFFICIENT_DATA_LABEL}</i> (n={n} уникальных аналогов)\n"
            f"<i>Примечание: {RANGE_DISCLAIMER}.</i>"
        )

    med = estimate["median_byn"]
    p25 = estimate["p25_byn"]
    p75 = estimate["p75_byn"]
    warn = " ⚠️ <i>мало аналогов</i>" if estimate.get("status") == "low_sample" else ""
    fresh_72 = estimate.get("fresh_72h_count", 0)
    sub = estimate.get("battery_subbucket_estimate")
    sub_line = ""
    if sub and sub.get("median_byn") is not None:
        b_label = "АКБ ≥85%" if sub.get("battery_bucket") == "ge_85" else "АКБ 80–84%"
        sub_line = (
            f"\n   • 🔋 Подгруппа ({b_label}): медиана <b>{sub['median_byn']:.0f} BYN</b>, "
            f"{sub['p25_byn']:.0f}–{sub['p75_byn']:.0f} BYN (n={sub['sample_size']})"
        )

    disclaimer_title = RANGE_DISCLAIMER[0].upper() + RANGE_DISCLAIMER[1:]
    return (
        f"🧪 <b>Новая оценка (shadow, Минск, {window_days} дн., {bucket_ru}):</b>{warn}\n"
        f"   • Медиана аналогов: <b>~{med:.0f} BYN</b> (n={n}, свежих ≤72ч: {fresh_72})\n"
        f"   • {html.escape(disclaimer_title)}: <b>{p25:.0f}–{p75:.0f} BYN</b>"
        f"{sub_line}"
    )


def format_report_summary(estimate: Dict[str, Any]) -> str:
    """Короткая текстовая сводка для отчётов и логов (без HTML)."""
    n = int(estimate.get("sample_size") or 0)
    if estimate.get("status") == "insufficient_data" or estimate.get("median_byn") is None:
        return f"{INSUFFICIENT_DATA_LABEL} (n={n}; {RANGE_DISCLAIMER})"
    warn = " [мало аналогов]" if estimate.get("status") == "low_sample" else ""
    return (
        f"медиана {estimate['median_byn']:.0f} BYN{warn}; "
        f"{RANGE_DISCLAIMER}: {estimate['p25_byn']:.0f}–{estimate['p75_byn']:.0f} BYN (n={n})"
    )


# ================= ЖУРНАЛ ПРОГНОЗОВ ДО ИСХОДА (prediction_log) =================

def init_prediction_log(conn: sqlite3.Connection) -> None:
    """Создаёт таблицу `prediction_log` и индексы (идемпотентно)."""
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prediction_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                predicted_ts INTEGER NOT NULL,
                algo_version TEXT NOT NULL,
                ad_id TEXT NOT NULL,
                asking_price_byn REAL NOT NULL,
                model TEXT,
                memory INTEGER,
                is_assumed_mem INTEGER,
                condition_grade TEXT,
                battery_health INTEGER,
                has_box INTEGER,
                defect_tags_json TEXT,
                legacy_showcase_byn REAL,
                legacy_adjusted_byn REAL,
                legacy_sample_size INTEGER,
                new_status TEXT NOT NULL,
                new_median_byn REAL,
                new_p25_byn REAL,
                new_p75_byn REAL,
                new_sample_size INTEGER NOT NULL DEFAULT 0,
                freshness_median_hours REAL,
                comparable_ids_json TEXT NOT NULL DEFAULT '[]',
                ml_experimental_byn REAL,
                confirmed_sale_price_byn REAL,
                confirmed_sale_ts INTEGER,
                confirmed_sale_note TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pred_log_ad_ts ON prediction_log(ad_id, predicted_ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pred_log_confirmed ON prediction_log(confirmed_sale_price_byn)")


def log_prediction(
    conn: sqlite3.Connection,
    *,
    ad_id: str,
    asking_price_byn: float,
    model: Optional[str],
    memory: Optional[int],
    is_assumed_mem: Optional[bool],
    condition_grade: Optional[str],
    battery_health: Optional[int],
    has_box: Optional[int],
    defect_tags: Optional[Sequence[str]],
    new_estimate: Dict[str, Any],
    legacy_showcase_byn: Optional[float] = None,
    legacy_adjusted_byn: Optional[float] = None,
    legacy_sample_size: Optional[int] = None,
    ml_experimental_byn: Optional[float] = None,
    algo_version: Optional[str] = None,
    predicted_ts: Optional[int] = None,
) -> int:
    """Фиксирует прогноз ДО любого исхода. Поля `confirmed_sale_*` всегда остаются NULL."""
    init_prediction_log(conn)
    ts = int(predicted_ts if predicted_ts is not None else time.time())
    ver = str(algo_version or new_estimate.get("algo_version") or ALGO_VERSION)
    box_val = has_box if has_box in (0, 1) else None
    assumed_val = None if is_assumed_mem is None else (1 if is_assumed_mem else 0)
    tags_json = json.dumps(list(defect_tags or []), ensure_ascii=False)
    comp_ids_json = json.dumps(list(new_estimate.get("comparable_ad_ids") or []), ensure_ascii=False)

    with conn:
        cur = conn.execute(
            """
            INSERT INTO prediction_log (
                predicted_ts, algo_version, ad_id, asking_price_byn,
                model, memory, is_assumed_mem, condition_grade, battery_health,
                has_box, defect_tags_json,
                legacy_showcase_byn, legacy_adjusted_byn, legacy_sample_size,
                new_status, new_median_byn, new_p25_byn, new_p75_byn,
                new_sample_size, freshness_median_hours, comparable_ids_json,
                ml_experimental_byn,
                confirmed_sale_price_byn, confirmed_sale_ts, confirmed_sale_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
            """,
            (
                ts, ver, str(ad_id), float(asking_price_byn),
                model, int(memory) if memory is not None else None, assumed_val,
                condition_grade, int(battery_health) if battery_health is not None else None,
                box_val, tags_json,
                legacy_showcase_byn, legacy_adjusted_byn, legacy_sample_size,
                str(new_estimate.get("status") or "insufficient_data"),
                new_estimate.get("median_byn"),
                new_estimate.get("p25_byn"),
                new_estimate.get("p75_byn"),
                int(new_estimate.get("sample_size") or 0),
                new_estimate.get("freshness_median_hours"),
                comp_ids_json,
                ml_experimental_byn,
            ),
        )
        return int(cur.lastrowid)


def record_confirmed_sale(
    conn: sqlite3.Connection,
    ad_id: str,
    sale_price_byn: float,
    *,
    sale_ts: Optional[int] = None,
    note: str = "",
    prediction_id: Optional[int] = None,
) -> int:
    """Ручная фиксация подтверждённой реальной сделки.

    Никогда не допускает запись 404/исчезновения как подтверждённой сделки.
    Возвращает число обновлённых строк в `prediction_log`.
    """
    init_prediction_log(conn)
    price = float(sale_price_byn)
    if price <= 0:
        raise ValueError("confirmed_sale_price_byn must be positive")
    note_clean = (note or "").strip()
    note_low = note_clean.lower()
    if any(m in note_low for m in FORBIDDEN_SALE_NOTE_MARKERS):
        raise ValueError(
            "Confirmed sale cannot be recorded from HTTP 404 / unavailability / heuristic inference."
        )

    ts = int(sale_ts if sale_ts is not None else time.time())
    with conn:
        if prediction_id is not None:
            cur = conn.execute(
                """
                UPDATE prediction_log
                SET confirmed_sale_price_byn = ?, confirmed_sale_ts = ?, confirmed_sale_note = ?
                WHERE id = ? AND ad_id = ?
                """,
                (price, ts, note_clean or "manual_confirmed", int(prediction_id), str(ad_id)),
            )
        else:
            cur = conn.execute(
                """
                UPDATE prediction_log
                SET confirmed_sale_price_byn = ?, confirmed_sale_ts = ?, confirmed_sale_note = ?
                WHERE id = (
                    SELECT id FROM prediction_log
                    WHERE ad_id = ?
                    ORDER BY predicted_ts DESC, id DESC
                    LIMIT 1
                )
                """,
                (price, ts, note_clean or "manual_confirmed", str(ad_id)),
            )
        updated = cur.rowcount

        # Также обновляем ml_ads / lot_history, если колонки confirmed_sale_price существуют
        for table in ("ml_ads", "lot_history"):
            t_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if t_exists:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "confirmed_sale_price" in cols and "confirmed_sale_ts" in cols:
                    conn.execute(
                        f"UPDATE {table} SET confirmed_sale_price = ?, confirmed_sale_ts = ? WHERE ad_id = ?",
                        (price, ts, str(ad_id)),
                    )
    return updated


def _error_metrics(pairs: Sequence[Tuple[float, float]]) -> Dict[str, Any]:
    if not pairs:
        return {
            "count": 0,
            "mdae_byn": None,
            "mae_byn": None,
            "mdape_pct": None,
            "overest_gt15_pct": None,
            "overest_gt80_pct": None,
        }
    abs_errs = [abs(pred - actual) for pred, actual in pairs]
    pct_errs = [abs(pred - actual) / actual * 100.0 for pred, actual in pairs if actual > 0]
    over15 = sum(1 for pred, actual in pairs if actual > 0 and (pred - actual) / actual > 0.15)
    over80 = sum(1 for pred, actual in pairs if (pred - actual) > 80.0)
    n = len(pairs)
    return {
        "count": n,
        "mdae_byn": round(statistics.median(abs_errs), 1),
        "mae_byn": round(statistics.mean(abs_errs), 1),
        "mdape_pct": round(statistics.median(pct_errs), 1) if pct_errs else None,
        "overest_gt15_pct": round(over15 / n * 100.0, 1),
        "overest_gt80_pct": round(over80 / n * 100.0, 1),
    }


def export_prediction_reconciliation(
    conn: sqlite3.Connection,
    *,
    only_confirmed: bool = False,
) -> Dict[str, Any]:
    """Формирует сверку замороженных прогнозов с подтверждёнными исходами."""
    init_prediction_log(conn)
    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        where = "WHERE confirmed_sale_price_byn IS NOT NULL" if only_confirmed else ""
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM prediction_log {where} ORDER BY predicted_ts ASC, id ASC").fetchall()]
    finally:
        conn.row_factory = prev_factory

    confirmed = [r for r in rows if r.get("confirmed_sale_price_byn") is not None]
    legacy_pairs = [
        (float(r["legacy_adjusted_byn"]), float(r["confirmed_sale_price_byn"]))
        for r in confirmed if r.get("legacy_adjusted_byn") is not None
    ]
    new_pairs = [
        (float(r["new_median_byn"]), float(r["confirmed_sale_price_byn"]))
        for r in confirmed if r.get("new_median_byn") is not None
    ]
    ml_pairs = [
        (float(r["ml_experimental_byn"]), float(r["confirmed_sale_price_byn"]))
        for r in confirmed if r.get("ml_experimental_byn") is not None
    ]

    in_range_total = 0
    in_range_hits = 0
    for r in confirmed:
        if r.get("new_p25_byn") is not None and r.get("new_p75_byn") is not None:
            in_range_total += 1
            actual = float(r["confirmed_sale_price_byn"])
            if float(r["new_p25_byn"]) <= actual <= float(r["new_p75_byn"]):
                in_range_hits += 1

    return {
        "total_predictions": len(rows),
        "confirmed_sales_count": len(confirmed),
        "range_disclaimer": RANGE_DISCLAIMER,
        "legacy_vs_confirmed": _error_metrics(legacy_pairs),
        "new_vs_confirmed": _error_metrics(new_pairs),
        "ml_experimental_vs_confirmed": _error_metrics(ml_pairs),
        "new_p25_p75_coverage_pct": round(in_range_hits / in_range_total * 100.0, 1) if in_range_total else None,
        "rows": rows,
    }


def reconciliation_rows_to_csv(rows: Sequence[Dict[str, Any]]) -> str:
    if not rows:
        return ""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return buf.getvalue()


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Kufar Sniper v4.0.4 Price Estimator & Prediction Log CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_est = sub.add_parser("estimate", help="Оценить модель по свежим уникальным объявлениям Минска")
    p_est.add_argument("--db", default=os.getenv("DB_FILE", "sniper.db"))
    p_est.add_argument("--model", required=True)
    p_est.add_argument("--memory", type=int, required=True)
    p_est.add_argument("--bucket", choices=("clean", "defective"), default="clean")
    p_est.add_argument("--battery", type=int, default=None)
    p_est.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    p_est.add_argument("--target-ad-id", default=None)

    p_sale = sub.add_parser("record-sale", help="Вручную записать подтверждённую цену реальной сделки")
    p_sale.add_argument("--db", default=os.getenv("DB_FILE", "sniper.db"))
    p_sale.add_argument("--ad-id", required=True)
    p_sale.add_argument("--price", type=float, required=True)
    p_sale.add_argument("--note", default="manual_confirmed")
    p_sale.add_argument("--prediction-id", type=int, default=None)

    p_exp = sub.add_parser("export-reconciliation", help="Выгрузить сверку прогнозов с подтверждёнными исходами")
    p_exp.add_argument("--db", default=os.getenv("DB_FILE", "sniper.db"))
    p_exp.add_argument("--only-confirmed", action="store_true")
    p_exp.add_argument("--format", choices=("json", "csv"), default="json")
    p_exp.add_argument("--out", default=None)

    args = parser.parse_args()
    db_path = Path(args.db).resolve()

    if args.command == "estimate":
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            res = estimate_market_price(
                conn,
                args.model,
                args.memory,
                condition_bucket=args.bucket,
                battery_health=args.battery,
                window_days=args.window_days,
                target_ad_id=args.target_ad_id,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print("\nTelegram shadow block:\n" + format_telegram_shadow_block(res))
        finally:
            conn.close()
    elif args.command == "record-sale":
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            updated = record_confirmed_sale(
                conn, args.ad_id, args.price, note=args.note, prediction_id=args.prediction_id
            )
            print(json.dumps({"updated_prediction_rows": updated, "ad_id": args.ad_id, "confirmed_sale_price_byn": args.price}, ensure_ascii=False))
        finally:
            conn.close()
    elif args.command == "export-reconciliation":
        conn = sqlite3.connect(str(db_path), timeout=30)
        try:
            report = export_prediction_reconciliation(conn, only_confirmed=args.only_confirmed)
            if args.format == "csv":
                out_text = reconciliation_rows_to_csv(report["rows"])
            else:
                out_text = json.dumps(report, ensure_ascii=False, indent=2)
            if args.out:
                Path(args.out).write_text(out_text, encoding="utf-8")
            else:
                print(out_text)
        finally:
            conn.close()


if __name__ == "__main__":
    _cli()
