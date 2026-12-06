import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from contextlib import closing

import compact_state as cs
import reliability as r
import state_store as st
from locking import instance_lock


class PrivateStoreMock:
    def __init__(self, repo='debon25/snipser-state', private=True):
        self.repo = repo
        self.private = private
        self.files = {}
        self.uploads_attempted = 0

    def is_private(self):
        if self.private is None:
            raise st.StateError('Cannot determine state repository visibility')
        return self.private

    def assets(self):
        return [{'name': k, 'size': len(v)} for k, v in self.files.items()]

    def upload(self, path):
        self.uploads_attempted += 1
        path = Path(path)
        self.files[path.name] = path.read_bytes()

    def download(self, name, directory):
        if name not in self.files:
            raise st.StateError('missing asset')
        target = Path(directory) / name
        target.write_bytes(self.files[name])
        return target


def make_kufar_ad(
    ad_id='1097504999',
    account_id='O7GSZSkG0e0ROL_aCn41zB0',
    price_byn='62000',
    price_usd='20625',
    subject='iPhone 13 128GB Blue',
    list_time='2026-11-27T16:09:32Z',
    body=None,
    halva=False,
    phone_hidden=True,
    images=None,
    memory_vl='128 ГБ',
):
    if images is None:
        images = [{'id': '0000', 'media_storage': 'rms', 'path': 'adim1/photo1.jpg', 'yams_storage': False}]
    return {
        'account_id': account_id,
        'account_parameters': [{'p': 'name', 'pl': 'Имя', 'pu': 'nme', 'v': 'Илья', 'vl': ''}],
        'ad_id': int(ad_id) if str(ad_id).isdigit() else ad_id,
        'ad_link': f'https://www.kufar.by/item/{ad_id}',
        'ad_parameters': [
            {'p': 'category', 'pl': 'Подкатегория', 'pu': 'cat', 'v': 17010, 'vl': 'Мобильные телефоны'},
            {'p': 'phablet_phones_memory', 'pl': 'Память', 'pu': 'mem', 'v': 128, 'vl': memory_vl},
        ],
        'body': body,
        'body_short': (body or '')[:40] if body else None,
        'calculator': [
            {'currency': 'USD', 'price': price_usd, 'price_per_meter': None},
            {'currency': 'EUR', 'price': '18798', 'price_per_meter': None},
            {'currency': 'BYN', 'price': price_byn, 'price_per_meter': None},
        ],
        'category': '17010',
        'company_ad': False,
        'currency': 'BYR',
        'feedback_info': None,
        'images': images,
        'is_mine': False,
        'list_id': 1097504999,
        'list_time': list_time,
        'message_id': f'adid{ad_id}',
        'paid_services': {'halva': halva, 'highlight': False, 'polepos': False, 'ribbons': None},
        'phone_hidden': phone_hidden,
        'price_byn': price_byn,
        'price_eur': '18798',
        'price_usd': price_usd,
        'remuneration_type': '1',
        'show_parameters': {'show_call': not phone_hidden, 'show_chat': True},
        'subject': subject,
        'travel': None,
        'type': 'sell',
    }


def create_sniper_schema(conn):
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE lot_history (
            ad_id TEXT PRIMARY KEY, account_id TEXT, model TEXT, memory INTEGER,
            battery_health INTEGER, color TEXT, district TEXT, has_box INTEGER, has_defects INTEGER,
            first_seen_price REAL, last_seen_price REAL, last_drop_ref_price REAL,
            price_drops_count INTEGER DEFAULT 0, first_seen_ts INTEGER, last_seen_ts INTEGER,
            list_time_ts INTEGER, status TEXT, estimated_sold_price REAL, days_on_market REAL,
            notified INTEGER DEFAULT 0, title TEXT, description TEXT
        );
        CREATE TABLE ml_ads (
            ad_id TEXT PRIMARY KEY, account_id TEXT, subject TEXT, body TEXT,
            model TEXT, memory INTEGER, is_assumed_mem INTEGER, battery_health INTEGER,
            color TEXT, box_state INTEGER, has_defects INTEGER, price_byn REAL,
            price_drops_count INTEGER DEFAULT 0, status TEXT, ban_reason TEXT,
            first_seen_ts INTEGER, last_seen_ts INTEGER, list_time_ts INTEGER,
            sold_ts INTEGER, estimated_sold_price REAL, days_on_market REAL,
            ad_parameters_json TEXT, account_parameters_json TEXT, ad_link TEXT
        );
        CREATE TABLE price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ad_id TEXT, price_byn REAL, ts INTEGER, source TEXT
        );
        CREATE TABLE sellers (
            account_id TEXT PRIMARY KEY, ads_count INTEGER DEFAULT 0
        );
        CREATE TABLE market_cache (
            cache_key TEXT PRIMARY KEY, market_price REAL, sample_size INTEGER, median_days REAL
        );
        INSERT INTO meta VALUES ('migration_v40_done', '1795810437');
    """)
    r.migrate(conn)


class DbReliabilityV404Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / 'sniper.db'
        self.settings_path = self.root / 'settings.json'
        self.settings_path.write_text(json.dumps({'min_price': 120, 'max_price': 750}), encoding='utf-8')
        self.conn = sqlite3.connect(self.db_path)
        create_sniper_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_floating_kufar_fields_do_not_create_false_revisions_or_requeue_done_ads(self):
        ad1 = make_kufar_ad(account_id='O_token_1', halva=False, phone_hidden=True)
        with self.conn:
            r.remember_ads(self.conn, [ad1], now=1000)
            r.remember_detail(self.conn, '1097504999', dict(ad1, body='Чистый экран, АКБ 91%'), now=1001)
        r.finish_ad(self.conn, '1097504999', now=1002)

        for i in range(2, 12):
            rotated = make_kufar_ad(
                account_id=f'O_rotated_encrypted_{i}',
                halva=(i % 2 == 0),
                phone_hidden=(i % 3 == 0),
                images=[{'id': str(i), 'media_storage': 'yams', 'path': 'adim1/photo1.jpg', 'yams_storage': True}],
            )
            rotated['calculator'][1]['price'] = str(18700 + i)
            rotated['price_eur'] = str(18700 + i)
            rotated['ad_parameters'] = list(reversed(rotated['ad_parameters']))
            with self.conn:
                r.remember_ads(self.conn, [rotated], now=1000 + i * 30)
                r.remember_detail(
                    self.conn,
                    '1097504999',
                    dict(rotated, body='Чистый экран, АКБ 91%'),
                    now=1001 + i * 30,
                )

        feed_cnt = self.conn.execute("SELECT COUNT(*) FROM ad_revisions WHERE source='feed'").fetchone()[0]
        detail_cnt = self.conn.execute("SELECT COUNT(*) FROM ad_revisions WHERE source='detail'").fetchone()[0]
        state = self.conn.execute("SELECT state FROM feed_inbox WHERE ad_id='1097504999'").fetchone()[0]
        self.assertEqual(feed_cnt, 1)
        self.assertEqual(detail_cnt, 1)
        self.assertEqual(state, 'done')
        self.assertEqual(r.pending_ads(self.conn, now=2000), [])

    def test_substantive_changes_create_revisions_and_requeue_done_ad(self):
        base = make_kufar_ad(body='Оригинальное описание')
        with self.conn:
            r.remember_ads(self.conn, [base], now=1000)
            r.remember_detail(self.conn, '1097504999', base, now=1000)
        r.finish_ad(self.conn, '1097504999', now=1001)

        variations = [
            make_kufar_ad(price_byn='59000', body='Оригинальное описание'),
            make_kufar_ad(price_byn='59000', price_usd='19600', body='Оригинальное описание'),
            make_kufar_ad(price_byn='59000', price_usd='19600', subject='iPhone 13 128GB Срочно', body='Оригинальное описание'),
            make_kufar_ad(price_byn='59000', price_usd='19600', subject='iPhone 13 128GB Срочно', list_time='2026-11-28T10:00:00Z', body='Оригинальное описание'),
            make_kufar_ad(price_byn='59000', price_usd='19600', subject='iPhone 13 128GB Срочно', list_time='2026-11-28T10:00:00Z', memory_vl='256 ГБ', body='Оригинальное описание'),
            make_kufar_ad(price_byn='59000', price_usd='19600', subject='iPhone 13 128GB Срочно', list_time='2026-11-28T10:00:00Z', memory_vl='256 ГБ', images=[{'path': 'adim1/photo2.jpg'}], body='Новое описание'),
        ]
        for idx, variant in enumerate(variations, start=1):
            with self.conn:
                r.remember_ads(self.conn, [variant], now=1000 + idx * 60)
                r.remember_detail(self.conn, '1097504999', variant, now=1000 + idx * 60)
            inbox_state = self.conn.execute("SELECT state FROM feed_inbox WHERE ad_id='1097504999'").fetchone()[0]
            self.assertEqual(inbox_state, 'pending')
            r.finish_ad(self.conn, '1097504999', now=1005 + idx * 60)

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ad_revisions WHERE source='feed'").fetchone()[0], 1 + len(variations))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ad_revisions WHERE source='detail'").fetchone()[0], 1 + len(variations))

    def test_legacy_raw_fingerprint_in_inbox_does_not_false_reset_on_upgrade(self):
        ad = make_kufar_ad(account_id='old_encrypted_token')
        raw_payload = json.dumps(ad, sort_keys=True, ensure_ascii=False)
        old_raw_sha = __import__('hashlib').sha256(raw_payload.encode('utf-8')).hexdigest()
        with self.conn:
            self.conn.execute(
                "INSERT INTO feed_inbox(ad_id, payload, fingerprint, state, observed_ts, priority_ts) VALUES (?, ?, ?, 'done', 1000, 1000)",
                ('1097504999', raw_payload, old_raw_sha),
            )
            rotated = make_kufar_ad(account_id='new_encrypted_token')
            r.remember_ads(self.conn, [rotated], now=1060)
        row = self.conn.execute("SELECT state, fingerprint FROM feed_inbox WHERE ad_id='1097504999'").fetchone()
        self.assertEqual(row['state'], 'done')
        self.assertEqual(row['fingerprint'], r.payload_fingerprint(rotated, ad_id='1097504999'))

    def test_page0_head_does_not_starve_backfill_and_preserves_retry_backoff(self):
        page0 = [
            make_kufar_ad(ad_id=f'head_{i}', account_id=f'tok_0_{i}', list_time=f'2026-11-28T12:{59-i:02d}:00Z')
            for i in range(15)
        ]
        backfill = [
            make_kufar_ad(ad_id=f'back_{i}', account_id=f'tok_b_{i}', list_time=f'2026-11-20T10:{59-i:02d}:00Z')
            for i in range(25)
        ]
        retry_ad = make_kufar_ad(ad_id='retry_1', account_id='tok_r_0', list_time='2026-11-28T13:00:00Z')

        with self.conn:
            r.remember_ads(self.conn, [retry_ad] + page0 + backfill, now=10_000)
        r.finish_ad(self.conn, 'retry_1', error='RetryAd:market_data_unavailable', now=10_001)
        backoff_ts = self.conn.execute("SELECT next_attempt_ts FROM feed_inbox WHERE ad_id='retry_1'").fetchone()[0]
        self.assertEqual(backoff_ts, 10_031)

        processed_ids = []
        for cycle in range(1, 6):
            now = 10_000 + cycle * 15
            refreshed_head = [
                dict(ad, account_id=f'rotated_{cycle}_{idx}')
                for idx, ad in enumerate([retry_ad] + page0)
            ]
            with self.conn:
                r.remember_ads(self.conn, refreshed_head, now=now)
            # Retry backoff on unchanged ad must NOT be wiped by Page 0 refreshes.
            if now < backoff_ts:
                cur_row = self.conn.execute("SELECT attempts, next_attempt_ts FROM feed_inbox WHERE ad_id='retry_1'").fetchone()
                self.assertEqual((cur_row['attempts'], cur_row['next_attempt_ts']), (1, backoff_ts))
            batch = r.pending_ads(self.conn, limit=10, now=now)
            for item in batch:
                processed_ids.append(str(item['ad_id']))
                r.finish_ad(self.conn, str(item['ad_id']), now=now)

        self.assertEqual(len(set(processed_ids)), 41)  # 15 head + 25 backfill + 1 retry
        self.assertEqual(len(processed_ids), 41)  # each ad processed once after backoff expires
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM feed_inbox WHERE state='pending'").fetchone()[0],
            0,
        )

    def test_mark_unavailable_completes_inbox_and_cooldown_prevents_cache_loop(self):
        ad = make_kufar_ad(ad_id='555', account_id='tok_1')
        with self.conn:
            self.conn.execute(
                "INSERT INTO lot_history(ad_id, status, last_seen_price, last_seen_ts, last_active_ts) VALUES ('555', 'active', 620, 900, 900)"
            )
            self.conn.execute(
                "INSERT INTO ml_ads(ad_id, status, price_byn, last_seen_ts, last_active_ts) VALUES ('555', 'active', 620, 900, 900)"
            )
            r.remember_ads(self.conn, [ad], now=950)
            r.mark_unavailable(self.conn, '555', 1000, 'http_404')

        self.assertEqual(self.conn.execute("SELECT state FROM feed_inbox WHERE ad_id='555'").fetchone()[0], 'done')
        self.assertEqual(self.conn.execute("SELECT last_active_ts FROM lot_history WHERE ad_id='555'").fetchone()[0], 950)

        # Lagging search cache 30s later with rotated account_id must not re-queue or alter last_active_ts.
        with self.conn:
            r.remember_ads(self.conn, [dict(ad, account_id='tok_2')], now=1030)
        self.assertEqual(self.conn.execute("SELECT state FROM feed_inbox WHERE ad_id='555'").fetchone()[0], 'done')
        self.assertEqual(self.conn.execute("SELECT last_active_ts FROM lot_history WHERE ad_id='555'").fetchone()[0], 950)

        # Substantive edit (price drop or bump) immediately re-queues even within cooldown.
        with self.conn:
            r.remember_ads(self.conn, [dict(ad, account_id='tok_3', price_byn='58000')], now=1045)
        self.assertEqual(self.conn.execute("SELECT state FROM feed_inbox WHERE ad_id='555'").fetchone()[0], 'pending')
        r.finish_ad(self.conn, '555', now=1046)

        # Silent reactivation after cooldown expires also re-queues for verification.
        with self.conn:
            r.remember_ads(self.conn, [dict(ad, account_id='tok_4', price_byn='58000')], now=1000 + r.UNAVAILABLE_RECHECK_COOLDOWN + 5)
        self.assertEqual(self.conn.execute("SELECT state FROM feed_inbox WHERE ad_id='555'").fetchone()[0], 'pending')

    def test_compare_history_strict_default_vs_safe_revision_compaction(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO lot_history(ad_id, status, last_seen_price, first_seen_ts, last_seen_ts) VALUES ('1', 'active', 500, 100, 200)"
            )
            self.conn.execute(
                "INSERT INTO ml_ads(ad_id, status, price_byn, first_seen_ts, last_seen_ts) VALUES ('1', 'active', 500, 100, 200)"
            )
            self.conn.execute("INSERT INTO price_history(ad_id, price_byn, ts, source) VALUES ('1', 500, 100, 'item')")
            self.conn.execute(
                "INSERT INTO availability_history(ad_id, observed_ts, last_active_ts, observation, evidence) VALUES ('1', 150, 100, 'unavailable', 'http_404')"
            )
            self.conn.execute(
                "INSERT INTO notification_outbox(event_key, ad_id, price, payload, state, created_ts, sent_ts, message_id) VALUES ('1:50000', '1', 500, '{\"text\":\"ok\"}', 'sent', 100, 105, 777)"
            )
            p1 = json.dumps(make_kufar_ad(ad_id='1', account_id='a1', price_byn='50000'), sort_keys=True)
            p2 = json.dumps(make_kufar_ad(ad_id='1', account_id='a2', price_byn='50000'), sort_keys=True)
            p3 = json.dumps(make_kufar_ad(ad_id='1', account_id='a3', price_byn='48000'), sort_keys=True)
            self.conn.execute("INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('1', 'feed', 'raw1', 100, ?)", (p1,))
            self.conn.execute("INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('1', 'feed', 'raw2', 130, ?)", (p2,))
            self.conn.execute("INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('1', 'feed', 'raw3', 160, ?)", (p3,))

        baseline = self.root / 'baseline.db'
        with st.readonly(self.db_path) as src, closing(sqlite3.connect(baseline)) as dst:
            src.backup(dst)

        # Removing only the false duplicate (id=2) is blocked in default strict mode, allowed in compaction mode.
        with self.conn:
            self.conn.execute('DELETE FROM ad_revisions WHERE id=2')
        with self.assertRaises(st.StateError):
            st.compare_history(baseline, self.db_path)
        st.compare_history(baseline, self.db_path, allow_revision_compaction=True)

        # Removing a substantive revision (id=3, price=48000) MUST fail even in allow_revision_compaction=True!
        bad_substantive = self.root / 'bad_sub.db'
        with st.readonly(self.db_path) as src, closing(sqlite3.connect(bad_substantive)) as dst:
            src.backup(dst)
        with closing(sqlite3.connect(bad_substantive)) as c, c:
            c.execute('DELETE FROM ad_revisions WHERE id=3')
        with self.assertRaises(st.StateError):
            st.compare_history(baseline, bad_substantive, allow_revision_compaction=True)

        # Tampering with a sent notification in notification_outbox MUST fail!
        bad_outbox = self.root / 'bad_outbox.db'
        with st.readonly(self.db_path) as src, closing(sqlite3.connect(bad_outbox)) as dst:
            src.backup(dst)
        with closing(sqlite3.connect(bad_outbox)) as c, c:
            c.execute("UPDATE notification_outbox SET message_id=999 WHERE event_key='1:50000'")
        with self.assertRaises(st.StateError):
            st.compare_history(baseline, bad_outbox, allow_revision_compaction=True)

    def test_compact_state_dry_run_live_restore_and_lock_protection(self):
        # Populate mixed revisions + all feed_inbox categories
        with self.conn:
            for aid, status, price, unavail_ts in (
                ('unchanged_active', 'active', 620.0, None),
                ('unchanged_ignored', 'ignored', 620.0, None),
                ('dead_after_obs', 'unavailable', 620.0, 2000),
                ('reappeared_after_unavail', 'unavailable', 620.0, 1200),
                ('graveyard_drop', 'active', 580.0, None),
                ('retrying_ad', 'active', 620.0, None),
            ):
                self.conn.execute(
                    "INSERT INTO lot_history(ad_id, status, last_seen_price, first_seen_ts, last_seen_ts, unavailable_detected_ts) VALUES (?, ?, ?, 1000, 1500, ?)",
                    (aid, status, price, unavail_ts),
                )
                self.conn.execute(
                    "INSERT INTO ml_ads(ad_id, status, price_byn, first_seen_ts, last_seen_ts, unavailable_detected_ts) VALUES (?, ?, ?, 1000, 1500, ?)",
                    (aid, status, price, unavail_ts),
                )
            self.conn.execute(
                "INSERT INTO availability_history(ad_id, observed_ts, last_active_ts, observation, evidence) VALUES ('dead_after_obs', 2000, 1500, 'unavailable', 'http_404')"
            )
            self.conn.execute("INSERT INTO price_history(ad_id, price_byn, ts, source) VALUES ('unchanged_active', 620.0, 1000, 'item')")
            self.conn.execute(
                "INSERT INTO notification_outbox(event_key, ad_id, price, payload, state, created_ts, sent_ts, message_id) VALUES ('unchanged_active:62000', 'unchanged_active', 620, '{}', 'sent', 1000, 1010, 11)"
            )

            # Insert legacy raw-hash duplicate revisions + real revision
            for idx in range(5):
                ad_feed = make_kufar_ad(ad_id='unchanged_active', account_id=f'f_{idx}', price_byn='62000')
                raw_f = json.dumps(ad_feed, sort_keys=True, ensure_ascii=False)
                self.conn.execute(
                    "INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('unchanged_active', 'feed', ?, ?, ?)",
                    (f'legacy_fp_f_{idx}', 1000 + idx * 10, raw_f),
                )
                ad_det = dict(ad_feed, body='Отличное состояние')
                raw_d = json.dumps(ad_det, sort_keys=True, ensure_ascii=False)
                self.conn.execute(
                    "INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('unchanged_active', 'detail', ?, ?, ?)",
                    (f'legacy_fp_d_{idx}', 1005 + idx * 10, raw_d),
                )

            # Detail for unchanged_ignored, graveyard_drop, reappeared_after_unavail
            for aid in ('unchanged_ignored', 'graveyard_drop', 'reappeared_after_unavail'):
                det = make_kufar_ad(ad_id=aid, account_id='det_tok', price_byn='62000', body='Текст')
                self.conn.execute(
                    "INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES (?, 'detail', 'det_fp', 1100, ?)",
                    (aid, json.dumps(det, sort_keys=True, ensure_ascii=False)),
                )
            # Graveyard refresh after detail for graveyard_drop
            drop_ad = make_kufar_ad(ad_id='graveyard_drop', account_id='ref_tok', price_byn='58000')
            self.conn.execute(
                "INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('graveyard_drop', 'detail_refresh', 'ref_fp', 1300, ?)",
                (json.dumps(drop_ad, sort_keys=True, ensure_ascii=False),),
            )

            # Seed feed_inbox rows
            inbox_seeds = [
                ('unseen_fresh', make_kufar_ad(ad_id='unseen_fresh'), 'pending', 0, None, 1400),
                ('unchanged_active', make_kufar_ad(ad_id='unchanged_active', account_id='later'), 'pending', 0, None, 1400),
                ('unchanged_ignored', make_kufar_ad(ad_id='unchanged_ignored', account_id='later'), 'pending', 0, None, 1400),
                ('dead_after_obs', make_kufar_ad(ad_id='dead_after_obs', account_id='old'), 'pending', 0, None, 1400),
                ('reappeared_after_unavail', make_kufar_ad(ad_id='reappeared_after_unavail', account_id='re'), 'pending', 0, None, 1500),
                ('graveyard_drop', drop_ad, 'pending', 0, None, 1300),
                ('retrying_ad', make_kufar_ad(ad_id='retrying_ad'), 'pending', 1, 'RetryAd:details_unavailable', 1400),
            ]
            for aid, obj, st_val, att, err, obs in inbox_seeds:
                self.conn.execute(
                    "INSERT INTO feed_inbox(ad_id, payload, fingerprint, state, attempts, last_error, observed_ts, priority_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (aid, json.dumps(obj, sort_keys=True, ensure_ascii=False), f'old_{aid}', st_val, att, err, obs, obs),
                )

        self.conn.close()

        # 1. Dry-run is strictly read-only
        sha_before = st.sha256(self.db_path)
        dry = cs.compact_database(self.db_path, self.settings_path, self.root / 'snaps', dry_run=True)
        self.assertEqual(st.sha256(self.db_path), sha_before)
        self.assertEqual(dry['plan']['ad_revisions_before'], 14)
        self.assertEqual(dry['plan']['ad_revisions_after'], 6)
        self.assertEqual(dry['plan']['feed_inbox_false_pending_cleaned'], 3)

        # 2. Lock protection blocks compaction if runner holds DB lock
        with instance_lock(str(self.db_path) + '.lock'):
            with self.assertRaises(OSError):
                cs.compact_database(self.db_path, self.settings_path, self.root / 'snaps', dry_run=False)

        # 3. Live compaction creates verified pre/post snapshots and preserves history
        live = cs.compact_database(self.db_path, self.settings_path, self.root / 'snaps', dry_run=False)
        self.assertTrue(live['immutable_history_verified'])
        self.assertEqual(live['counts_after']['ad_revisions'], 6)

        pre_dir = self.root / 'restored_pre'
        post_dir = self.root / 'restored_post'
        st.install_snapshot(live['pre_snapshot']['path'], pre_dir / 'sniper.db', pre_dir / 'settings.json')
        st.install_snapshot(live['post_snapshot']['path'], post_dir / 'sniper.db', post_dir / 'settings.json')
        st.compare_history(pre_dir / 'sniper.db', post_dir / 'sniper.db', allow_revision_compaction=True)

        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        states = dict(self.conn.execute('SELECT ad_id, state FROM feed_inbox').fetchall())
        self.assertEqual(states['unchanged_active'], 'done')
        self.assertEqual(states['unchanged_ignored'], 'done')
        self.assertEqual(states['dead_after_obs'], 'done')
        self.assertEqual(states['unseen_fresh'], 'pending')
        self.assertEqual(states['reappeared_after_unavail'], 'pending')
        self.assertEqual(states['graveyard_drop'], 'pending')
        self.assertEqual(states['retrying_ad'], 'pending')

        # Monotonic AUTOINCREMENT sequence preserved
        with self.conn:
            self.conn.execute(
                "INSERT INTO ad_revisions(ad_id, source, fingerprint, observed_ts, payload) VALUES ('new_ad', 'feed', 'fp_new', 3000, '{}')"
            )
        new_id = self.conn.execute("SELECT id FROM ad_revisions WHERE ad_id='new_ad'").fetchone()[0]
        self.assertGreater(new_id, 14)

    def test_private_storage_readiness_and_workflow_guard_are_readonly(self):
        workflow_file = Path(__file__).resolve().parents[1] / '.github' / 'workflows' / 'sniper.yml'
        wf_info = st.check_workflow_artifact_guard(workflow_file)
        self.assertTrue(wf_info['recovery_artifact_guarded'])

        # Unguarded workflow must be rejected
        bad_wf = self.root / 'bad_sniper.yml'
        bad_wf.write_text('steps:\n  - uses: actions/upload-artifact@v4\n', encoding='utf-8')
        with self.assertRaises(st.StateError):
            st.check_workflow_artifact_guard(bad_wf)

        # Public code repo or public visibility must be rejected
        with self.assertRaises(st.StateError):
            st.check_private_storage_readiness(PrivateStoreMock(repo='debon25/snipser', private=True), workflow_path=workflow_file)
        with self.assertRaises(st.StateError):
            st.check_private_storage_readiness(PrivateStoreMock(repo='debon25/snipser-state', private=False), workflow_path=workflow_file)

        # Empty private release passes pre-seed, fails cutover until snapshot is committed
        store = PrivateStoreMock(repo='debon25/snipser-state', private=True)
        pre_res = st.check_private_storage_readiness(store, workflow_path=workflow_file, stage='pre-seed')
        self.assertTrue(pre_res['ready'])
        self.assertEqual(store.uploads_attempted, 0)
        with self.assertRaises(st.StateError):
            st.check_private_storage_readiness(store, workflow_path=workflow_file, stage='cutover')

        # Seed a verified snapshot into the mock store, then run cutover + verify_restore
        with self.conn:
            self.conn.execute("INSERT INTO lot_history(ad_id, status, last_seen_price) VALUES ('10', 'active', 400)")
            self.conn.execute("INSERT INTO ml_ads(ad_id, status, price_byn) VALUES ('10', 'active', 400)")
            self.conn.execute("INSERT INTO price_history(ad_id, price_byn, ts) VALUES ('10', 400, 1000)")
        archive = st.make_snapshot(self.db_path, self.settings_path, self.root / 'seed_out')
        st.publish(store, archive)
        uploads_before_check = store.uploads_attempted

        cutover_res = st.check_private_storage_readiness(
            store,
            workflow_path=workflow_file,
            stage='cutover',
            verify_restore=True,
        )
        self.assertTrue(cutover_res['ready'])
        self.assertEqual(cutover_res['verified_restore_archive'], archive.name)
        self.assertEqual(cutover_res['verified_restore_counts']['lot_history'], 1)
        self.assertEqual(store.uploads_attempted, uploads_before_check)

        # Unfinished shift marker blocks readiness
        store.files['sniper-run-999-1.start.json'] = b'{}'
        with self.assertRaises(st.StateError):
            st.check_private_storage_readiness(store, workflow_path=workflow_file, stage='cutover')

    def test_gh_release_transfer_timeout_and_extract_space_guard(self):
        gh = st.GhRelease('debon25/snipser-state', api_timeout=45, transfer_timeout=720)
        seen_timeouts = []

        def fake_subproc(cmd, capture_output, text, timeout):
            seen_timeouts.append((tuple(cmd[1:3]), timeout))
            return Mock(returncode=0, stdout='{"private": true}', stderr='')

        with patch('subprocess.run', side_effect=fake_subproc):
            gh.is_private()
            gh.upload('dummy.zip')
            gh.download('dummy.zip', self.root)
        self.assertEqual(seen_timeouts[0], (('api', 'repos/debon25/snipser-state'), 45))
        self.assertEqual(seen_timeouts[1][1], 720)
        self.assertEqual(seen_timeouts[2][1], 720)

        archive = st.make_snapshot(self.db_path, self.settings_path, self.root / 'space_snaps')
        with patch('shutil.disk_usage', return_value=Mock(free=1024)):
            with self.assertRaises(st.StateError):
                st.verify_snapshot(archive, self.root / 'low_space_dest')


if __name__ == '__main__':
    unittest.main(verbosity=2)
