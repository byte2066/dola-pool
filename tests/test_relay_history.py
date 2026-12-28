import sqlite3

import pytest

from scripts.relay_history import classify, media_file, read_only


def sample(**fields):
    return {"model": "doubao-seedance-2.0-fast", "ratio": "9:16", "duration": 5,
            "requested_resolution": "720p", "reference_count": 3, "execution_mode": "chat",
            "status": "failed", **fields}


def test_only_explicit_rejection_releases():
    assert classify(sample()) == "recovering"
    assert classify(sample(validation_status="failed")) == "recovering"
    assert classify(sample(recover_state="watching")) == "recovering"
    assert classify(sample(error="710022004")) == "recovering"
    assert classify(sample(failure_code="710022004")) == "failed"
    assert classify(sample(status="completed")) == "unverified"
    assert classify(sample(status="completed", validation_status="passed")) == "completed"
    assert classify(sample(status="processing")) == "in_flight"


@pytest.mark.parametrize("change", [dict(reference_count=10), dict(reference_count=2),
                                    dict(duration=16), dict(ratio="16:9"), dict(requested_resolution="1080p")])
def test_relay_contract_exclusions(change):
    assert classify(sample(**change)) == "outside_contract"


def test_source_is_read_only_and_media_cannot_follow_symlink(tmp_path):
    source = tmp_path / "tasks.db"
    with pytest.raises(sqlite3.OperationalError):
        read_only(source)
    assert not source.exists()
    source.touch()
    db = read_only(source)
    try:
        with pytest.raises(sqlite3.OperationalError):
            db.execute("CREATE TABLE test(a)")
    finally:
        db.close()
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "x.mp4").symlink_to(source)
    with pytest.raises(ValueError):
        media_file(tmp_path, {"video_url": "/videos/x.mp4", "delivery_status": "downloaded"})


def link_row(**changes):
    return dict(sample(status="completed", validation_status="passed", id="t", delivery_policy="link_only",
                       delivery_status="delivered", video_url="http://localhost/v/t.mp4",
                       video_link="https://fixture.douyinvod.com/v?private", video_link_expires_at=101,
                       finished_at=100, video_size=123, video_duration=5, watermark_status="unknown",
                       require_unwatermarked=False), **changes)


def test_link_replay_is_per_case_and_never_falls_back_to_original(tmp_path):
    from scripts import relay_history as h
    (tmp_path / "fixture-tmp").mkdir()
    (tmp_path / "downloads").mkdir()
    (tmp_path / "downloads" / "t.mp4").write_bytes(b"unrelated")
    assert h.link_receipt(link_row())
    paths = [h.fixture_file(tmp_path, key, 5, create=True) for key in ("a"*16, "b"*16)]
    assert h.digest(paths[0]) != h.digest(paths[1])
    assert h.fixture_file(tmp_path, "a"*16, 5) == paths[0]
    assert all(b"private" not in p.read_bytes() for p in paths)
    with pytest.raises(ValueError):
        media_file(tmp_path, link_row())
    with pytest.raises(ValueError):
        media_file(tmp_path, link_row(delivery_policy="download", delivery_status="downloaded",
                                      video_url="/videos/missing.mp4"))


@pytest.mark.parametrize("changes", [dict(delivery_status="downloaded"), dict(video_link=""),
                                     dict(video_url="/v/other.mp4"), dict(video_link="http://bad.invalid"),
                                     dict(video_link_expires_at=99), dict(video_duration=6),
                                     dict(video_size=0), dict(require_unwatermarked=True),
                                     dict(watermark_status="watermarked"), dict(validation_status="failed")])
def test_link_replay_rejects_inconsistent_receipts(changes):
    from scripts import relay_history as h
    with pytest.raises(ValueError):
        h.link_receipt(link_row(**changes))


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:1/x", "https://fixture.douyinvod.com.example.invalid/v",
    "https://fixture.douyinvod.com:444/v", "https://fixture.douyinvod.com:bad/v",
    "https://fixture.douyinvod.com/", "https://private-token@fixture.douyinvod.com/v",
    "https://[private-token]/v", "https://fixture.douyinvod.com：private-token/v",
])
def test_link_replay_refuses_invalid_sources_without_secrets(url):
    import traceback
    from scripts import relay_history as h
    with pytest.raises(ValueError, match="直链交付回执不完整") as exc:
        h.link_receipt(link_row(video_link=url))
    assert "private-token" not in "".join(traceback.format_exception(exc.value))
