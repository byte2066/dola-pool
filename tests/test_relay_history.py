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
