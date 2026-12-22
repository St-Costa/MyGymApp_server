import json

from tests.conftest import (
    EXERCISE_MD,
    SESSION_MD,
    auth_headers,
    content_hash_of,
    post_repo,
    post_session,
)


def safe_session(client, raw, base):
    env = {
        "sessionId": "3c4d5e6f",
        "relPath": "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md",
        "contentHash": content_hash_of(raw),
        "baseHash": base,
        "appVersion": "test",
        "clientSentAt": "2026-12-22T00:00:00Z",
    }
    return client.post(
        "/v1/sync-safe/sessions",
        data={"envelope": json.dumps(env)},
        files={"file": ("record.md", raw, "text/markdown")},
        headers=auth_headers(),
    )


def safe_repo(client, raw, base, op="upsert"):
    rel = "exercises/bench-press-ex-a1b2c3d4.md"
    entries = [{"relPath": rel, "op": op, "contentHash": content_hash_of(raw), "baseHash": base}]
    files = {"file_0": ("record.md", raw, "text/markdown")} if op == "upsert" else {}
    return client.post(
        "/v1/sync-safe/repo/bulk",
        data={"envelope": json.dumps(entries)},
        files=files,
        headers=auth_headers(),
    )


def test_conditional_session_update_accepts_baseline_and_rejects_stale_version(app_client):
    import app.config

    original = SESSION_MD.encode()
    edited = original.replace(b"12450.0", b"12451.0")
    assert post_session(app_client, original).status_code == 200
    assert safe_session(app_client, edited, content_hash_of(original)).status_code == 200
    path = app.config.RAW_DIR / "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    assert path.read_bytes() == edited
    response = safe_session(app_client, original, content_hash_of(original))
    assert response.status_code == 409
    assert path.read_bytes() == edited
    assert safe_session(app_client, edited, content_hash_of(original)).status_code == 200


def test_conditional_session_fails_closed_without_baseline_for_existing_file(app_client):
    original = SESSION_MD.encode()
    assert post_session(app_client, original).status_code == 200
    edited = original.replace(b"12450.0", b"12451.0")
    assert safe_session(app_client, edited, "").status_code == 409
    assert safe_session(app_client, original, "").status_code == 200


def test_conditional_repo_upsert_and_delete_reject_stale_hash(app_client):
    import app.config

    original = EXERCISE_MD.encode()
    edited = original.replace(b"chest", b"shoulders")
    assert post_repo(app_client, original).status_code == 200
    assert (
        safe_repo(app_client, edited, content_hash_of(original)).json()["results"][0]["status"]
        == "stored"
    )
    path = app.config.RAW_DIR / "exercises/bench-press-ex-a1b2c3d4.md"
    assert (
        safe_repo(app_client, original, content_hash_of(original)).json()["results"][0]["status"]
        == "error"
    )
    assert (
        safe_repo(app_client, original, content_hash_of(original), "delete").json()["results"][0][
            "status"
        ]
        == "error"
    )
    assert path.read_bytes() == edited


def test_conditional_repo_does_not_resurrect_tombstone(app_client):
    original = EXERCISE_MD.encode()
    assert post_repo(app_client, original).status_code == 200
    assert post_repo(app_client, None, op="delete").status_code == 200
    result = safe_repo(app_client, original, "").json()["results"][0]
    assert result["status"] == "error"
    assert "tombstone" in result["error"]


def test_concurrent_updates_from_same_baseline_cannot_both_win(app_client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    original = SESSION_MD.encode()
    assert post_session(app_client, original).status_code == 200
    first = original.replace(b"12450.0", b"12451.0")
    second = original.replace(b"12450.0", b"12452.0")
    barrier = Barrier(2)

    def send(payload):
        barrier.wait(timeout=5)
        return safe_session(app_client, payload, content_hash_of(original)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(send, [first, second]))
    assert sorted(statuses) == [200, 409]


def test_conditional_sync_rejects_path_through_symlink(app_client, tmp_path):
    import app.config

    outside = tmp_path / "outside"
    outside.mkdir()
    app.config.RAW_DIR.mkdir(parents=True, exist_ok=True)
    (app.config.RAW_DIR / "2025").symlink_to(outside, target_is_directory=True)
    assert safe_session(app_client, SESSION_MD.encode(), "").status_code == 422
    assert list(outside.rglob("*")) == []


def test_conflict_resolution_refuses_a_file_deleted_after_comparison(app_client):
    import app.config

    original = SESSION_MD.encode()
    assert post_session(app_client, original).status_code == 200
    rel = "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    (app.config.RAW_DIR / rel).unlink()
    edited = original.replace(b"12450.0", b"12451.0")
    env = {
        "sessionId": "3c4d5e6f",
        "relPath": rel,
        "contentHash": content_hash_of(edited),
        "baseHash": content_hash_of(original),
        "mustExist": True,
        "appVersion": "test",
        "clientSentAt": "2026-12-22T00:00:00Z",
    }
    response = app_client.post(
        "/v1/sync-safe/sessions",
        data={"envelope": json.dumps(env)},
        files={"file": ("record.md", edited, "text/markdown")},
        headers=auth_headers(),
    )
    assert response.status_code == 409
    assert not (app.config.RAW_DIR / rel).exists()


def test_failed_atomic_replace_keeps_the_previous_raw_file(app_client, monkeypatch):
    import app.config
    import app.ingestion

    original = SESSION_MD.encode()
    edited = original.replace(b"12450.0", b"12451.0")
    assert post_session(app_client, original).status_code == 200
    target = app.config.RAW_DIR / "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    real_replace = app.ingestion.os.replace

    def fail_target(src, dst):
        if str(dst) == str(target):
            raise OSError("simulated disk failure")
        return real_replace(src, dst)

    monkeypatch.setattr(app.ingestion.os, "replace", fail_target)
    assert safe_session(app_client, edited, content_hash_of(original)).status_code == 500
    assert target.read_bytes() == original


def test_manifest_cache_is_invalidated_immediately_by_session_update(app_client):
    from tests.conftest import settle_backup

    original = SESSION_MD.encode()
    edited = original.replace(b"12450.0", b"12451.0")
    assert post_session(app_client, original).status_code == 200
    settle_backup()
    rel = "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    before = app_client.get("/v1/manifest", headers=auth_headers()).json()["files"]
    assert before[rel] == content_hash_of(original)
    assert safe_session(app_client, edited, content_hash_of(original)).status_code == 200
    after = app_client.get("/v1/manifest", headers=auth_headers()).json()["files"]
    assert after[rel] == content_hash_of(edited)


def test_conditional_ecg_uses_raw_baseline_and_rejects_stale_recording(app_client):
    import gzip

    import app.config
    from tests.conftest import build_ecg_bytes, post_ecg

    first = build_ecg_bytes(sample_rate=130)
    second = build_ecg_bytes(sample_rate=125)
    assert post_ecg(app_client, first).status_code == 200

    def send(raw, base):
        payload = gzip.compress(raw)
        env = {
            "sessionId": "3c4d5e6f",
            "relPath": "ecg/3c4d5e6f.ecg",
            "contentHash": content_hash_of(payload),
            "baseHash": base,
            "encoding": "gzip",
            "appVersion": "test",
            "clientSentAt": "2026-12-22T00:00:00Z",
        }
        return app_client.post(
            "/v1/sync-safe/ecg",
            data={"envelope": json.dumps(env)},
            files={"file": ("record.ecg.gz", payload, "application/gzip")},
            headers=auth_headers(),
        )

    assert send(second, content_hash_of(first)).status_code == 200
    assert send(first, content_hash_of(first)).status_code == 409
    assert (app.config.RAW_DIR / "ecg/3c4d5e6f.ecg").read_bytes() == second


def test_explicit_choice_replaces_changed_raw_even_if_database_receipt_is_old(app_client):
    import app.config

    original = SESSION_MD.encode()
    assert post_session(app_client, original).status_code == 200
    target = app.config.RAW_DIR / "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    remote_version = b"server changed independently"
    target.write_bytes(remote_version)
    response = safe_session(app_client, original, content_hash_of(remote_version))
    assert response.status_code == 200
    assert target.read_bytes() == original


def test_explicit_ecg_choice_handles_stale_compressed_receipt(app_client):
    import gzip

    import app.config
    from tests.conftest import build_ecg_bytes, post_ecg

    raw = build_ecg_bytes()
    payload = gzip.compress(raw, mtime=0)
    assert post_ecg(app_client, compressed_override=payload).status_code == 200
    target = app.config.RAW_DIR / "ecg/3c4d5e6f.ecg"
    remote_version = b"server ECG changed"
    target.write_bytes(remote_version)
    env = {
        "sessionId": "3c4d5e6f",
        "relPath": "ecg/3c4d5e6f.ecg",
        "contentHash": content_hash_of(payload),
        "baseHash": content_hash_of(remote_version),
        "encoding": "gzip",
        "mustExist": True,
        "appVersion": "test",
        "clientSentAt": "2026-12-22T00:00:00Z",
    }
    response = app_client.post(
        "/v1/sync-safe/ecg",
        data={"envelope": json.dumps(env)},
        files={"file": ("record.ecg.gz", payload, "application/gzip")},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert target.read_bytes() == raw
