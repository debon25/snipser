import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import price_estimator as pe
import ml_price_research as mlr


def _create_test_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE ml_ads (
            ad_id TEXT PRIMARY KEY,
            account_id TEXT,
            subject TEXT,
            body TEXT,
            price_byn REAL,
            first_price_byn REAL,
            company_ad INTEGER DEFAULT 0,
            images_count INTEGER DEFAULT 3,
            region TEXT DEFAULT 'Минск',
            district TEXT DEFAULT 'Центральный',
            ad_parameters_json TEXT DEFAULT '[]',
            account_parameters_json TEXT DEFAULT '[]',
            model TEXT,
            memory INTEGER,
            is_assumed_mem INTEGER DEFAULT 0,
            battery_health INTEGER,
            color TEXT DEFAULT 'черный',
            has_box INTEGER,
            has_defects INTEGER DEFAULT 0,
            status TEXT DEFAULT 'active',
            ban_reason TEXT,
            list_time_ts INTEGER,
            first_seen_ts INTEGER,
            last_seen_ts INTEGER,
            unavailable_detected_ts INTEGER,
            confirmed_sale_price REAL,
            confirmed_sale_ts INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ad_id TEXT NOT NULL,
            price_byn REAL NOT NULL,
            ts INTEGER NOT NULL,
            source TEXT DEFAULT 'feed'
        )
    """)
    return conn


def _insert_ad(
    conn: sqlite3.Connection,
    ad_id: str,
    *,
    model: str = "iPhone 13",
    memory: int = 128,
    price_byn: float = 650.0,
    first_price_byn: float | None = None,
    has_defects: int = 0,
    is_assumed_mem: int = 0,
    battery_health: int | None = 87,
    has_box: int | None = 1,
    color: str = "черный",
    region: str = "Минск",
    district: str = "Центральный",
    status: str = "active",
    ban_reason: str | None = None,
    company_ad: int = 0,
    seller_name: str = "",
    subject: str = "iPhone 13 128GB",
    body: str = "Отличное состояние, все работает",
    list_time_ts: int = 1_700_000_000,
    first_seen_ts: int = 1_700_000_000,
    last_seen_ts: int = 1_700_050_000,
    unavailable_detected_ts: int | None = None,
) -> None:
    acc_json = json.dumps([{"p": "name", "v": seller_name or f"Продавец_{ad_id}"}], ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO ml_ads (
            ad_id, account_id, subject, body, price_byn, first_price_byn, company_ad,
            region, district, account_parameters_json, model, memory, is_assumed_mem,
            battery_health, color, has_box, has_defects, status, ban_reason,
            list_time_ts, first_seen_ts, last_seen_ts, unavailable_detected_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ad_id, f"salted_{ad_id}", subject, body, price_byn,
            first_price_byn if first_price_byn is not None else price_byn,
            company_ad, region, district, acc_json, model, memory, is_assumed_mem,
            battery_health, color, has_box, has_defects, status, ban_reason,
            list_time_ts, first_seen_ts, last_seen_ts, unavailable_detected_ts,
        ),
    )


_DISTINCT_BODIES = [
    "Покупал в А1 год назад, всегда под стеклом, полный родной комплект, чек сохранился.",
    "Продаю свой смартфон после перехода на новую модель, не вскрывался, любые проверки при встрече.",
    "Бережная эксплуатация в чехле, экран чистый, камеры снимают отлично, возможна встреча в центре.",
    "Пользовалась девушка, аккуратный корпус, в комплекте оригинальный кабель и два чехла.",
    "Привезён из Европы, сим плюс есим, всё работает исправно, обмен не предлагать.",
    "Один владелец с момента покупки, не падал и не тонул, отвязан от аккаунта перед продажей.",
    "Хороший рабочий аппарат, заряд держит уверенно до вечера, осмотр на станции метро Немига.",
    "Продажа в связи с покупкой более свежего устройства, динамики громкие, связь стабильная.",
]


class TestPriceEstimatorV404(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _create_test_db()
        self.now = 1_700_100_000

    def tearDown(self) -> None:
        self.conn.close()

    def test_clean_vs_defective_separation_and_filters(self) -> None:
        # 8 чистых свежих аналогов Минска (цены 600..670)
        for i, price in enumerate([600, 610, 620, 630, 640, 650, 660, 670], start=1):
            _insert_ad(
                self.conn, f"clean_{i}", price_byn=price, has_defects=0,
                battery_health=88, list_time_ts=self.now - 3600 * i, last_seen_ts=self.now - 600,
                body=_DISTINCT_BODIES[i - 1],
            )
        # 5 дефектных аналогов (цены 400..480)
        for i, price in enumerate([400, 420, 440, 460, 480], start=1):
            _insert_ad(
                self.conn, f"def_{i}", price_byn=price, has_defects=1,
                battery_health=76, list_time_ts=self.now - 3600 * i, last_seen_ts=self.now - 600,
                body=f"{_DISTINCT_BODIES[i - 1]} Из нюансов: АКБ 76% и скол на углу.",
            )
        # Мусор, который ДОЛЖЕН быть отфильтрован:
        _insert_ad(self.conn, "other_region", price_byn=500, region="Брестская обл.", last_seen_ts=self.now - 100)
        _insert_ad(self.conn, "assumed_mem", price_byn=500, is_assumed_mem=1, last_seen_ts=self.now - 100)
        _insert_ad(self.conn, "too_cheap_scam", price_byn=150, last_seen_ts=self.now - 100)  # ниже floor 300
        _insert_ad(self.conn, "banned_ad", price_byn=500, status="banned", ban_reason="разбит", last_seen_ts=self.now - 100)
        _insert_ad(self.conn, "shop_ad", price_byn=950, company_ad=1, last_seen_ts=self.now - 100)
        _insert_ad(self.conn, "stale_ad", price_byn=900, last_seen_ts=self.now - 10 * 86400)

        clean_est = pe.estimate_market_price(
            self.conn, "iPhone 13", 128, condition_bucket="clean", battery_health=88, as_of_ts=self.now
        )
        self.assertEqual(clean_est["status"], "ok")
        self.assertEqual(clean_est["sample_size"], 8)
        self.assertEqual(clean_est["median_byn"], 635.0)
        self.assertEqual(clean_est["p25_byn"], 617.5)
        self.assertEqual(clean_est["p75_byn"], 652.5)
        self.assertIsNotNone(clean_est["battery_subbucket_estimate"])
        self.assertEqual(clean_est["battery_subbucket_estimate"]["battery_bucket"], "ge_85")

        def_est = pe.estimate_market_price(
            self.conn, "iPhone 13", 128, condition_bucket="defective", as_of_ts=self.now
        )
        self.assertEqual(def_est["status"], "low_sample")
        self.assertEqual(def_est["sample_size"], 5)
        self.assertEqual(def_est["median_byn"], 440.0)
        self.assertLess(def_est["median_byn"], clean_est["median_byn"])

    def test_reseller_duplicates_collapsed_and_target_excluded(self) -> None:
        # 5 уникальных частников по 600..640 BYN
        for i, price in enumerate([600, 610, 620, 630, 640], start=1):
            _insert_ad(
                self.conn, f"priv_{i}", price_byn=price, seller_name=f"Частник_{i}",
                body=_DISTINCT_BODIES[i - 1],
                last_seen_ts=self.now - 1000,
            )
        # 1 перекуп «Арсений» выложил 5 копий одного телефона по 950 BYN (с разными salted account_id)
        for j in range(1, 6):
            _insert_ad(
                self.conn, f"reseller_{j}", price_byn=950, seller_name="Арсений",
                battery_health=89, subject="iPhone 13 128gb АКБ 89%",
                body="Продаю айфон 13 128 гб в отличном состоянии, акб 89%, полный комплект",
                last_seen_ts=self.now - 500 + j,
            )
        # Сам оцениваемый лот + его же перевыставление
        _insert_ad(
            self.conn, "target_1", price_byn=550, seller_name="Виталий",
            battery_health=86, subject="iPhone 13 128gb черный",
            body="Свой iPhone 13 128gb, акб 86%, есть коробка и кабель, носился в чехле",
            last_seen_ts=self.now - 100,
        )
        _insert_ad(
            self.conn, "target_relist", price_byn=560, seller_name="Виталий",
            battery_health=86, subject="iPhone 13 128gb черный",
            body="Свой iPhone 13 128gb, акб 86%, есть коробка и кабель, носился в чехле",
            last_seen_ts=self.now - 200,
        )

        target_row = {
            "ad_id": "target_1",
            "seller_name": "Виталий",
            "battery_health": 86,
            "price_byn": 550,
            "subject": "iPhone 13 128gb черный",
            "body": "Свой iPhone 13 128gb, акб 86%, есть коробка и кабель, носился в чехле",
        }
        est = pe.estimate_market_price(
            self.conn, "iPhone 13", 128, condition_bucket="clean",
            target_ad_id="target_1", target_ad=target_row, as_of_ts=self.now,
        )
        # 5 частников + 1 схлопнутый перекуп = 6 уникальных (target_1 и target_relist исключены)
        self.assertEqual(est["sample_size"], 6)
        self.assertNotIn("target_1", est["comparable_ad_ids"])
        self.assertNotIn("target_relist", est["comparable_ad_ids"])
        # Медиана должна быть 625 (а не сдвинутой к 950 из-за 5 копий перекупа!)
        self.assertEqual(est["median_byn"], 625.0)
        self.assertGreaterEqual(est["dedup_removed_count"], 6)

    def test_insufficient_data_and_strict_disclaimer_in_formatting(self) -> None:
        for i in range(1, 5):  # только 4 аналога (<5)
            _insert_ad(
                self.conn, f"rare_{i}", model="Samsung S22", memory=256,
                price_byn=500 + 20 * i, last_seen_ts=self.now - 100,
                body=_DISTINCT_BODIES[i - 1],
            )
        est = pe.estimate_market_price(self.conn, "Samsung S22", 256, as_of_ts=self.now)
        self.assertEqual(est["status"], "insufficient_data")
        self.assertEqual(est["sample_size"], 4)
        self.assertIsNone(est["median_byn"])
        self.assertIsNone(est["p25_byn"])
        self.assertIsNone(est["p75_byn"])

        tg_text = pe.format_telegram_shadow_block(est)
        self.assertIn("мало данных", tg_text.lower())
        self.assertIn("разброс цен объявлений (P25–P75), не прогноз цены сделки", tg_text)

        # Добавим 5-й аналог -> low_sample + строгая подпись с заглавными P25–P75
        _insert_ad(
            self.conn, "rare_5", model="Samsung S22", memory=256,
            price_byn=620, last_seen_ts=self.now - 100,
            body=_DISTINCT_BODIES[4],
        )
        est5 = pe.estimate_market_price(self.conn, "Samsung S22", 256, as_of_ts=self.now)
        self.assertEqual(est5["status"], "low_sample")
        self.assertEqual(est5["sample_size"], 5)
        tg_text5 = pe.format_telegram_shadow_block(est5)
        self.assertIn("Разброс цен объявлений (P25–P75), не прогноз цены сделки", tg_text5)
        rep_text5 = pe.format_report_summary(est5)
        self.assertIn("разброс цен объявлений (P25–P75), не прогноз цены сделки", rep_text5)

    def test_prediction_log_lifecycle_and_404_protection(self) -> None:
        for i in range(1, 9):
            _insert_ad(
                self.conn, f"c_{i}", price_byn=600 + 10 * i,
                last_seen_ts=self.now - 100,
                body=_DISTINCT_BODIES[i - 1],
            )
        est = pe.estimate_market_price(self.conn, "iPhone 13", 128, as_of_ts=self.now)
        pred_id = pe.log_prediction(
            self.conn,
            ad_id="lot_777",
            asking_price_byn=590.0,
            model="iPhone 13",
            memory=128,
            is_assumed_mem=False,
            condition_grade="used_stated_ok",
            battery_health=88,
            has_box=1,
            defect_tags=[],
            new_estimate=est,
            legacy_showcase_byn=680.0,
            legacy_adjusted_byn=680.0,
            legacy_sample_size=20,
            ml_experimental_byn=640.0,
            predicted_ts=self.now,
        )
        self.assertGreater(pred_id, 0)

        # Попытка записать 404/исчезновение как подтверждённую сделку ОБЯЗАНА отклоняться
        with self.assertRaises(ValueError):
            pe.record_confirmed_sale(self.conn, "lot_777", 590.0, note="http_404 graveyard")
        with self.assertRaises(ValueError):
            pe.record_confirmed_sale(self.conn, "lot_777", 0.0, note="manual_deal")

        # Ручная запись подтверждённой реальной сделки
        updated = pe.record_confirmed_sale(
            self.conn, "lot_777", 570.0, sale_ts=self.now + 7200, note="Куплен лично после осмотра"
        )
        self.assertEqual(updated, 1)

        rec = pe.export_prediction_reconciliation(self.conn, only_confirmed=True)
        self.assertEqual(rec["confirmed_sales_count"], 1)
        self.assertEqual(rec["new_vs_confirmed"]["count"], 1)
        self.assertEqual(rec["legacy_vs_confirmed"]["count"], 1)
        self.assertEqual(rec["ml_experimental_vs_confirmed"]["count"], 1)
        csv_text = pe.reconciliation_rows_to_csv(rec["rows"])
        self.assertIn("lot_777", csv_text)
        self.assertIn("570.0", csv_text)

    def test_historical_mode_prevents_future_leakage(self) -> None:
        t0 = 1_700_000_000
        # 5 объявлений, существовавших ДО t0 по цене 700, но ПОСЛЕ t0 снизившихся до 500
        for i in range(1, 6):
            ad_id = f"past_{i}"
            _insert_ad(
                self.conn, ad_id, price_byn=500.0, first_price_byn=700.0,
                first_seen_ts=t0 - 10000, last_seen_ts=t0 + 10000,
                body=_DISTINCT_BODIES[i - 1],
            )
            self.conn.execute("INSERT INTO price_history (ad_id, price_byn, ts, source) VALUES (?, 700.0, ?, 'feed')", (ad_id, t0 - 10000))
            self.conn.execute("INSERT INTO price_history (ad_id, price_byn, ts, source) VALUES (?, 500.0, ?, 'item_drop')", (ad_id, t0 + 5000))

        # 5 объявлений, появившихся строго ПОСЛЕ t0 по 400 BYN (не должны попасть!)
        for i in range(1, 6):
            _insert_ad(
                self.conn, f"future_{i}", price_byn=400.0, first_price_byn=400.0,
                first_seen_ts=t0 + 1000, last_seen_ts=t0 + 2000,
                body=f"Будущее объявление {i}, не существовало на момент t0",
            )

        est = pe.estimate_market_price(
            self.conn, "iPhone 13", 128, as_of_ts=t0, historical_mode=True
        )
        self.assertEqual(est["sample_size"], 5)
        # Медиана обязана быть 700 (историческая цена на t0), а не 500 и не 400!
        self.assertEqual(est["median_byn"], 700.0)
        for cid in est["comparable_ad_ids"]:
            self.assertTrue(cid.startswith("past_"))

    def test_ml_temporal_cluster_split_and_quantile_monotonicity(self) -> None:
        rows = []
        base_ts = 1_700_000_000
        for i in range(60):
            mem = 128 if i % 3 != 0 else 256
            bat = 80 + (i % 18)
            is_def = 1 if i % 5 == 0 else 0
            price = (620.0 if mem == 128 else 710.0) * (0.85 if is_def else 1.0) * (1.0 + (bat - 85) * 0.005)
            rows.append({
                "ad_id": f"ml_{i}",
                "model": "iPhone 13",
                "memory": mem,
                "first_price_byn": round(price, 1),
                "price_byn": round(price, 1),
                "has_defects": is_def,
                "battery_health": bat,
                "has_box": 1 if i % 2 == 0 else 0,
                "color": "черный",
                "district": "Центральный",
                "images_count": 4,
                "company_ad": 0,
                "status": "active",
                "ban_reason": None,
                "subject": f"iPhone 13 {mem}GB",
                "body": f"Уникальный лот {i} с подробным описанием состояния и комплекта",
                "account_parameters_json": json.dumps([{"p": "name", "v": f"Seller_{i}"}]),
                "ad_parameters_json": "[]",
                "first_seen_ts": base_ts + i * 3600,
                "last_seen_ts": base_ts + i * 3600 + 600,
            })
        # Инъекция перевыставления первого лота из train в конец test (должно быть вычищено!)
        leak = dict(rows[0])
        leak["ad_id"] = "ml_leak_relist"
        leak["first_seen_ts"] = base_ts + 99 * 3600
        rows.append(leak)

        split = mlr.prepare_temporal_cluster_split(rows, train_ratio=0.70)
        self.assertGreaterEqual(split["leaked_clusters_removed"], 1)
        test_ids = {r["ad_id"] for r in split["test"]}
        self.assertNotIn("ml_leak_relist", test_ids)
        for tr in split["train"]:
            for te in split["test"]:
                self.assertLess(tr["first_seen_ts"], te["first_seen_ts"])

        model = mlr.HierarchicalQuantileModel(epochs=40).fit(split["train"])
        for te in split["test"]:
            q = model.predict_quantiles(te)
            self.assertLessEqual(q["p25_byn"], q["median_byn"])
            self.assertLessEqual(q["median_byn"], q["p75_byn"])


if __name__ == "__main__":
    unittest.main()
