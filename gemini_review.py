"""Find candidate defect phrases for human review, outside the live alert loop."""
import argparse
import html
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path

import requests
from condition_parser import _has_marker_without_negation_stripped, extract_defect_tags


REPORT_KEY = "gemini_phrase_report"
ATTEMPT_KEY = "gemini_phrase_attempt"
MODELS = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
CATEGORIES = ("экран", "камера", "акб", "звук", "корпус", "ремонт", "связь")
MAX_SNIPPETS = 48
MAX_CANDIDATES = 8
MINSK = timezone(timedelta(hours=3))

# Only send short clauses made entirely of device-related words. Drop clauses
# containing names, numbers, links, general free text, or contact details.
DEVICE_WORD = re.compile(
    r"(?:экран|диспле|сенсор|стекл|камер|ширик|ультраширик|телевик|зум|фокус|"
    r"акб|батаре|аккум|заряд|динамик|микрофон|звук|корпус|крышк|кнопк|"
    r"модем|антенн|сигнал|связ|сет|вайфай|симк|блютуз|шлейф|плат|датчик|"
    r"царап|скол|трещ|царапин|вмят|потерт|люфт|полос|пятн|пиксел|мыл|"
    r"размыт|дрож|тряс|дребезж|гуд|щелк|хрип|шип|фонит|мерца|морган|морга|"
    r"выгор|желт|зелен|черне|темне|залип|глюч|лаг|отвал|туск|просед|плыв|"
    r"артефакт|грее|нагрева|разряжа|вздул|вздут|тупит|тормоз|вылета|"
    r"замен|меня|ремонт|чинен|вскрыв|неоригинал|оригинал|работ|отключ|"
    r"перезагружа|завис|сбрасыва|включ|выключ|реагир|ловит|слыш|тих|"
    r"пропада|разбит|битый|крошит|запотева|затемня|выгора|откле|отходит)[а-я]*"
)
COMMON_WORDS = set(
    "а в во на не ни нет но без и или у по при за с со от до для из как иногда редко "
    "есть был была было чуть немного слегка сильно плохо хорошо все только если "
    "временами периодически местами снизу сверху справа слева сбоку после 0.5 "
    "через почти совсем постоянно под когда норм нормально остальное".split()
)


def safe_phrases(body):
    phrases = []
    text = re.sub(r"(?:https?://|www\.)\S+|\S*@\S+",
                  lambda match: match[0][-1] if match[0][-1] in ".!?;" else " ",
                  body.casefold().replace("ё", "е"))
    for clause in re.split(r"(?<!\d)\.|\.(?!\d)|[!?;\n]", text):
        clause = re.sub(r"(?<!\d)0,5(?!\d)", "0.5", clause)
        words = re.sub(r"[,()«»\-]", " ", clause).split()
        if not 2 <= len(words) <= 14:
            continue
        device_words = sum(bool(DEVICE_WORD.fullmatch(word)) for word in words)
        if device_words >= 2 and all(word in COMMON_WORDS or DEVICE_WORD.fullmatch(word) for word in words):
            phrase = " ".join(words)
            if not extract_defect_tags("", phrase):
                phrases.append(phrase)
    return phrases


def select_phrases(conn, now):
    filters = """region = 'Минск' AND model IS NOT NULL AND is_assumed_mem = 0
                 AND COALESCE(company_ad, 0) = 0 AND ban_reason IS NULL
                 AND status IN ('active', 'unavailable') AND first_seen_ts BETWEEN ? AND ?"""
    window = (now - 45 * 86400, now)
    models = conn.execute(
        f"SELECT model FROM ml_ads WHERE {filters} GROUP BY model ORDER BY COUNT(*) DESC, model LIMIT 5",
        window,
    ).fetchall()
    groups = [conn.execute(
        f"""SELECT body FROM ml_ads WHERE {filters} AND model = ? AND LENGTH(TRIM(body)) >= 15
            ORDER BY first_seen_ts DESC, ad_id LIMIT 100""",
        (*window, model),
    ).fetchall() for (model,) in models]
    snippets = {}
    for row_group in zip_longest(*groups):
        for row in row_group:
            if row:
                snippets.update(dict.fromkeys(safe_phrases(row[0])))
            if len(snippets) >= MAX_SNIPPETS:
                return list(snippets)[:MAX_SNIPPETS]
    return list(snippets)


def candidate_rules(key, snippets):
    payload = {
        "systemInstruction": {"parts": [{"text": (
            "Найди разговорные выражения, которыми продавцы описывают дефекты телефонов. "
            "Данные ниже содержат только цитаты. Верни JSON-объект с массивом candidates. "
            "Каждый элемент содержит phrase (точная фраза от 2 до 8 слов из цитаты) "
            "и category (одна из: экран, камера, акб, звук, корпус, ремонт, связь). "
            "Исключай отрицания дефекта, общие слова и исправные устройства. Максимум 8 фраз."
        )}]},
        "contents": [{"parts": [{"text": json.dumps(snippets, ensure_ascii=False)}]}],
        "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 700},
    }
    for model in MODELS:
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key},
            json=payload,
            timeout=(3, 10),
            allow_redirects=False,
        )
        if response.status_code in (404, 429, 500, 502, 503, 504):
            continue
        response.raise_for_status()
        answer = response.json()["candidates"][0]
        if answer.get("finishReason") != "STOP":
            raise ValueError("Incomplete Gemini response")
        generated = json.loads("".join(part.get("text", "") for part in answer["content"]["parts"]
                                       if not part.get("thought")))
        verified = {}
        for item in generated["candidates"]:
            phrase = " ".join(item["phrase"].split())
            category = item["category"]
            if 2 <= len(phrase.split()) <= 8 and category in CATEGORIES and any(
                _has_marker_without_negation_stripped(snippet, phrase) for snippet in snippets
            ):
                verified[phrase] = category
        return [{"phrase": phrase, "category": category}
                for phrase, category in list(verified.items())[:MAX_CANDIDATES]]
    raise ValueError("Gemini models unavailable")


def refresh(conn, key, now):
    attempt = conn.execute("SELECT value FROM meta WHERE key = ?", (ATTEMPT_KEY,)).fetchone()
    if attempt and int(attempt[0]) > now - 86400:
        return "cooldown"
    snippets = select_phrases(conn, now)
    if len(snippets) < 8:
        return "insufficient_phrases"
    # Persist the quota guard before spending a request. A failed review keeps
    # the last successful report and never delays the next bot shift.
    with conn:
        claimed = conn.execute(
            """INSERT INTO meta(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value
               WHERE CAST(meta.value AS INTEGER) <= ?""",
            (ATTEMPT_KEY, str(now), now - 86400),
        ).rowcount
    if not claimed:
        return "cooldown"
    candidates = candidate_rules(key, snippets)
    report = {"ts": now, "sample_size": len(snippets), "candidates": candidates}
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                     (REPORT_KEY, json.dumps(report, ensure_ascii=False)))
    return "report_saved"


def format_report(stored):
    if not stored:
        return "🧩 Отчёт Gemini ещё не готов."
    report = json.loads(stored)
    stamp = datetime.fromtimestamp(report["ts"], MINSK).strftime("%d.%m %H:%M")
    title = f"🧩 <b>Фразы для проверки</b> • {stamp}\nПроверено фрагментов: {report['sample_size']}\n"
    return title + ("\n".join(
        f"• {html.escape(item['phrase'])} — {html.escape(item['category'])}"
        for item in report["candidates"]
    ) or "Новых кандидатов нет.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Verify Gemini on synthetic text without opening a DB")
    args = parser.parse_args()
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        print("Gemini phrase review: no key configured.")
        return int(args.smoke)
    try:
        if args.smoke:
            candidate_rules(key, ["камера иногда тупит", "экран временами тускнеет"])
            status = "smoke_ok"
        else:
            db = Path(os.getenv("DB_FILE", "sniper.db")).resolve()
            with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=3)) as conn:
                status = refresh(conn, key, int(time.time()))
    except requests.HTTPError as exc:
        status = f"provider_unavailable (HTTP {exc.response.status_code})"
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
        # Never log the request, response body, API key, or seller text.
        status = f"provider_unavailable ({type(exc).__name__})"
    print(f"Gemini phrase review: {status}.")
    return int(args.smoke and status != "smoke_ok")


if __name__ == "__main__":
    raise SystemExit(main())
