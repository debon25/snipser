import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import evaluate_pricing as ep


def create_synthetic_sniper_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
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
        CREATE TABLE price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ad_id TEXT NOT NULL,
            price_byn REAL NOT NULL,
            ts INTEGER NOT NULL,
            source TEXT DEFAULT 'feed'
        );
        CREATE TABLE availability_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ad_id TEXT NOT NULL,
            observed_ts INTEGER NOT NULL,
            last_active_ts INTEGER,
            observation TEXT NOT NULL,
            evidence TEXT NOT NULL
        );
        CREATE TABLE feed_inbox (
            ad_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'done',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_ts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            observed_ts INTEGER NOT NULL,
            priority_ts INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE ad_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ad_id TEXT NOT NULL,
            source TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            observed_ts INTEGER NOT NULL,
            payload TEXT NOT NULL
        );
        CREATE INDEX idx_revisions_ad_time ON ad_revisions(ad_id, observed_ts);
        """
    )
    return conn


def insert_ad(
    conn: sqlite3.Connection,
    *,
    ad_id: str,
    account_id: str = "enc_random_1",
    model: str = "iPhone 13",
    memory: int = 128,
    is_assumed_mem: int = 0,
    subject: str = "iPhone 13 128GB",
    body: str = "Отличное рабочее состояние, родной экран и аккумулятор.",
    first_price: float = 1000.0,
    current_price: float | None = None,
    first_seen_ts: int = 10_000,
    last_seen_ts: int | None = None,
    list_time_ts: int | None = None,
    status: str = "active",
    has_defects: int = 0,
    battery_health: int | None = 89,
    color: str = "черный",
    district: str = "Центральный",
    seller_name: str = "ПродавецТест",
    company_ad: int = 0,
    images: list[str] | None = None,
    price_events: list[tuple[int, float, str]] | None = None,
    unavail_ts: int | None = None,
    confirmed_sale_price: float | None = None,
) -> None:
    cur_p = float(current_price if current_price is not None else first_price)
    ls_ts = int(last_seen_ts if last_seen_ts is not None else first_seen_ts)
    lt_ts = int(list_time_ts if list_time_ts is not None else first_seen_ts)
    acc_json = json.dumps([{"p": "name", "pl": "Имя", "v": seller_name}], ensure_ascii=False)
    imgs = images or []

    conn.execute(
        """
        INSERT INTO ml_ads (
            ad_id, account_id, subject, body, price_byn, first_price_byn, currency,
            company_ad, images_count, region, district, ad_parameters_json, account_parameters_json,
            paid_services_json, model, memory, is_assumed_mem, battery_health, color,
            has_box, has_defects, status, ban_reason, list_time_ts, first_seen_ts, last_seen_ts,
            last_active_ts, unavailable_detected_ts, unavailable_reason, days_on_market,
            confirmed_sale_price, price_drops_count, ad_link
        ) VALUES (?,?,?,?,?,?,'BYN',?,?,'Минск',?,'[]',?,'{}',?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?, ?,?,?)
        """,
        (
            ad_id,
            account_id,
            subject,
            body,
            cur_p,
            float(first_price),
            company_ad,
            len(imgs),
            district,
            acc_json,
            model,
            memory,
            is_assumed_mem,
            battery_health,
            color,
            1,
            has_defects,
            status,
            lt_ts,
            first_seen_ts,
            ls_ts,
            ls_ts if status == "active" else first_seen_ts,
            unavail_ts,
            "http_404" if unavail_ts else None,
            99.0 if unavail_ts else 0.0,
            confirmed_sale_price,
            1 if cur_p < first_price else 0,
            f"https://www.kufar.by/item/{ad_id}",
        ),
    )

    evs = price_events if price_events is not None else [(first_seen_ts, float(first_price), "feed")]
    for ts_val, p_val, src in evs:
        conn.execute(
            "INSERT INTO price_history (ad_id, price_byn, ts, source) VALUES (?, ?, ?, ?)",
            (ad_id, float(p_val), int(ts_val), src),
        )

    if unavail_ts is not None:
        conn.execute(
            "INSERT INTO availability_history (ad_id, observed_ts, last_active_ts, observation, evidence) VALUES (?,?,?,'unavailable','http_404')",
            (ad_id, int(unavail_ts), int(first_seen_ts)),
        )

    payload = json.dumps(
        {
            "ad_id": ad_id,
            "account_id": account_id,
            "subject": subject,
            "images": [{"path": p} for p in imgs],
        },
        ensure_ascii=False,
    )
    conn.execute(
        "INSERT INTO feed_inbox (ad_id, payload, fingerprint, observed_ts, priority_ts) VALUES (?, ?, ?, ?, ?)",
        (ad_id, payload, f"fp_{ad_id}", first_seen_ts, first_seen_ts),
    )
    conn.execute(
        "INSERT INTO ad_revisions (ad_id, source, fingerprint, observed_ts, payload) VALUES (?, 'feed', ?, ?, ?)",
        (ad_id, f"fp_{ad_id}", first_seen_ts, payload),
    )


class EvaluationLeakageAndJournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "synthetic_sniper.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_source_db_is_opened_strictly_readonly(self):
        conn = create_synthetic_sniper_db(self.db_path)
        insert_ad(conn, ad_id="1001", seller_name="UniqueSeller1")
        conn.commit()
        conn.close()

        before_bytes = self.db_path.read_bytes()
        with ep.open_readonly_db(self.db_path) as ro_conn:
            with self.assertRaises(sqlite3.OperationalError):
                ro_conn.execute("DELETE FROM ml_ads")
            with self.assertRaises(sqlite3.OperationalError):
                ro_conn.execute("CREATE TABLE forbidden_write (x INT)")
        self.assertEqual(before_bytes, self.db_path.read_bytes())

    def test_future_price_drops_and_future_ads_are_strictly_blocked(self):
        """Prices overwritten in ml_ads after t0 and future ads (> t0) must NEVER leak into t0."""
        conn = create_synthetic_sniper_db(self.db_path)
        base_prices = [980.0, 990.0, 1000.0, 1010.0, 1020.0, 1030.0]
        distinct_bodies = [
            "Куплен в А1 два года назад, один владелец, всегда в чехле.",
            "Привезен из Польши, работает идеально, коробка и кабель сохранились.",
            "Продаю по причине покупки пятнадцатого айфона, экран без царапин.",
            "Бережная эксплуатация девушкой, фейс и трутон на месте, любые проверки.",
            "Полностью оригинальный аппарат, не ремонтировался, батарея держит сутки.",
            "Состояние близко к новому, отвязан от айклауда, торг у капота.",
        ]
        for idx, p in enumerate(base_prices, start=1):
            # At t=10_000 price was ~1000 BYN, but later at t=20_000 (> t0=15_000)
            # ml_ads.price_byn was overwritten to 450 BYN!
            insert_ad(
                conn,
                ad_id=f"comp_{idx}",
                account_id=f"rot_acc_{idx}",
                subject=f"iPhone 13 128GB лот {idx}",
                body=distinct_bodies[idx - 1],
                first_price=p,
                current_price=450.0,
                first_seen_ts=10_000 + idx * 10,
                last_seen_ts=25_000,
                district=f"Район_{idx}",
                seller_name=f"UniqueSeller_{idx}",
                price_events=[
                    (10_000 + idx * 10, p, "feed"),
                    (20_000 + idx * 10, 450.0, "graveyard"),
                ],
            )

        # Future listings at t=18_000 (> t0=15_000) with huge prices (3500 BYN)
        for idx in range(1, 5):
            insert_ad(
                conn,
                ad_id=f"future_{idx}",
                subject=f"iPhone 13 128GB будущий {idx}",
                body=f"Совершенно другое объявление из будущего номер {idx}.",
                first_price=3500.0,
                first_seen_ts=18_000 + idx,
                seller_name=f"FutureUser_{idx}",
            )

        # Target evaluated at t0 = 15_000: also has a future price drop at t=22_000!
        insert_ad(
            conn,
            ad_id="target_lot",
            subject="iPhone 13 128GB личный",
            body="Продаю свой телефон без единой царапины, коробка и провод.",
            first_price=995.0,
            current_price=790.0,
            first_seen_ts=15_000,
            last_seen_ts=22_000,
            seller_name="TargetOwnerUnique",
            price_events=[
                (15_000, 995.0, "feed"),
                (22_000, 790.0, "item_drop"),
            ],
        )
        conn.commit()
        conn.close()

        ds = ep.HistoricalDataset.from_sqlite(self.db_path)
        target_view, comps = ds.snapshot_for_target("target_lot", t0=15_000)

        # Target's causal asking price at t0=15_000 must be 995.0, NOT future 790.0
        self.assertEqual(target_view.price_byn_at_t0, 995.0)
        # Future ads (first_seen_ts=18_000) must not exist in comparables
        comp_ids = {c.ad_id for c in comps}
        self.assertEqual(comp_ids, {f"comp_{i}" for i in range(1, 7)})
        # Every comparable must have its t<=15_000 price (~980..1030), NEVER the 450.0 future price!
        for c in comps:
            self.assertGreaterEqual(c.price_byn_at_t0, 980.0)
            self.assertLessEqual(c.last_seen_ts_at_t0, 15_000)

        est = ep.StratifiedClusterMedianEstimator()
        res = est.estimate(target_view, comps, t0=15_000)
        self.assertEqual(res.status, "low_sample")
        self.assertAlmostEqual(res.point_byn, 1005.0, places=1)

        # Black-box future pollution check must pass
        self.assertTrue(ep.verify_blackbox_no_future_leakage(ds, "target_lot", est.estimate))
        self.assertTrue(ep.verify_blackbox_no_future_leakage(ds, "target_lot", ep.LegacyV403Estimator().estimate))

    def test_future_unavailability_404_and_exposure_do_not_leak(self):
        """Ads disappearing AFTER t0 must remain active at t0; ads gone BEFORE t0 must be unavailable."""
        conn = create_synthetic_sniper_db(self.db_path)
        alive_bodies = [
            "Продаю личный смартфон, куплен в официальном салоне, чек на руках.",
            "Аппарат без единого ремонта, стекло наклеено с покупки, звоните.",
            "В комплекте родная коробка и оригинальный шнур, работает шустро.",
            "Перешел на новую модель, поэтому неспешно отдаю старый айфон.",
            "Любые проверки при встрече у метро Каменная Горка, без обмена.",
        ]
        # 5 ads that disappeared at t=19_000 (AFTER t0=15_000) -> MUST still be active at t0!
        for idx in range(1, 6):
            insert_ad(
                conn,
                ad_id=f"alive_at_t0_{idx}",
                body=alive_bodies[idx - 1],
                first_price=1000.0 + idx * 10,
                first_seen_ts=11_000 + idx,
                last_seen_ts=19_000,
                status="unavailable",
                unavail_ts=19_000,
                seller_name=f"AliveSeller_{idx}",
            )
        # 2 ads that already disappeared at t=12_500 (BEFORE t0=15_000) -> MUST be unavailable at t0!
        for idx in range(1, 3):
            insert_ad(
                conn,
                ad_id=f"gone_before_t0_{idx}",
                body=f"Снятый до момента t0 аппарат с отдельным текстом слот {idx}.",
                first_price=600.0,
                first_seen_ts=10_500 + idx,
                last_seen_ts=12_500,
                status="unavailable",
                unavail_ts=12_500,
                seller_name=f"GoneSeller_{idx}",
            )
        insert_ad(
            conn,
            ad_id="eval_lot",
            body="Проверяемый на срезе t0 телефон в рабочем состоянии.",
            first_price=1020.0,
            first_seen_ts=15_000,
            seller_name="EvalLotSeller",
        )
        conn.commit()
        conn.close()

        ds = ep.HistoricalDataset.from_sqlite(self.db_path)
        target_view, comps = ds.snapshot_for_target("eval_lot", t0=15_000)
        status_map = {c.ad_id: c.status_at_t0 for c in comps}

        for idx in range(1, 6):
            self.assertEqual(status_map[f"alive_at_t0_{idx}"], "active")
        for idx in range(1, 3):
            self.assertEqual(status_map[f"gone_before_t0_{idx}"], "unavailable")

        est = ep.StratifiedClusterMedianEstimator()
        res = est.estimate(target_view, comps, t0=15_000)
        self.assertEqual(res.sample_size, 5)
        for idx in range(1, 3):
            self.assertNotIn(f"gone_before_t0_{idx}", res.comparable_ad_ids)

    def test_cluster_split_blocks_relists_despite_rotating_account_id_and_protects_homonyms(self):
        """Relists via shared image, fuzzy text, or seller are purged; common homonyms stay separate."""
        conn = create_synthetic_sniper_db(self.db_path)
        split_ts = 20_000

        # 6 clean independent reference ads before split_ts with common name 'Александр' in DIFFERENT districts/batteries
        for idx in range(1, 7):
            insert_ad(
                conn,
                ad_id=f"alex_indep_{idx}",
                account_id=f"salt_a_{idx}",
                subject=f"iPhone 14 128GB вариант {idx}",
                body=f"Совершенно разное описание номер {idx}: куплено в {2020 + idx} году, чехол {idx * 17}.",
                first_price=1250.0 + idx * 15,
                first_seen_ts=10_000 + idx * 50,
                battery_health=82 + idx,
                color=["черный", "белый", "синий", "фиолетовый", "желтый", "красный"][idx - 1],
                district=["Фрунзенский", "Московский", "Первомайский", "Советский", "Заводской", "Ленинский"][idx - 1],
                seller_name="Александр",
                images=[f"adim1/unique_alex_{idx}.jpg"],
            )

        # Reference phones before split_ts that will be RELISTED after split_ts with brand-new account_id!
        # Case 1: Relist by shared image path (text & seller changed!)
        insert_ad(
            conn,
            ad_id="ref_img_orig",
            account_id="enc_old_111",
            model="iPhone 14",
            memory=128,
            subject="iPhone 14 128",
            body="Короткий старый текст объявления до перевыставления.",
            first_price=1320.0,
            first_seen_ts=12_000,
            seller_name="Павел",
            images=["adim1/shared-photo-uuid-777.jpg"],
        )
        insert_ad(
            conn,
            ad_id="eval_img_relist",
            account_id="enc_new_999",
            model="iPhone 14",
            memory=128,
            subject="Айфон 14 на 128 гб срочно",
            body="Полностью переписанный текст при повторной подаче другим профилем.",
            first_price=1290.0,
            first_seen_ts=25_000,
            seller_name="Ольга",
            images=["adim1/shared-photo-uuid-777.jpg"],
        )

        # Case 2: Relist by RapidFuzz text similarity (new photo UUID, new account_id, generic seller 'Пользователь')
        insert_ad(
            conn,
            ad_id="ref_text_orig",
            account_id="enc_old_222",
            model="iPhone 14",
            memory=128,
            subject="iPhone 14 128gb Midnight идеал",
            body="Продам свой iPhone 14 128gb черного цвета, состояние идеал, не вскрывался, родной акб 89%, полный комплект с коробкой.",
            first_price=1350.0,
            first_seen_ts=13_000,
            seller_name="Пользователь",
            images=["adim1/old_uuid_1.jpg"],
        )
        insert_ad(
            conn,
            ad_id="eval_text_relist",
            account_id="enc_new_888",
            model="iPhone 14",
            memory=128,
            subject="iPhone 14 128gb Midnight",
            body="Продам свой iPhone 14 128gb черного цвета, состояние идеал, не вскрывался, родной акб 89%, полный комплект с коробкой!",
            first_price=1310.0,
            first_seen_ts=25_500,
            seller_name="Пользователь",
            images=["adim1/re_uploaded_new_uuid_2.jpg"],
        )

        # Case 3: Relist by distinctive shop/reseller name in account_parameters_json
        insert_ad(
            conn,
            ad_id="ref_shop_orig",
            account_id="enc_shop_1",
            model="iPhone 14",
            memory=128,
            subject="iPhone 14 128 синий",
            body="Первый текст магазина электроники на Немиге.",
            first_price=1390.0,
            first_seen_ts=14_000,
            seller_name="Soler Store",
        )
        insert_ad(
            conn,
            ad_id="eval_shop_relist",
            account_id="enc_shop_2",
            model="iPhone 14",
            memory=128,
            subject="Apple iPhone 14 128GB",
            body="Другой рекламный текст того же магазина через неделю.",
            first_price=1360.0,
            first_seen_ts=26_000,
            seller_name="Soler Store",
        )

        # Genuine independent new phone in Eval (another unrelated 'Александр' in Центральный with 94% battery!)
        insert_ad(
            conn,
            ad_id="eval_genuine_new_alex",
            account_id="enc_alex_new",
            model="iPhone 14",
            memory=128,
            subject="iPhone 14 128 белый",
            body="Куплен в А1 год назад, чек сохранился, носился в бронестекле с первого дня.",
            first_price=1315.0,
            first_seen_ts=27_000,
            battery_health=94,
            color="красный",
            district="Центральный",
            seller_name="Александр",
            images=["adim1/brand_new_alex_99.jpg"],
        )

        # Also test intra-comparables deduplication: a reseller posts 3 copies before t0 -> must count as 1 analog, not 3!
        for copy_idx in range(1, 4):
            insert_ad(
                conn,
                ad_id=f"reseller_copy_{copy_idx}",
                account_id=f"enc_res_{copy_idx}",
                model="iPhone 14",
                memory=128,
                subject="iPhone 14 128GB из Европы",
                body="Привезен из Европы, проверен по всем пунктам, гарантия на проверку 14 дней.",
                first_price=1700.0,
                first_seen_ts=15_000 + copy_idx,
                seller_name="Reseller_Pro",
            )

        conn.commit()
        conn.close()

        ds = ep.HistoricalDataset.from_sqlite(self.db_path)
        split = ds.build_temporal_cluster_split(split_ts=split_ts)

        eval_ids = [r.ad_id for r in split["eval_records"]]
        # All 3 relisted phones MUST be purged from eval_records!
        self.assertNotIn("eval_img_relist", eval_ids)
        self.assertNotIn("eval_text_relist", eval_ids)
        self.assertNotIn("eval_shop_relist", eval_ids)
        # Meanwhile the genuine unrelated 'Александр' MUST NOT be falsely merged with the 6 reference Alexanders!
        self.assertEqual(eval_ids, ["eval_genuine_new_alex"])

        # Check comparable deduplication: the 3 copies of Reseller_Pro count as ONLY 1 unique cluster analog!
        target_view, comps = ds.snapshot_for_target("eval_genuine_new_alex", t0=27_000)
        est = ep.StratifiedClusterMedianEstimator()
        res = est.estimate(target_view, comps, t0=27_000)
        reseller_included = [cid for cid in res.comparable_ad_ids if cid.startswith("reseller_copy_")]
        self.assertEqual(len(reseller_included), 1)
        self.assertNotIn("eval_genuine_new_alex", res.comparable_ad_ids)

    def test_backtest_separates_targets_and_catches_defective_overestimation(self):
        """Backtest separates asking vs reduced asking vs 0 confirmed sales and measures >15% / >80 BYN overestimation."""
        conn = create_synthetic_sniper_db(self.db_path)
        split_ts = 20_000

        clean_bodies = [
            "Первый владелец, покупал в Минске, никогда не падал и не тонул.",
            "Экран под защитным стеклом, фейс айди срабатывает мгновенно.",
            "Коробка в наличии, зарядку держит уверенно весь рабочий день.",
            "Продажа в связи с апгрейдом, без скрытых проблем и ремонтов.",
            "Носила супруга аккуратно в оригинальном силиконовом чехле.",
            "Европеец с физической симкой, связь ловит отлично, звук чистый.",
            "Не вскрывался, болтики целые, готов на проверку в сервисе.",
            "Состояние достойное, от всех аккаунтов отвязан и сброшен.",
        ]
        def_bodies = [
            "Есть скол в нижнем углу рамки и глубокие царапины на экране, родной акб 76%.",
            "Небольшая вмятина возле разъема зарядки, батарея просела до 75%, тач живой.",
            "Заменен аккумулятор год назад в сервисе и есть коцки по ободку корпуса.",
            "На дисплее заметные царапины от ключей в кармане, остаток емкости 78%.",
            "Потертости и сколы краски по граням, слабая родная батарея 74 процента.",
            "Менялся акб на усиленный, на задней крышке глубокие потертости от чехла.",
        ]
        # Seed 8 clean iPhone 13 128GB around 1000 BYN and 6 defective iPhone 13 128GB around 700 BYN
        for i in range(1, 9):
            insert_ad(
                conn,
                ad_id=f"clean_ref_{i}",
                model="iPhone 13",
                memory=128,
                subject=f"iPhone 13 128GB чистый {i}",
                body=clean_bodies[i - 1],
                first_price=970.0 + i * 8,
                first_seen_ts=12_000 + i * 20,
                has_defects=0,
                battery_health=88,
                seller_name=f"CleanRef_{i}",
            )
        for i in range(1, 7):
            insert_ad(
                conn,
                ad_id=f"def_ref_{i}",
                model="iPhone 13",
                memory=128,
                subject=f"iPhone 13 128GB нюанс {i}",
                body=def_bodies[i - 1],
                first_price=680.0 + i * 10,
                first_seen_ts=13_000 + i * 20,
                has_defects=1,
                battery_health=76,
                seller_name=f"DefRef_{i}",
            )

        # Eval defective lot at 700 BYN (with a subsequent seller reduction to 660 BYN, plus future 404):
        # Legacy formula starts from ~1000 showcase and subtracts -21% -> ~790 BYN (>80 BYN overestimation!),
        # whereas stratified defective bucket estimates ~715 BYN!
        insert_ad(
            conn,
            ad_id="eval_def_1",
            model="iPhone 13",
            memory=128,
            subject="iPhone 13 128GB",
            body="Вмятина сбоку, родной акб 77%, остальное работает исправно.",
            first_price=700.0,
            current_price=660.0,
            first_seen_ts=22_000,
            last_seen_ts=26_000,
            status="unavailable",
            unavail_ts=26_000,
            has_defects=1,
            battery_health=77,
            seller_name="EvalDefSeller1",
            price_events=[
                (22_000, 700.0, "feed"),
                (24_000, 660.0, "item_drop"),
            ],
        )
        insert_ad(
            conn,
            ad_id="eval_clean_1",
            model="iPhone 13",
            memory=128,
            subject="iPhone 13 128GB",
            body="Отличный аппарат в родне, носился бережно дома, комплект с коробкой.",
            first_price=1000.0,
            first_seen_ts=22_500,
            has_defects=0,
            battery_health=90,
            seller_name="EvalCleanSeller1",
        )
        conn.commit()
        conn.close()

        report = ep.run_backtest(self.db_path, split_ts=split_ts)
        self.assertTrue(report["leakage_audit"]["passed"])
        self.assertEqual(report["contour_b_confirmed_sales"]["status"], "no_confirmed_sales")
        self.assertEqual(report["contour_b_confirmed_sales"]["confirmed_sales_in_entire_db"], 0)
        self.assertEqual(report["contour_a2_last_reduced_asking"]["evaluated_lots_count"], 1)

        def_paired = report["contour_a1_asking_at_t0"]["paired_common_subset"]["condition:defective"]
        self.assertEqual(def_paired["paired_count"], 1)
        self.assertGreater(def_paired["legacy"]["overest_gt_80byn_rate"], def_paired["new"]["overest_gt_80byn_rate"])

    def test_journal_20_10_3_enforces_freeze_before_outcome_and_blocks_404(self):
        conn = create_synthetic_sniper_db(self.db_path)
        for i in range(1, 7):
            insert_ad(
                conn,
                ad_id=f"j_comp_{i}",
                model="iPhone 13",
                memory=128,
                body=f"Аналог для журнала прогнозов номер {i} в хорошем состоянии.",
                first_price=990.0 + i * 5,
                first_seen_ts=10_000 + i,
                seller_name=f"JComp_{i}",
            )
        insert_ad(
            conn,
            ad_id="j_target_1",
            model="iPhone 13",
            memory=128,
            body="Кандидат для проверки в живом тесте 20/10/3.",
            first_price=920.0,
            first_seen_ts=15_000,
            seller_name="JTargetSeller",
        )
        conn.commit()
        conn.close()

        journal_db = self.root / "journal.db"
        ep.init_journal_db(journal_db)

        # Recording inspection or sale BEFORE freezing prediction must fail
        with self.assertRaises(ValueError):
            ep.record_inspection_entry(journal_db, ad_id="unfrozen_999", stage="chat_checked")
        with self.assertRaises(ValueError):
            ep.record_confirmed_sale(journal_db, ad_id="unfrozen_999", confirmed_sale_price_byn=900.0, note="Сделка")

        frozen_res = ep.freeze_candidates_to_journal(self.db_path, journal_db, limit=5)
        self.assertGreaterEqual(frozen_res["frozen_inserted"], 1)

        jconn = sqlite3.connect(journal_db)
        jconn.row_factory = sqlite3.Row
        before_row = dict(jconn.execute("SELECT * FROM prediction_log WHERE ad_id='j_target_1'").fetchone())
        jconn.close()

        # Disappearance / 404 must NEVER be accepted as a confirmed sale
        with self.assertRaises(ValueError):
            ep.record_confirmed_sale(
                journal_db, ad_id="j_target_1", confirmed_sale_price_byn=920.0, note="Объявление ушло в HTTP 404"
            )

        # Backdated sale timestamp before predicted_ts must raise LeakageError
        with self.assertRaises(ep.LeakageError):
            ep.record_confirmed_sale(
                journal_db,
                ad_id="j_target_1",
                confirmed_sale_price_byn=950.0,
                confirmed_sale_ts=int(before_row["predicted_ts"]) - 10,
                note="Куплен и перепродан лично",
            )

        # Valid 20/10/3 progression
        ep.record_inspection_entry(
            journal_db,
            ad_id="j_target_1",
            stage="inspected",
            seller_reply_status="replied",
            chat_floor_price_byn=890.0,
            actual_battery_health=88,
            undisclosed_defects=["мелкая потертость рамки"],
            physical_condition_verdict="minor_mismatch",
            in_person_floor_price_byn=870.0,
            decision="bought",
        )
        sale_res = ep.record_confirmed_sale(
            journal_db,
            ad_id="j_target_1",
            confirmed_sale_price_byn=985.0,
            confirmed_sale_ts=int(before_row["predicted_ts"]) + 86_400,
            buy_price_byn=870.0,
            expenses_byn=15.0,
            note="Выкуплен за 870 после осмотра, продан за 985 через сутки",
        )
        self.assertEqual(sale_res["net_profit_byn"], 100.0)

        # Verify frozen prediction columns were NOT mutated after recording outcome
        jconn = sqlite3.connect(journal_db)
        jconn.row_factory = sqlite3.Row
        after_row = dict(jconn.execute("SELECT * FROM prediction_log WHERE ad_id='j_target_1'").fetchone())
        jconn.close()
        for immutable_col in (
            "predicted_ts",
            "algo_version",
            "asking_price_byn",
            "legacy_adjusted_byn",
            "new_status",
            "new_median_byn",
            "new_p25_byn",
            "new_p75_byn",
            "comparable_ids_json",
        ):
            self.assertEqual(before_row[immutable_col], after_row[immutable_col])

        summary = ep.generate_journal_report(journal_db)
        self.assertEqual(summary["funnel_20_10_3"]["actual"]["dialogues_at_least"], 1)
        self.assertEqual(summary["funnel_20_10_3"]["actual"]["inspections_at_least"], 1)
        self.assertEqual(summary["funnel_20_10_3"]["actual"]["confirmed_sales"], 1)
        self.assertEqual(summary["confirmed_sales_accuracy"]["median_realized_net_profit_byn"], 100.0)

    def test_cli_and_author_adapter_sanitize_naive_sql_against_leakage(self):
        """Even if an external estimator runs unfiltered SQL on conn, materialized <= t0 DB blocks all leaks."""
        conn = create_synthetic_sniper_db(self.db_path)
        bodies = [
            "Свой надежный айфон в родной краске, полный магазинный комплект.",
            "Куплен у официального реселлера, чек имеется, экран без единого скола.",
            "Использовался как второй рабочий телефон, батарея держит отлично.",
            "Никогда не вскрывался, все микрофоны и динамики работают громко.",
            "Отличная трубка на каждый день, от айклауда полностью отвязана.",
            "Бережное хранение в кожаном чехле, наклеено свежее защитное стекло.",
        ]
        for idx in range(1, 7):
            insert_ad(
                conn,
                ad_id=f"adp_comp_{idx}",
                model="iPhone 13",
                memory=128,
                body=bodies[idx - 1],
                first_price=1000.0,
                current_price=300.0,  # Overwritten in future!
                first_seen_ts=10_000 + idx,
                last_seen_ts=25_000,
                seller_name=f"AdapterSeller_{idx}",
                price_events=[(10_000 + idx, 1000.0, "feed"), (25_000, 300.0, "graveyard")],
            )
        # Future listing and same-cluster relist that a naive SELECT would wrongly include if unsanitized
        insert_ad(
            conn,
            ad_id="adp_future_bad",
            model="iPhone 13",
            memory=128,
            body="Будущее аномально дорогое объявление из следующего дня.",
            first_price=4500.0,
            first_seen_ts=19_000,
            seller_name="FutureBadSeller",
        )
        insert_ad(
            conn,
            ad_id="adp_target_prev_copy",
            model="iPhone 13",
            memory=128,
            body="Идентичный перевыставленный лот того же редкого магазина.",
            first_price=550.0,
            first_seen_ts=11_000,
            seller_name="TargetUniqueShop",
        )
        insert_ad(
            conn,
            ad_id="adp_target",
            model="iPhone 13",
            memory=128,
            body="Новое объявление того же магазина через пару часов.",
            first_price=980.0,
            first_seen_ts=15_000,
            seller_name="TargetUniqueShop",
        )
        conn.commit()
        conn.close()

        # Write a deliberately naive author price_estimator.py with NO timestamp or cluster filter!
        mod_dir = self.root / "mock_author_pkg"
        mod_dir.mkdir()
        (mod_dir / "price_estimator.py").write_text(
            """
import statistics
def estimate_price(conn, model, memory):
    rows = conn.execute("SELECT ad_id, price_byn FROM ml_ads WHERE model=? AND memory=?", (model, memory)).fetchall()
    prices = sorted(r[1] for r in rows)
    return {
        "status": "ok" if len(prices) >= 5 else "insufficient_data",
        "median_byn": statistics.median(prices) if prices else None,
        "p25_byn": prices[1] if len(prices) >= 5 else None,
        "p75_byn": prices[-2] if len(prices) >= 5 else None,
        "sample_size": len(prices),
        "comparable_ad_ids": [r[0] for r in rows],
    }
""",
            encoding="utf-8",
        )

        out_json = self.root / "cli_report.json"
        out_md = self.root / "cli_report.md"
        rc = ep.main(
            [
                "backtest",
                "--db",
                str(self.db_path),
                "--split-ts",
                "12000",
                "--new-estimator",
                "author",
                "--module-dir",
                str(mod_dir),
                "--out",
                str(out_json),
                "--md-out",
                str(out_md),
            ]
        )
        self.assertEqual(rc, 0)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        self.assertTrue(data["leakage_audit"]["passed"])
        # Because adp_target belonged to TargetUniqueShop which existed <= 12000, adp_target was purged as a relist!
        self.assertEqual(data["split_summary"]["purged_cross_split_relists"], 1)

        # Also directly invoke AuthorModuleEstimatorAdapter at t0=15_000 to verify causal price=1000.0 (not 300 or 4500 or 550)
        ds = ep.HistoricalDataset.from_sqlite(self.db_path)
        tv, comps = ds.snapshot_for_target("adp_target", t0=15_000)
        adapter = ep.AuthorModuleEstimatorAdapter.try_load(str(mod_dir))
        res = adapter.estimate(tv, comps, t0=15_000)
        self.assertEqual(res.point_byn, 1000.0)
        self.assertEqual(res.sample_size, 6)
        self.assertNotIn("adp_future_bad", res.comparable_ad_ids)
        self.assertNotIn("adp_target_prev_copy", res.comparable_ad_ids)
        self.assertNotIn("adp_target", res.comparable_ad_ids)


if __name__ == "__main__":
    unittest.main()
