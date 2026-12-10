"""Offline multi-parameter asking-price ML research & prototype (v4.0.4).

Runs read-only on `sniper.db` using pure Python stdlib + optional `rapidfuzz`
(no numpy/scikit-learn/catboost required). Implements:
1. Feature completeness & environment readiness audit across `ml_ads`.
2. Leakage-free Temporal + Cluster Split (strictly `t_test > T_split` and zero
   shared phone/relist clusters between train and test).
3. Side-by-side benchmark on identical held-out Minsk listings:
   - Legacy formula (5%/35% trimmed showcase + fixed % adjustments)
   - Stratified comparables (`price_estimator.py`: model + memory + condition_bucket)
   - Multi-parameter Hierarchical Quantile Model (P25 / P50 / P75 via pinball loss
     on log asking price with continuous battery %, box, color, defects, memory smoothing).

IMPORTANT: Evaluates OBSERVABLE ASKING PRICES (not real transaction prices,
because `confirmed_sale_price IS NOT NULL = 0`).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from condition_parser import _has_regex_without_negation_stripped, strip_harmless_phrases
from price_estimator import (
    DEFAULT_MAX_PRICE_BYN,
    MINSK_REGION,
    _percentile,
    _prepare_dedup_record,
    _rows_are_same_phone,
    condition_bucket_from_row,
    extract_seller_name,
    get_model_sample_floor,
    is_commercial_listing,
)


# Текстовые паттерны для гранулярных признаков состояния и срочности
_RE_BAT_REPLACED = re.compile(
    r"\b(?:замен\w*|менял\w*|поменял\w*|новый|новая)\s+(?:акб|аккумулятор\w*|батаре\w*)\b"
    r"|\b(?:акб|аккумулятор\w*|батаре\w*)\s+(?:замен\w*|менял\w*|поменял\w*|новый|новая)\b"
    r"|\bусиленн\w*\s+батаре\w*\b"
)
_RE_HEAVY_COSMETIC = re.compile(r"\b(?:скол\w*|глубокие\s+царапин\w*|царапин\w*\s+(?:на|по)\s+экран\w*|вмятин\w*|коцк\w*)\b")
_RE_LIGHT_COSMETIC = re.compile(r"\b(?:потертост\w*|микроцарапин\w*|мелкие\s+царапин\w*|следы\s+от\s+чехла)\b")
_RE_SCREEN_ISSUE = re.compile(r"\b(?:пиксел\w*|выгоран\w*|пятн\w*\s+на\s+экран\w*|полос\w*\s+на\s+экран\w*|экран\s+менял\w*|дисплей\s+менял\w*|ошибка\s+об\s+экран\w*)\b")
_RE_CAMERA_ISSUE = re.compile(r"\b(?:камер\w*\s+менял\w*|менял\w*\s+камер\w*|не\s+работает\s+0\.5|ширик|пятн\w*\s+на\s+камер\w*|трясет\w*\s+камер\w*|мутная\s+камер\w*)\b")
_RE_SPEAKER_ISSUE = re.compile(r"\b(?:тихий\s+динамик|динамик\s+(?:немного\s+)?тихий|хрипит\s+динамик|плохо\s+слышно|микрофон\w*\s+(?:тихий|не\s+работает|проблем))\b")
_RE_REPAIR_MENTION = re.compile(r"\b(?:вскрывал\w*|ремонтировал\w*|менял\w*\s+задн\w*\s+крышк\w*|крышк\w*\s+менял\w*|неоригинальн\w*)\b")
_RE_URGENT = re.compile(r"(?<!не\s)\b(?:срочно|только\s+сегодня|до\s+вечера|до\s+завтра|быстрым\s+торг|нужны\s+деньги|уезжаю)\b")
_RE_IDEAL = re.compile(r"\b(?:идеал\w*|как\s+новый|10\s*/\s*10|без\s+(?:царапин|сколов|нюансов|дефектов)|не\s+вскрывался|в\s+ремонте\s+не\s+был)\b")
_RE_DISCOUNT_COLOR = re.compile(r"\b(?:красн\w*|розов\w*|желт\w*|кораллов\w*|red|pink|yellow|coral)\b")
_DEFECT_TEXT_PATTERNS = {
    "txt_bat_replaced": _RE_BAT_REPLACED,
    "txt_heavy_cosmetic": _RE_HEAVY_COSMETIC,
    "txt_light_cosmetic": _RE_LIGHT_COSMETIC,
    "txt_screen_issue": _RE_SCREEN_ISSUE,
    "txt_camera_issue": _RE_CAMERA_ISSUE,
    "txt_speaker_issue": _RE_SPEAKER_ISSUE,
    "txt_repair_mention": _RE_REPAIR_MENTION,
}


def check_environment_packages() -> Dict[str, Optional[str]]:
    """Проверяет, какие пакеты реально доступны в текущем Python-окружении."""
    packages = ("rapidfuzz", "numpy", "scipy", "sklearn", "lightgbm", "catboost", "torch")
    result: Dict[str, Optional[str]] = {}
    for pkg in packages:
        spec = importlib.util.find_spec(pkg)
        if spec is None:
            result[pkg] = None
        else:
            try:
                mod = __import__(pkg)
                result[pkg] = getattr(mod, "__version__", "installed")
            except Exception:
                result[pkg] = "installed"
    return result


def audit_feature_completeness(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Считает заполненность всех признаков на полной таблице `ml_ads`."""
    prev = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(ml_ads)").fetchall()}
        conf_expr = "SUM(confirmed_sale_price IS NOT NULL)" if "confirmed_sale_price" in cols else "0"
        row = dict(conn.execute(f"""
            SELECT
                COUNT(*) total_rows,
                SUM(region = 'Минск') minsk_rows,
                SUM(model IS NOT NULL) recognized_model,
                SUM(model LIKE 'iPhone%') iphone_rows,
                SUM(model IS NOT NULL AND model NOT LIKE 'iPhone%') android_wl_rows,
                SUM(model IS NOT NULL AND COALESCE(is_assumed_mem, 1) = 0) explicit_memory,
                SUM(model IS NOT NULL AND COALESCE(is_assumed_mem, 0) = 1) assumed_memory,
                SUM(battery_health IS NOT NULL) battery_filled_all,
                SUM(model LIKE 'iPhone%' AND battery_health IS NOT NULL) battery_filled_iphone,
                SUM(has_box IS NOT NULL) has_box_known,
                SUM(has_box = 1) has_box_yes,
                SUM(has_box = 0) has_box_no,
                SUM(color IS NOT NULL AND color != 'не указан') color_known,
                SUM(district IS NOT NULL AND district != 'Не указан') district_known,
                SUM(company_ad = 1) company_ad_true,
                SUM(images_count > 0) has_images,
                SUM(body IS NOT NULL AND LENGTH(TRIM(body)) > 0) has_body,
                SUM(has_defects = 1) has_defects_1,
                SUM(has_defects = 0) has_defects_0,
                SUM(price_drops_count > 0) has_price_drops,
                {conf_expr} confirmed_sales
            FROM ml_ads
        """).fetchone())

        # Дополнительные текстовые признаки на распознанных строках
        text_counts = Counter()
        rec_total = 0
        for r in conn.execute("SELECT subject, body, ad_parameters_json FROM ml_ads WHERE model IS NOT NULL"):
            rec_total += 1
            txt = f"{r['subject'] or ''} {r['body'] or ''}".lower().replace("ё", "е")
            if _RE_BAT_REPLACED.search(txt):
                text_counts["battery_replaced_text"] += 1
            if _RE_HEAVY_COSMETIC.search(txt):
                text_counts["heavy_cosmetic_text"] += 1
            if _RE_LIGHT_COSMETIC.search(txt):
                text_counts["light_cosmetic_text"] += 1
            if _RE_SCREEN_ISSUE.search(txt):
                text_counts["screen_issue_text"] += 1
            if _RE_CAMERA_ISSUE.search(txt):
                text_counts["camera_issue_text"] += 1
            if _RE_SPEAKER_ISSUE.search(txt):
                text_counts["speaker_issue_text"] += 1
            if _RE_URGENT.search(txt):
                text_counts["urgent_text"] += 1
            if _RE_IDEAL.search(txt):
                text_counts["ideal_stated_text"] += 1
    finally:
        conn.row_factory = prev

    total = max(1, int(row["total_rows"] or 0))
    iphone_n = max(1, int(row["iphone_rows"] or 0))
    rec_n = max(1, rec_total)
    return {
        "counts": row,
        "rates_pct": {
            "recognized_model": round(row["recognized_model"] / total * 100, 1),
            "explicit_memory_of_recognized": round(row["explicit_memory"] / rec_n * 100, 1),
            "battery_of_iphones": round(row["battery_filled_iphone"] / iphone_n * 100, 1),
            "has_box_known": round(row["has_box_known"] / total * 100, 1),
            "color_known": round(row["color_known"] / total * 100, 1),
            "district_known": round(row["district_known"] / total * 100, 1),
            "has_images": round(row["has_images"] / total * 100, 1),
            "has_body": round(row["has_body"] / total * 100, 1),
            "company_ad_true": round(row["company_ad_true"] / total * 100, 2),
        },
        "text_signals_on_recognized": {k: {"count": v, "pct": round(v / rec_n * 100, 1)} for k, v in text_counts.items()},
    }


def _extract_ad_condition_param(ad_params_json: Optional[str]) -> str:
    if not ad_params_json:
        return "unknown"
    try:
        params = json.loads(ad_params_json)
    except (ValueError, TypeError):
        return "unknown"
    if not isinstance(params, list):
        return "unknown"
    for p in params:
        if isinstance(p, dict) and p.get("p") in ("condition", "state"):
            val = str(p.get("vl") or p.get("v") or "").lower().strip()
            if "нов" in val:
                return "new"
            if "б/у" in val or "бу" in val:
                return "used"
            return val or "unknown"
    return "unknown"


def extract_features(row: Dict[str, Any]) -> Dict[str, float]:
    """Извлекает разреженный вектор признаков из объявления (строго на момент t0, без утечек)."""
    feats: Dict[str, float] = {"bias": 1.0}
    model = str(row.get("model") or "unknown")
    memory = int(row.get("memory") or 128)
    brand = "apple" if model.startswith("iPhone") else "android"
    mem_step = math.log2(max(32, memory) / 128.0)

    feats[f"brand:{brand}"] = 1.0
    feats[f"model:{model}"] = 1.0
    feats["mem_step"] = mem_step
    feats[f"brand_mem:{brand}"] = mem_step
    feats[f"model_mem:{model}_{memory}"] = 1.0

    bucket = condition_bucket_from_row(row) or "clean"
    is_def = 1.0 if bucket == "defective" else 0.0
    if is_def:
        feats["is_defective"] = 1.0
        feats[f"brand_def:{brand}"] = 1.0

    # Непрерывные признаки АКБ для iPhone
    bat = row.get("battery_health")
    if brand == "apple":
        if bat is not None:
            bat_val = max(50.0, min(100.0, float(bat)))
            feats["bat_known"] = 1.0
            feats["bat_centered"] = (bat_val - 85.0) / 10.0
            if bat_val < 82.0:
                feats["bat_low_hinge"] = (82.0 - bat_val) / 10.0
            if bat_val > 92.0:
                feats["bat_high_hinge"] = (bat_val - 92.0) / 10.0
        else:
            feats["bat_missing"] = 1.0

    # Комплект (троичный: 1=есть, 0=нет, None=не указано)
    has_box = row.get("has_box")
    if has_box == 1:
        feats["box_yes"] = 1.0
    elif has_box == 0:
        feats["box_no"] = 1.0

    # Цвет
    color = str(row.get("color") or "не указан").lower()
    if color != "не указан":
        feats["color_known"] = 1.0
        if _RE_DISCOUNT_COLOR.search(color):
            feats["color_discount"] = 1.0

    # Фото
    img_cnt = int(row.get("images_count") or 0)
    if img_cnt <= 0:
        feats["no_images"] = 1.0
    else:
        feats["images_log"] = math.log1p(min(img_cnt, 15)) / 2.5

    # Район
    district = str(row.get("district") or "").strip()
    if district and district != "Не указан":
        feats[f"district:{district}"] = 1.0

    # Параметр состояния Kufar
    cond_param = _extract_ad_condition_param(row.get("ad_parameters_json"))
    if cond_param == "new":
        feats["cond_param_new"] = 1.0

    # Гранулярные текстовые сигналы (наблюдаемые в момент публикации)
    txt = f"{row.get('subject') or ''} {row.get('body') or ''}".lower().replace("ё", "е")
    defect_text = strip_harmless_phrases(txt)
    for name, pattern in _DEFECT_TEXT_PATTERNS.items():
        if _has_regex_without_negation_stripped(defect_text, pattern):
            feats[name] = 1.0
    if _RE_URGENT.search(txt):
        feats["txt_urgent"] = 1.0
    if _RE_IDEAL.search(txt):
        feats["txt_ideal_stated"] = 1.0

    return feats


class HierarchicalQuantileModel:
    """Чисто-Python иерархическая квантильная регрессия на log(price_byn) для P25/P50/P75.

    Оптимизирует сглаженную функцию потерь pinball loss + L2-регуляризацию (Adam).
    Взаимодействия `model_mem` и `district` получают более сильную регуляризацию,
    чтобы редкие модификации (например, 256/512 ГБ с n < 5) плавно опирались на
    базовую цену модели + общий наклон по памяти.
    """

    def __init__(
        self,
        quantiles: Tuple[float, ...] = (0.25, 0.50, 0.75),
        l2_base: float = 1e-4,
        l2_interaction: float = 2e-3,
        l2_district: float = 5e-3,
        epochs: int = 85,
        lr: float = 0.045,
        huber_delta: float = 0.004,
    ) -> None:
        self.quantiles = quantiles
        self.l2_base = l2_base
        self.l2_interaction = l2_interaction
        self.l2_district = l2_district
        self.epochs = epochs
        self.lr = lr
        self.huber_delta = huber_delta
        self.weights: Dict[float, Dict[str, float]] = {}
        self.global_log_median: float = math.log(700.0)

    def _l2_for(self, feat_name: str) -> float:
        if feat_name == "bias":
            return 0.0
        if feat_name.startswith("model_mem:"):
            return self.l2_interaction
        if feat_name.startswith("district:"):
            return self.l2_district
        return self.l2_base

    def fit(self, rows: Sequence[Dict[str, Any]], target_key: str = "_target_price") -> "HierarchicalQuantileModel":
        if not rows:
            return self
        xs = [extract_features(r) for r in rows]
        ys = [math.log(max(1.0, float(r[target_key]))) for r in rows]
        self.global_log_median = statistics.median(ys)
        n = len(xs)

        all_feats = set()
        for x in xs:
            all_feats.update(x.keys())

        # Оценка базового смещения модели для ускорения сходимости
        model_logs: Dict[str, List[float]] = defaultdict(list)
        for r, y in zip(rows, ys):
            model_logs[f"model:{r['model']}"].append(y)

        for q in self.quantiles:
            w: Dict[str, float] = {f: 0.0 for f in all_feats}
            w["bias"] = self.global_log_median
            for mf, vals in model_logs.items():
                if mf in w:
                    w[mf] = statistics.median(vals) - self.global_log_median

            m_adam: Dict[str, float] = {f: 0.0 for f in all_feats}
            v_adam: Dict[str, float] = {f: 0.0 for f in all_feats}
            beta1, beta2, eps = 0.9, 0.999, 1e-8
            delta = self.huber_delta

            for epoch in range(1, self.epochs + 1):
                grads: Dict[str, float] = defaultdict(float)
                inv_n = 1.0 / n
                for x, y in zip(xs, ys):
                    pred = sum(w[k] * v for k, v in x.items())
                    err = y - pred  # residual: positive if underpredicting
                    # Производная сглаженной pinball loss по pred:
                    # Если err > delta -> -q; если err < -delta -> (1 - q)
                    if err > delta:
                        d_loss = -q
                    elif err < -delta:
                        d_loss = 1.0 - q
                    else:
                        # Линейная интерполяция между (1-q) при -delta и -q при +delta
                        d_loss = (0.5 - q) - 0.5 * (err / delta)
                    scale = d_loss * inv_n
                    for k, v in x.items():
                        grads[k] += scale * v

                lr_t = self.lr / (1.0 + 0.015 * epoch)
                b1_corr = 1.0 - beta1 ** epoch
                b2_corr = 1.0 - beta2 ** epoch

                for k in all_feats:
                    g = grads.get(k, 0.0) + self._l2_for(k) * w[k]
                    m_val = beta1 * m_adam[k] + (1.0 - beta1) * g
                    v_val = beta2 * v_adam[k] + (1.0 - beta2) * (g * g)
                    m_adam[k] = m_val
                    v_adam[k] = v_val
                    m_hat = m_val / b1_corr
                    v_hat = v_val / b2_corr
                    w[k] -= lr_t * m_hat / (math.sqrt(v_hat) + eps)

            self.weights[q] = w
        return self

    def predict_quantiles(self, row: Dict[str, Any]) -> Dict[str, float]:
        x = extract_features(row)
        preds = {}
        for q in self.quantiles:
            w = self.weights.get(q)
            if not w:
                log_p = self.global_log_median
            else:
                log_p = sum(w.get(k, 0.0) * v for k, v in x.items())
            preds[q] = math.exp(max(3.5, min(9.0, log_p)))
        # Гарантируем монотонность квантилей P25 <= P50 <= P75
        p25 = preds.get(0.25, preds[0.50])
        p50 = preds.get(0.50, p25)
        p75 = preds.get(0.75, p50)
        ordered = sorted((p25, p50, p75))
        return {
            "p25_byn": round(ordered[0], 1),
            "median_byn": round(ordered[1], 1),
            "p75_byn": round(ordered[2], 1),
        }

    def explain_median_impacts(self) -> Dict[str, float]:
        """Возвращает выученные маржинальные влияния признаков на медианную цену (в %)."""
        w = self.weights.get(0.50, {})
        keys = (
            "mem_step", "is_defective", "bat_centered", "bat_low_hinge", "bat_high_hinge",
            "bat_missing", "txt_bat_replaced", "box_yes", "box_no", "color_discount",
            "txt_heavy_cosmetic", "txt_light_cosmetic", "txt_screen_issue", "txt_camera_issue",
            "txt_speaker_issue", "txt_repair_mention", "txt_urgent", "txt_ideal_stated",
            "cond_param_new", "no_images",
        )
        return {k: round((math.exp(w[k]) - 1.0) * 100.0, 2) for k in keys if k in w}


# ================= КЛАСТЕРИЗАЦИЯ И ВРЕМЕННОЕ РАЗБИЕНИЕ БЕЗ УТЕЧЕК =================

def assign_phone_clusters(rows: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Связывает дубли/перевыставления одного телефона в кластеры внутри `(model, memory)`."""
    by_group: Dict[Tuple[str, int], List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_group[(str(r["model"]), int(r["memory"]))].append(_prepare_dedup_record(r))

    ad_to_cluster: Dict[str, str] = {}
    for (model, mem), group in by_group.items():
        group.sort(key=lambda r: (int(r.get("first_seen_ts") or 0), str(r["ad_id"])))
        clusters: List[List[Dict[str, Any]]] = []
        for rec in group:
            placed = False
            for cl in clusters:
                # Сравниваем с первым и последним представителем кластера
                if _rows_are_same_phone(rec, cl[0]) or (len(cl) > 1 and _rows_are_same_phone(rec, cl[-1])):
                    cl.append(rec)
                    placed = True
                    break
            if not placed:
                clusters.append([rec])
        for idx, cl in enumerate(clusters):
            cid = f"{model}_{mem}#{idx}"
            for rec in cl:
                ad_to_cluster[str(rec["ad_id"])] = cid
    return ad_to_cluster


def _priced_examples(rows: Sequence[Dict[str, Any]], price_key: str) -> List[Dict[str, Any]]:
    valid = []
    for r in rows:
        bucket = condition_bucket_from_row(r)
        if bucket is None:
            continue
        if is_commercial_listing(r):
            continue
        floor_p = get_model_sample_floor(str(r.get("model") or ""))
        target_p = float(r.get(price_key) or r.get("price_byn") or 0.0)
        if target_p < floor_p or target_p > DEFAULT_MAX_PRICE_BYN:
            continue
        rec = dict(r)
        rec["_condition_bucket"] = bucket
        rec["_target_price"] = target_p
        rec["_latest_price_byn"] = float(r.get("price_byn") or target_p)
        rec["price_byn"] = target_p
        valid.append(rec)
    return valid


def prepare_temporal_cluster_split(
    rows: Sequence[Dict[str, Any]],
    train_ratio: float = 0.70,
) -> Dict[str, Any]:
    """Строгое разбиение по времени (`t_test > T_split`) + исключение утечки кластеров."""
    valid = _priced_examples(rows, "first_price_byn")

    valid.sort(key=lambda r: (int(r.get("first_seen_ts") or 0), str(r["ad_id"])))
    if len(valid) < 20:
        return {"train": valid, "test": [], "split_ts": 0, "leaked_clusters_removed": 0, "train_dups_removed": 0, "test_dups_removed": 0}

    split_idx = int(len(valid) * train_ratio)
    split_ts = int(valid[split_idx]["first_seen_ts"])

    cluster_map = assign_phone_clusters(valid)
    raw_train = [r for r in valid if int(r["first_seen_ts"]) <= split_ts]
    raw_test = [r for r in valid if int(r["first_seen_ts"]) > split_ts]

    # В train оставляем по 1 представителю на кластер (последний до T_split)
    train_by_cl: Dict[str, Dict[str, Any]] = {}
    for r in raw_train:
        train_by_cl[cluster_map[str(r["ad_id"])]] = r
    train_dedup = list(train_by_cl.values())
    train_clusters = set(train_by_cl.keys())

    # В test исключаем все кластеры, встречавшиеся в train, и дедуплицируем сам test
    leaked_removed = 0
    test_by_cl: Dict[str, Dict[str, Any]] = {}
    for r in raw_test:
        cid = cluster_map[str(r["ad_id"])]
        if cid in train_clusters:
            leaked_removed += 1
            continue
        if cid not in test_by_cl:
            test_by_cl[cid] = r
    test_dedup = list(test_by_cl.values())

    return {
        "train": train_dedup,
        "test": test_dedup,
        "split_ts": split_ts,
        "raw_valid_count": len(valid),
        "train_dups_removed": len(raw_train) - len(train_dedup),
        "leaked_clusters_removed": leaked_removed,
        "test_dups_removed": len(raw_test) - leaked_removed - len(test_dedup),
    }


class RecentAskingPriceModel:
    """Обучается на известных ценах объявлений из последних 45 дней."""

    def __init__(self, examples: List[Dict[str, Any]]):
        self._model = HierarchicalQuantileModel().fit(examples)
        self._counts = Counter(row["model"] for row in examples)
        self._training_ids = {row["ad_id"] for row in examples}
        self.sample_size = len(examples)

    @classmethod
    def fit_from_db(cls, conn: sqlite3.Connection, now: int) -> Optional[RecentAskingPriceModel]:
        rows = conn.execute(
            """SELECT ad_id, subject, body, price_byn, company_ad, images_count,
                      district, ad_parameters_json, account_parameters_json, model, memory,
                      battery_health, color, has_box, has_defects, status, ban_reason, first_seen_ts
               FROM ml_ads
               WHERE region = ? AND model IS NOT NULL AND memory IS NOT NULL
                 AND is_assumed_mem = 0 AND status IN ('active', 'unavailable')
                 AND ban_reason IS NULL AND first_seen_ts >= ? AND last_seen_ts < ?
               ORDER BY last_seen_ts DESC, ad_id LIMIT 6000""",
            (MINSK_REGION, now - 45 * 86400, now),
        ).fetchall()
        valid = _priced_examples([dict(row) for row in rows], "price_byn")
        # В запросе более свежая запись идёт первой. Берём одну на устройство.
        clusters = assign_phone_clusters(valid)
        unique = {}
        for row in valid:
            unique.setdefault(clusters[row["ad_id"]], row)
        if len(unique) < 100:
            return None
        model = cls(list(unique.values()))
        model._training_ids = set(clusters)
        return model

    def predict(self, row: Dict[str, Any]) -> Optional[Dict[str, float]]:
        if (
            row.get("region") != MINSK_REGION or not row.get("memory") or row.get("is_assumed_mem")
            or self._counts[row.get("model")] < 10 or row.get("ad_id") in self._training_ids
            or condition_bucket_from_row(row) is None or is_commercial_listing(row)
        ):
            return None
        return self._model.predict_quantiles(row)


# ================= БАЗОВЫЕ МОДЕЛИ ДЛЯ ЧЕСТНОГО СРАВНЕНИЯ =================

def _legacy_showcase_from_train(train_rows: Sequence[Dict[str, Any]]) -> Dict[Tuple[str, int], Tuple[float, int]]:
    """Воспроизводит витринную оценку sniper.py (5%/35% усечение) на обучающей выборке."""
    by_key: Dict[Tuple[str, int], List[float]] = defaultdict(list)
    for r in train_rows:
        # В старой формуле брались объявления без явных дефектов в заголовке
        if r["_condition_bucket"] == "clean":
            by_key[(str(r["model"]), int(r["memory"]))].append(float(r["_target_price"]))

    showcase: Dict[Tuple[str, int], Tuple[float, int]] = {}
    for key, prices in by_key.items():
        n = len(prices)
        if n < 3:
            continue
        ps = sorted(prices)
        if n >= 7:
            cut_lo = max(1, int(n * 0.05))
            cut_hi = max(1, int(n * 0.35))
            core = ps[cut_lo: n - cut_hi] or ps
        else:
            core = ps
        showcase[key] = (round(statistics.median(core), 1), n)
    return showcase


def _legacy_predict(row: Dict[str, Any], showcase: Dict[Tuple[str, int], Tuple[float, int]]) -> Optional[float]:
    model = str(row["model"])
    mem = int(row["memory"])
    base_entry = showcase.get((model, mem))
    if base_entry is None:
        # Корреляция памяти ±8% на шаг от 128 ГБ (как в sniper.py)
        ref = showcase.get((model, 128)) or showcase.get((model, 256)) or showcase.get((model, 64))
        if ref is None:
            return None
        ref_mem = 128 if (model, 128) in showcase else (256 if (model, 256) in showcase else 64)
        step = round(math.log2(mem / ref_mem))
        base = ref[0] * (1.0 + 0.08 * step)
    else:
        base = base_entry[0]

    mult = 1.0
    txt = f"{row.get('subject') or ''} {row.get('body') or ''}".lower().replace("ё", "е")
    is_apple = model.startswith("iPhone")
    bat = row.get("battery_health")

    if _RE_BAT_REPLACED.search(txt):
        mult -= 0.07
    elif is_apple and bat is not None:
        if bat < 75:
            mult -= 0.16
        elif bat < 80:
            mult -= 0.11
        elif bat < 85:
            mult -= 0.05

    if _RE_HEAVY_COSMETIC.search(txt):
        mult -= 0.10
    elif _RE_LIGHT_COSMETIC.search(txt):
        mult -= 0.03

    # В старой формуле has_box = (box_state != 0), т.е. штраф только при явном 0
    if row.get("has_box") == 0:
        mult -= 0.04
    if _RE_DISCOUNT_COLOR.search(str(row.get("color") or "").lower()):
        mult -= 0.03

    mult = max(0.72, mult)
    return round(base * mult, 1)


def _stratified_lookup_from_train(train_rows: Sequence[Dict[str, Any]]) -> Dict[Tuple[str, int, str], Dict[str, Any]]:
    by_key: Dict[Tuple[str, int, str], List[float]] = defaultdict(list)
    for r in train_rows:
        by_key[(str(r["model"]), int(r["memory"]), str(r["_condition_bucket"]))].append(float(r["_target_price"]))

    table: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
    for key, prices in by_key.items():
        n = len(prices)
        if n < 5:
            table[key] = {"status": "insufficient_data", "n": n, "median": None, "p25": None, "p75": None}
        else:
            ps = sorted(prices)
            table[key] = {
                "status": "ok" if n >= 8 else "low_sample",
                "n": n,
                "median": round(_percentile(ps, 0.50), 1),
                "p25": round(_percentile(ps, 0.25), 1),
                "p75": round(_percentile(ps, 0.75), 1),
            }
    return table


def compute_eval_metrics(records: Sequence[Dict[str, Any]], pred_key: str, p25_key: Optional[str] = None, p75_key: Optional[str] = None) -> Dict[str, Any]:
    total = len(records)
    covered = [r for r in records if r.get(pred_key) is not None]
    n = len(covered)
    if n == 0:
        return {
            "total": total, "covered": 0, "coverage_pct": 0.0,
            "mdae_byn": None, "mae_byn": None, "mdape_pct": None,
            "overest_gt15_pct": None, "overest_gt80_pct": None,
            "p25_p75_coverage_pct": None,
        }
    abs_errs = [abs(r[pred_key] - r["actual"]) for r in covered]
    pct_errs = [abs(r[pred_key] - r["actual"]) / r["actual"] * 100.0 for r in covered]
    over15 = sum(1 for r in covered if (r[pred_key] - r["actual"]) / r["actual"] > 0.15)
    over80 = sum(1 for r in covered if (r[pred_key] - r["actual"]) > 80.0)

    range_cov = None
    if p25_key and p75_key:
        r_rows = [r for r in covered if r.get(p25_key) is not None and r.get(p75_key) is not None]
        if r_rows:
            hits = sum(1 for r in r_rows if r[p25_key] <= r["actual"] <= r[p75_key])
            range_cov = round(hits / len(r_rows) * 100.0, 1)

    return {
        "total": total,
        "covered": n,
        "coverage_pct": round(n / total * 100.0, 1) if total else 0.0,
        "mdae_byn": round(statistics.median(abs_errs), 1),
        "mae_byn": round(statistics.mean(abs_errs), 1),
        "mdape_pct": round(statistics.median(pct_errs), 1),
        "overest_gt15_pct": round(over15 / n * 100.0, 1),
        "overest_gt80_pct": round(over80 / n * 100.0, 1),
        "p25_p75_coverage_pct": range_cov,
    }


def run_research(db_path: str, train_ratio: float = 0.70) -> Dict[str, Any]:
    """Запускает полный аудит признаков и офлайн-прототип ML на read-only БД."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        env_info = check_environment_packages()
        completeness = audit_feature_completeness(conn)
        rows = [
            dict(r)
            for r in conn.execute("""
                SELECT ad_id, subject, body, price_byn, first_price_byn, company_ad,
                       images_count, region, district, ad_parameters_json, account_parameters_json,
                       model, memory, is_assumed_mem, battery_health, color, has_box,
                       has_defects, status, ban_reason, list_time_ts, first_seen_ts, last_seen_ts,
                       price_drops_count
                FROM ml_ads
                WHERE region = ? AND model IS NOT NULL AND memory IS NOT NULL
                  AND COALESCE(is_assumed_mem, 1) = 0
            """, (MINSK_REGION,)).fetchall()
        ]
    finally:
        conn.close()

    split = prepare_temporal_cluster_split(rows, train_ratio=train_ratio)
    train_rows = split["train"]
    test_rows = split["test"]

    legacy_showcase = _legacy_showcase_from_train(train_rows)
    strat_table = _stratified_lookup_from_train(train_rows)
    ml_model = HierarchicalQuantileModel().fit(train_rows)

    eval_records: List[Dict[str, Any]] = []
    for r in test_rows:
        key_strat = (str(r["model"]), int(r["memory"]), str(r["_condition_bucket"]))
        st = strat_table.get(key_strat, {"status": "insufficient_data", "n": 0, "median": None, "p25": None, "p75": None})
        ml_pred = ml_model.predict_quantiles(r)
        leg_pred = _legacy_predict(r, legacy_showcase)

        # Отдельно фиксируем, было ли позже снижение цены продавца (НЕ используется как признак!)
        later_drop_price = None
        latest_p = r.get("_latest_price_byn")
        if latest_p and r.get("first_price_byn") and (float(r["first_price_byn"]) - float(latest_p)) >= 5.0:
            later_drop_price = float(latest_p)

        eval_records.append({
            "ad_id": str(r["ad_id"]),
            "model": str(r["model"]),
            "memory": int(r["memory"]),
            "bucket": str(r["_condition_bucket"]),
            "strat_n": int(st["n"]),
            "actual": float(r["_target_price"]),
            "later_drop_price": later_drop_price,
            "legacy_pred": leg_pred,
            "strat_pred": st["median"],
            "strat_p25": st["p25"],
            "strat_p75": st["p75"],
            "ml_pred": ml_pred["median_byn"],
            "ml_p25": ml_pred["p25_byn"],
            "ml_p75": ml_pred["p75_byn"],
        })

    def _compare_slice(sub: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        return {
            "legacy": compute_eval_metrics(sub, "legacy_pred"),
            "stratified_v404": compute_eval_metrics(sub, "strat_pred", "strat_p25", "strat_p75"),
            "ml_quantile_proto": compute_eval_metrics(sub, "ml_pred", "ml_p25", "ml_p75"),
        }

    clean_recs = [r for r in eval_records if r["bucket"] == "clean"]
    def_recs = [r for r in eval_records if r["bucket"] == "defective"]
    rare_recs = [r for r in eval_records if r["strat_n"] < 5]
    common_recs = [r for r in eval_records if r["strat_n"] >= 5]

    by_generation: Dict[str, Any] = {}
    for gen in ("iPhone 11", "iPhone 12", "iPhone 13", "iPhone 14", "iPhone 15", "iPhone 16"):
        sub = [r for r in eval_records if r["model"].startswith(gen)]
        if sub:
            by_generation[gen] = _compare_slice(sub)

    # Вторичная проверка на подвыборке лотов с последующим снижением цены продавца
    dropped_recs = [
        dict(r, actual=r["later_drop_price"])
        for r in eval_records if r["later_drop_price"] is not None
    ]

    return {
        "disclaimer": "All error metrics measure ASKING PRICES on Kufar, NOT confirmed transaction prices (confirmed_sales=0).",
        "environment_packages": env_info,
        "feature_completeness": completeness,
        "split_summary": {
            "raw_valid_minsk_rows": split["raw_valid_count"],
            "split_ts": split["split_ts"],
            "train_unique_clusters": len(train_rows),
            "test_unique_clusters": len(test_rows),
            "train_dups_removed": split["train_dups_removed"],
            "leaked_clusters_removed_from_test": split["leaked_clusters_removed"],
            "test_dups_removed": split["test_dups_removed"],
        },
        "overall": _compare_slice(eval_records),
        "by_condition_bucket": {
            "clean": _compare_slice(clean_recs),
            "defective": _compare_slice(def_recs),
        },
        "by_sample_regime": {
            "common_groups_n_ge_5": _compare_slice(common_recs),
            "rare_groups_n_lt_5": _compare_slice(rare_recs),
        },
        "by_iphone_generation": by_generation,
        "secondary_dropped_asking_price_subset": {
            "note": "Последняя сниженная цена объявления продавца (НЕ подтверждённая цена сделки).",
            "metrics": _compare_slice(dropped_recs),
        },
        "ml_learned_marginal_impacts_pct": ml_model.explain_median_impacts(),
    }


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Offline ML asking-price research prototype")
    parser.add_argument("--db", default=os.getenv("DB_FILE", "sniper.db"))
    parser.add_argument("--train-ratio", type=float, default=0.70)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    result = run_research(args.db, train_ratio=args.train_ratio)
    out_text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(out_text, encoding="utf-8")
        print(f"Saved report to {args.out}")
    else:
        print(out_text)


if __name__ == "__main__":
    _cli()
