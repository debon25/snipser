"""Reversible offline deduplication of false ad_revisions and stale feed_inbox entries.

- --dry-run opens the database strictly read-only and reports exact counts without writes.
- Live local mode acquires the singleton database lock, writes a verified snapshot BEFORE
  compaction, deduplicates ad_revisions by canonical payload fingerprint (preserving the
  earliest observation and every substantively new revision), marks unchanged already-processed
  feed_inbox entries as done while keeping genuinely unprocessed/changed/retrying entries
  pending, runs VACUUM INTO a clean SQLite file, verifies full immutable history via
  compare_history(..., allow_revision_compaction=True), atomically replaces the DB, and
  creates a verified snapshot AFTER compaction.
"""
import argparse
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from locking import instance_lock
from reliability import _canonical_images, payload_fingerprint
from state_store import StateError, compare_history, describe_db, make_snapshot, readonly, sha256


def _shared_inbox_detail_equal(inbox_obj, detail_obj):
    return (
        str(inbox_obj.get('price_byn') or '') == str(detail_obj.get('price_byn') or '')
        and (inbox_obj.get('subject') or '').strip() == (detail_obj.get('subject') or '').strip()
        and str(inbox_obj.get('list_time') or '') == str(detail_obj.get('list_time') or '')
        and _canonical_images(inbox_obj.get('images')) == _canonical_images(detail_obj.get('images'))
    )


def analyze_compaction(conn):
    """Scan read-only connection and compute exact revision & inbox compaction plan."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    # 1. Analyze ad_revisions: keep earliest (observed_ts, id) per (ad_id, source, canonical_fp).
    winners = {}  # (ad_id, source, canon_fp) -> (observed_ts, id)
    total_revisions_by_source = Counter()
    latest_detail_meta = {}  # ad_id -> (observed_ts, id)
    latest_refresh_ts = {}  # ad_id -> max_observed_ts

    if 'ad_revisions' in tables:
        for rid, ad_id, source, obs_ts, payload in conn.execute(
            'SELECT id, ad_id, source, observed_ts, payload FROM ad_revisions'
        ):
            total_revisions_by_source[source] += 1
            canon_fp = payload_fingerprint(json.loads(payload), ad_id=ad_id)
            key = (ad_id, source, canon_fp)
            cand = (obs_ts, rid)
            prev = winners.get(key)
            if prev is None or cand < prev:
                winners[key] = cand

            if source == 'detail':
                prev_det = latest_detail_meta.get(ad_id)
                if prev_det is None or cand > prev_det:
                    latest_detail_meta[ad_id] = cand
            elif source == 'detail_refresh':
                prev_ref = latest_refresh_ts.get(ad_id, 0)
                if obs_ts > prev_ref:
                    latest_refresh_ts[ad_id] = obs_ts

    keep_revisions = {}  # id -> canon_fp
    kept_revisions_by_source = Counter()
    for (ad_id, source, canon_fp), (_obs_ts, rid) in winners.items():
        keep_revisions[rid] = canon_fp
        kept_revisions_by_source[source] += 1

    # 2. Analyze feed_inbox false pending entries.
    inbox_before = Counter()
    inbox_after = Counter()
    inbox_updates = {}  # ad_id -> (new_state, canon_fp, reason_or_none)
    false_pending_reasons = Counter()

    if 'feed_inbox' in tables:
        ml_status = (
            dict(conn.execute('SELECT ad_id, status FROM ml_ads').fetchall())
            if 'ml_ads' in tables
            else {}
        )
        lot_info = {}
        if 'lot_history' in tables:
            lot_cols = {r[1] for r in conn.execute('PRAGMA table_info(lot_history)')}
            unavail_expr = 'unavailable_detected_ts' if 'unavailable_detected_ts' in lot_cols else 'NULL'
            for ad_id, status, last_price, unavail_ts in conn.execute(
                f'SELECT ad_id, status, last_seen_price, {unavail_expr} FROM lot_history'
            ):
                lot_info[ad_id] = (status, last_price, int(unavail_ts or 0))

        confirmed_unavail_ts = {}
        if 'availability_history' in tables:
            for ad_id, max_obs in conn.execute(
                "SELECT ad_id, MAX(observed_ts) FROM availability_history WHERE observation='unavailable' GROUP BY ad_id"
            ):
                confirmed_unavail_ts[ad_id] = int(max_obs or 0)

        for ad_id, payload, state, attempts, last_error, observed_ts in conn.execute(
            'SELECT ad_id, payload, state, attempts, last_error, observed_ts FROM feed_inbox'
        ):
            inbox_before[state] += 1
            inbox_obj = json.loads(payload)
            canon_fp = payload_fingerprint(inbox_obj, ad_id=ad_id)
            new_state = state
            reason = None

            if (
                state == 'pending'
                and int(attempts or 0) == 0
                and last_error is None
                and ad_id in ml_status
                and ad_id in lot_info
            ):
                l_status, l_price, l_unavail_ts = lot_info[ad_id]
                m_status = ml_status[ad_id]
                det_meta = latest_detail_meta.get(ad_id)

                if det_meta is not None:
                    det_obs_ts, det_id = det_meta
                    ref_ts = latest_refresh_ts.get(ad_id, 0)
                    if ref_ts <= det_obs_ts:
                        det_row = conn.execute(
                            'SELECT payload FROM ad_revisions WHERE id=?', (det_id,)
                        ).fetchone()
                        det_obj = json.loads(det_row[0]) if det_row else {}
                        unavail_ok = (l_status != 'unavailable') or (int(observed_ts or 0) <= l_unavail_ts)
                        active_price_ok = (l_status != 'active') or (
                            abs(int(inbox_obj.get('price_byn') or 0) / 100.0 - float(l_price or 0)) < 0.01
                        )
                        if unavail_ok and active_price_ok and _shared_inbox_detail_equal(inbox_obj, det_obj):
                            new_state = 'done'
                            reason = f'unchanged_after_v4_detail:{l_status}'

                if (
                    new_state == 'pending'
                    and l_status == 'unavailable'
                    and m_status == 'unavailable'
                    and l_unavail_ts > int(observed_ts or 0)
                    and confirmed_unavail_ts.get(ad_id, 0) >= l_unavail_ts
                ):
                    new_state = 'done'
                    reason = 'confirmed_unavailable_after_inbox_observation'

            inbox_after[new_state] += 1
            if reason:
                false_pending_reasons[reason] += 1
            inbox_updates[ad_id] = (new_state, canon_fp, reason)

    total_before = sum(total_revisions_by_source.values())
    total_after = sum(kept_revisions_by_source.values())
    summary = {
        'ad_revisions_before': total_before,
        'ad_revisions_after': total_after,
        'ad_revisions_removed': total_before - total_after,
        'ad_revisions_by_source_before': dict(sorted(total_revisions_by_source.items())),
        'ad_revisions_by_source_after': dict(sorted(kept_revisions_by_source.items())),
        'feed_inbox_before': dict(sorted(inbox_before.items())),
        'feed_inbox_after': dict(sorted(inbox_after.items())),
        'feed_inbox_false_pending_cleaned': sum(false_pending_reasons.values()),
        'feed_inbox_cleaned_by_reason': dict(sorted(false_pending_reasons.items())),
    }
    return keep_revisions, inbox_updates, summary


def _apply_compaction_to_staged_db(work_db, vacuumed_db, keep_revisions, inbox_updates):
    with closing(sqlite3.connect(work_db)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with conn:
            if 'ad_revisions' in tables:
                max_seq = 0
                if 'sqlite_sequence' in tables:
                    seq_row = conn.execute(
                        "SELECT seq FROM sqlite_sequence WHERE name='ad_revisions'"
                    ).fetchone()
                    if seq_row and seq_row[0] is not None:
                        max_seq = int(seq_row[0])
                max_id_row = conn.execute('SELECT MAX(id) FROM ad_revisions').fetchone()
                if max_id_row and max_id_row[0] is not None:
                    max_seq = max(max_seq, int(max_id_row[0]))

                conn.execute('DROP TABLE IF EXISTS ad_revisions_compacted')
                conn.execute("""
                    CREATE TABLE ad_revisions_compacted (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ad_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        observed_ts INTEGER NOT NULL,
                        payload TEXT NOT NULL,
                        UNIQUE(ad_id, source, fingerprint)
                    )
                """)
                batch = []
                for rid, ad_id, source, obs_ts, payload in conn.execute(
                    'SELECT id, ad_id, source, observed_ts, payload FROM ad_revisions ORDER BY id'
                ):
                    canon_fp = keep_revisions.get(rid)
                    if canon_fp is None:
                        continue
                    batch.append((rid, ad_id, source, canon_fp, obs_ts, payload))
                    if len(batch) >= 5000:
                        conn.executemany(
                            'INSERT INTO ad_revisions_compacted(id, ad_id, source, fingerprint, observed_ts, payload) VALUES (?,?,?,?,?,?)',
                            batch,
                        )
                        batch.clear()
                if batch:
                    conn.executemany(
                        'INSERT INTO ad_revisions_compacted(id, ad_id, source, fingerprint, observed_ts, payload) VALUES (?,?,?,?,?,?)',
                        batch,
                    )
                    batch.clear()

                conn.execute('DROP TABLE ad_revisions')
                conn.execute('ALTER TABLE ad_revisions_compacted RENAME TO ad_revisions')
                conn.execute('CREATE INDEX IF NOT EXISTS idx_revisions_ad_time ON ad_revisions(ad_id, observed_ts)')
                if max_seq > 0:
                    conn.execute(
                        "UPDATE sqlite_sequence SET seq=? WHERE name='ad_revisions'", (max_seq,)
                    )

            if 'feed_inbox' in tables and inbox_updates:
                upd_batch = [
                    (new_state, canon_fp, ad_id)
                    for ad_id, (new_state, canon_fp, _reason) in inbox_updates.items()
                ]
                conn.executemany(
                    'UPDATE feed_inbox SET state=?, fingerprint=? WHERE ad_id=?',
                    upd_batch,
                )

        # Defragment and reclaim free pages into a brand-new database file.
        escaped_target = str(vacuumed_db).replace("'", "''")
        conn.execute(f"VACUUM INTO '{escaped_target}'")


def compact_database(db, settings=None, output='backups', dry_run=False):
    t_start = time.perf_counter()
    db = Path(db).resolve()
    settings = Path(settings).resolve() if settings else db.parent / 'settings.json'
    output = Path(output).resolve()

    counts_before = describe_db(db)
    size_before = db.stat().st_size

    if dry_run:
        t_scan = time.perf_counter()
        with readonly(db) as conn:
            _, _, plan = analyze_compaction(conn)
        scan_sec = round(time.perf_counter() - t_scan, 3)
        return {
            'mode': 'dry_run',
            'db_path': str(db),
            'db_size_before_bytes': size_before,
            'counts_before': counts_before,
            'plan': plan,
            'timings_sec': {
                'analyze_sec': scan_sec,
                'total_sec': round(time.perf_counter() - t_start, 3),
            },
        }

    with instance_lock(str(db) + '.lock'):
        if Path(str(db) + '-wal').exists() or Path(str(db) + '-shm').exists():
            raise StateError('SQLite sidecars present; compact only while the database is offline')
        if Path(str(db) + '.restore-in-progress').exists():
            raise StateError('Interrupted restore marker exists; finish recovery before compacting')

        output.mkdir(parents=True, exist_ok=True)
        required_space = size_before * 3 + 100_000_000
        if shutil.disk_usage(output).free < required_space or shutil.disk_usage(db.parent).free < required_space:
            raise StateError('Insufficient free space for reversible compaction and verified snapshots')

        sha_before = sha256(db)

        # 1. Mandatory verified snapshot BEFORE touching the database.
        t0 = time.perf_counter()
        pre_snapshot = make_snapshot(db, settings, output)
        pre_snap_sec = round(time.perf_counter() - t0, 3)
        pre_snap_size = pre_snapshot.stat().st_size
        pre_snap_sha = sha256(pre_snapshot)

        # 2. Analyze read-only and compact into a staged copy before replacing live DB.
        t0 = time.perf_counter()
        with readonly(db) as conn:
            keep_revisions, inbox_updates, plan = analyze_compaction(conn)
        analyze_sec = round(time.perf_counter() - t0, 3)

        with tempfile.TemporaryDirectory(dir=db.parent) as temp:
            temp_dir = Path(temp)
            work_db = temp_dir / 'staged-work.db'
            vacuumed_db = temp_dir / 'staged-compacted.db'

            t0 = time.perf_counter()
            with readonly(db) as source, closing(sqlite3.connect(work_db)) as target:
                source.backup(target)
            _apply_compaction_to_staged_db(work_db, vacuumed_db, keep_revisions, inbox_updates)
            work_db.unlink()
            compact_vacuum_sec = round(time.perf_counter() - t0, 3)

            # 3. Verify integrity and lossless immutable history BEFORE replacing live DB.
            t0 = time.perf_counter()
            counts_after = describe_db(vacuumed_db)
            compare_history(db, vacuumed_db, allow_revision_compaction=True)
            verify_history_sec = round(time.perf_counter() - t0, 3)

            os.replace(vacuumed_db, db)

        size_after = db.stat().st_size
        sha_after = sha256(db)

        # 4. Create verified snapshot AFTER compaction.
        t0 = time.perf_counter()
        post_snapshot = make_snapshot(db, settings, output)
        post_snap_sec = round(time.perf_counter() - t0, 3)
        post_snap_size = post_snapshot.stat().st_size
        post_snap_sha = sha256(post_snapshot)

        return {
            'mode': 'live',
            'db_path': str(db),
            'db_size_before_bytes': size_before,
            'db_size_after_bytes': size_after,
            'db_bytes_saved': size_before - size_after,
            'db_reduction_pct': round((size_before - size_after) / max(1, size_before) * 100.0, 2),
            'db_sha256_before': sha_before,
            'db_sha256_after': sha_after,
            'pre_snapshot': {
                'path': str(pre_snapshot),
                'name': pre_snapshot.name,
                'size_bytes': pre_snap_size,
                'sha256': pre_snap_sha,
            },
            'post_snapshot': {
                'path': str(post_snapshot),
                'name': post_snapshot.name,
                'size_bytes': post_snap_size,
                'sha256': post_snap_sha,
            },
            'zip_bytes_saved': pre_snap_size - post_snap_size,
            'zip_reduction_pct': round((pre_snap_size - post_snap_size) / max(1, pre_snap_size) * 100.0, 2),
            'counts_before': counts_before,
            'counts_after': counts_after,
            'plan': plan,
            'immutable_history_verified': True,
            'timings_sec': {
                'pre_snapshot_sec': pre_snap_sec,
                'analyze_sec': analyze_sec,
                'compact_and_vacuum_sec': compact_vacuum_sec,
                'verify_history_sec': verify_history_sec,
                'post_snapshot_sec': post_snap_sec,
                'total_sec': round(time.perf_counter() - t_start, 3),
            },
        }


def main():
    parser = argparse.ArgumentParser(description='Reversible compaction for Kufar Sniper SQLite state.')
    parser.add_argument('--db', default=os.getenv('DB_FILE', 'sniper.db'))
    parser.add_argument('--settings', default=os.getenv('SETTINGS_FILE', 'settings.json'))
    parser.add_argument('--output', default='backups')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--report')
    args = parser.parse_args()

    report = compact_database(
        db=args.db,
        settings=args.settings,
        output=args.output,
        dry_run=args.dry_run,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered, encoding='utf-8')
    print(rendered)


if __name__ == '__main__':
    try:
        main()
    except (StateError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        raise SystemExit(f'Compaction stopped: {type(exc).__name__}: {exc}')
