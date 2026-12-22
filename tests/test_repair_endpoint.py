import json

from tests.conftest import (
    EXERCISE_MD,
    SESSION_MD,
    auth_headers,
    content_hash_of,
    post_repo,
    post_session,
)


def repair(client, kind, rel, raw, record_id=None):
    envelope = {
        "relPath": rel,
        "contentHash": content_hash_of(raw),
        "appVersion": "test",
        "clientSentAt": "2026-12-22T00:00:00Z",
    }
    if record_id is not None:
        envelope["sessionId"] = record_id
    return client.post(
        f"/v1/repair/{kind}",
        data={"envelope": json.dumps(envelope)},
        files={"file": ("record.md", raw, "application/octet-stream")},
        headers=auth_headers(),
    )


def test_session_repair_creates_missing_file_even_with_receipt(app_client):
    import app.config

    assert post_session(app_client).status_code == 200
    rel = "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    path = app.config.RAW_DIR / rel
    path.unlink()
    response = repair(app_client, "sessions", rel, SESSION_MD.encode(), "3c4d5e6f")
    assert response.status_code == 200
    assert path.read_bytes() == SESSION_MD.encode()


def test_session_repair_never_overwrites_existing_file(app_client):
    import app.config

    assert post_session(app_client).status_code == 200
    rel = "2025/04/2025-04-15_rt-b2c3d4e5_3c4d5e6f.md"
    path = app.config.RAW_DIR / rel
    path.write_bytes(b"newer")
    assert repair(app_client, "sessions", rel, SESSION_MD.encode(), "3c4d5e6f").status_code == 409
    assert path.read_bytes() == b"newer"


def test_session_repair_rejects_ecg_and_traversal_paths(app_client):
    assert repair(app_client, "sessions", "ecg/3c4d5e6f.ecg", b"bad", "3c4d5e6f").status_code == 422
    assert repair(app_client, "sessions", "../outside", b"bad", "3c4d5e6f").status_code == 422


def test_repo_repair_rejects_tombstones_and_existing_conflicts(app_client):
    import app.config

    rel = "exercises/bench-press-ex-a1b2c3d4.md"
    raw = EXERCISE_MD.encode()
    assert post_repo(app_client).status_code == 200
    path = app.config.RAW_DIR / rel
    path.write_bytes(b"server edit")
    assert repair(app_client, "repo", rel, raw).status_code == 409
    assert path.read_bytes() == b"server edit"
    assert post_repo(app_client, None, op="delete").status_code == 200
    assert repair(app_client, "repo", rel, raw).status_code == 409
    assert not path.exists()


def test_readiness_and_weighin_repair_keep_raw_and_index(app_client):
    import app.config
    import app.storage
    from tests.conftest import READINESS_MD, SCALE_WEIGHIN_MD

    for kind, id_key, record_id, rel, raw in [
        ("readiness", "eventId", "a1b2c3d4", "readiness/a1b2c3d4.md", READINESS_MD.encode()),
        (
            "scale-weighins",
            "weighInId",
            "2026-08-05",
            "2026/08/2026-08-05.md",
            SCALE_WEIGHIN_MD.encode(),
        ),
    ]:
        envelope = {
            "relPath": rel,
            "contentHash": content_hash_of(raw),
            "appVersion": "test",
            "clientSentAt": "2026-12-22T00:00:00Z",
            id_key: record_id,
        }
        response = app_client.post(
            f"/v1/repair/{kind}",
            data={"envelope": json.dumps(envelope)},
            files={"file": ("record.md", raw, "text/markdown")},
            headers=auth_headers(),
        )
        assert response.status_code == 200
        assert (app.config.RAW_DIR / rel).read_bytes() == raw
    with app.storage.connect(app.config.DB_PATH) as conn:
        assert conn.execute("SELECT count(*) FROM readiness_events").fetchone()[0] == 1
        assert conn.execute("SELECT sleep_quality FROM readiness_events").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM scale_weighins").fetchone()[0] == 1


def test_ecg_repair_compares_decompressed_bytes(app_client):
    import gzip

    import app.config
    from tests.conftest import build_ecg_bytes

    raw = build_ecg_bytes()
    payload = gzip.compress(raw)
    envelope = {
        "sessionId": "3c4d5e6f",
        "relPath": "ecg/3c4d5e6f.ecg",
        "contentHash": content_hash_of(payload),
        "encoding": "gzip",
        "appVersion": "test",
        "clientSentAt": "2026-12-22T00:00:00Z",
    }
    response = app_client.post(
        "/v1/repair/ecg",
        data={"envelope": json.dumps(envelope)},
        files={"file": ("record.ecg.gz", payload, "application/gzip")},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert (app.config.RAW_DIR / envelope["relPath"]).read_bytes() == raw


def test_repo_repair_rejects_an_oversized_file(app_client, monkeypatch):
    import app.routes

    monkeypatch.setattr(app.routes, "BULK_MAX_TOTAL_BYTES", 4)
    response = repair(app_client, "repo", "exercises/a.md", b"12345")
    assert response.status_code == 413
