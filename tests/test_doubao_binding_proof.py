"""同一次尝试内，分轮核对上传回显和成片原图证据。无网络、账号或真实素材。"""
import json

import pytest

from dola_pool.generation import doubao_gen as g, doubao_receipts as receipts, doubao_threads
from test_doubao_general_confirmation import Flow, offline, run
from test_doubao_receipts import attached
from test_doubao_threads import bot, chain, parent, recover, video


ORIGINALS = [f"ref{i}" for i in range(4)]
VID = "v0abc"


def detail(refs=ORIGINALS, *, key=347, **changes):
    creation = {"id": key, "gen_detail": json.dumps({"ref_images": [{"uri": k} for k in refs]}), **changes}
    return bot(12, blocks=[{"creation_block": {"creations": [creation]}}])


def finished(key="347", vid=VID):
    card = video(vid=vid)
    item = card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    item["id"] = key
    return card


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("refs,state,reason", [
    (ORIGINALS, "verified", "all_originals_matched"),
    (ORIGINALS[:2], "mismatch", "reference_conflict"),
    (["unrelated"], "mismatch", "reference_conflict"),
    ([], "unknown", "details_missing"),
])
def test_delegated_details_before_vid(tmp_path, monkeypatch, resume, refs, state, reason):
    first = chain(detail(refs))
    last = chain(finished())
    main = chain(attached(*ORIGINALS), parent())
    dp = Flow([main], [first, last])
    if resume:
        watch = doubao_threads.Delegation()
        recover(dp, tmp_path, monkeypatch, reference_count=4, delegation=watch)
        result = recover(dp, tmp_path, monkeypatch, reference_count=4, delegation=watch)
    else:
        result = run(dp, tmp_path, monkeypatch)
    report = result["doubao_receipt"]
    assert (report["binding"], report["binding_reason"]) == (state, reason)
    assert report["echo_order"] == ("unverified" if resume else "same")
    assert report["echo_count"] == 4 and report["delegated"]
    assert bool(result["validation_error"]) == (state == "mismatch")
    assert len(dp.downloaded) == 1 and not dp.replies and dp.submits == int(not resume)
    assert not any(value in json.dumps(report) for value in (VID, "unrelated", *ORIGINALS))


def receipt():
    current = receipts.Receipt()
    current.expect(ORIGINALS, 4)
    current.upload_order = ORIGINALS
    return current


@pytest.mark.parametrize("late", [False, True])
def test_main_detail_and_vid_may_arrive_in_either_order(late):
    current = receipt()
    first, second = (finished(), detail()) if late else (detail(), finished())
    first["thread_id"] = "0"
    state = current.observe([first], [], False, VID if late else "")
    assert state["binding"] == ("unknown" if late else "pending")
    assert current.observe([second], [], False, VID)["binding"] == "verified"
    assert current.observe([finished()], [], False, VID)["binding"] == "verified"
    # 重启没有原图证据，不能沿用成功摘要。
    restored = receipts.Receipt()
    restored.restore(current.report)
    restored.expect(ORIGINALS, 4)
    assert restored.observe([finished()], [], False, VID)["binding"] == "unknown"


@pytest.mark.parametrize("first", [
    dict(detail(), conversation_id="another"), dict(detail(), thread_id="other"), detail(key="different"),
    detail(key=None), detail(key=0), detail(key={"wrong": "shape"}), detail(image={"uri": "poster"}),
    detail(video={"vid": "foreign", "video_model": {"vid": VID}}), dict(detail(), user_type=1),
    dict(detail(), ext={"is_finish": "0"}), detail(video={"video_model": "broken"}),
])
def test_unrelated_details_never_certify_a_video(first):
    current = receipt()
    current.observe([first], [], False)
    assert current.observe([finished()], [], False, VID)["binding"] == "unknown"
    assert not current.error()


def test_two_video_owners_make_shared_details_ambiguous():
    current = receipt()
    current.observe([detail(), finished(vid="foreign")], [], False)
    result = current.observe([finished()], [], False, VID)
    assert result["binding"] == "unknown" and result["binding_reason"] == "details_unreadable"
    assert not current.error()


def test_conflicting_early_details_survive_later_full_list():
    current = receipt()
    current.observe([detail(ORIGINALS[:2])], [], False)
    current.observe([detail(ORIGINALS[2:])], [], False)
    result = current.observe([detail(), finished()], [], False, VID)
    assert result["binding"] == "mismatch" and result["matched"] == 2 and current.error()


def test_partial_stream_does_not_override_complete_pre_video_detail():
    current = receipt()
    incomplete = detail(ORIGINALS[:2])
    incomplete["content_block"][0]["is_finish"] = False
    current.observe([incomplete], [], False)
    current.observe([detail(video={"vid": ""})], [], False)
    assert current.observe([finished()], [], False, VID)["binding"] == "verified"


@pytest.mark.parametrize("entries", [
    [{"thumb": {"uri": value}} for value in ORIGINALS],
    [{"uri": value} for value in ORIGINALS] + [{"uri": None}],
    [{"image": {"uri": value}, "image_ori": {"uri": "conflict"}} for value in ORIGINALS],
    {"items": [{"uri": value} for value in ORIGINALS]},
])
def test_malformed_or_thumbnail_fields_do_not_establish_binding(entries):
    current = receipt()
    current.observe([detail(gen_detail={"ref_resources": entries})], [], False)
    report = current.observe([finished()], [], False, VID)
    assert report["binding"] == "unknown" and report["binding_reason"] == "details_unreadable"
    assert not current.error()


@pytest.mark.parametrize("known,state", [("ref0", "unknown"), ("foreign", "mismatch")])
def test_malformed_field_preserves_positive_evidence_of_foreign_resource(known, state):
    watch = doubao_threads.Delegation()
    watch.receipt.expect(set(), 4)
    observe(watch, detail([known, ""]), finished())
    result = observe(watch, attached(*ORIGINALS), finished())
    assert result["binding"] == state and result["unreadable"]
    assert bool(watch.receipt.error()) == (state == "mismatch")


def observe(watch, *rows, vid=VID):
    data = chain(*rows)
    return g._report_receipt(watch, data, g._messages(data), vid)


@pytest.mark.parametrize("values,order", [
    (ORIGINALS[:2], "incomplete"), (ORIGINALS + [""], "incomplete"),
    (ORIGINALS + ["ref0"], "duplicate"), (ORIGINALS[::-1], "reordered"),
    (["other", *ORIGINALS[1:]], "different"),
])
def test_direct_upload_conflicts_stay_scoped_and_sticky(values, order):
    watch = doubao_threads.Delegation()
    watch.receipt = receipt()
    report = observe(watch, attached(*values), vid="")
    assert report["binding_reason"] == "echo_conflict"
    assert report["echo_order"] == order and report["echo_count"] == len(values)
    restored = doubao_threads.Delegation()
    restored.receipt.restore(report)
    restored.receipt.expect(set(), 4)
    report = observe(restored, attached(*ORIGINALS), detail(), finished())
    assert report["binding"] == "mismatch" and report["echo_order"] == order
    assert restored.receipt.error()


def test_partial_recovery_echo_never_shrinks_originals_or_combines_snapshots():
    watch = doubao_threads.Delegation()
    watch.receipt.expect(set(), 4)
    first = observe(watch, attached(*ORIGINALS[:2]), detail(), finished())
    assert first["binding_reason"] == "originals_missing" and first["expected"] == 4
    assert first["echo_order"] == "incomplete" and not watch.receipt.error()
    assert observe(watch, attached(*ORIGINALS[2:]), finished())["binding"] == "unknown"
    assert observe(watch, attached(*ORIGINALS, "ref1"), finished())["binding"] == "unknown"
    final = observe(watch, attached(*ORIGINALS), finished())
    assert final["binding"] == "verified" and final["echo_order"] == "unverified"
    assert not watch.receipt.error()


def test_restart_does_not_reuse_summary_or_accept_unknown_attachment_source():
    watch = doubao_threads.Delegation()
    watch.receipt.restore({"expected": 4, "binding": "verified", "echo_order": "same"})
    report = observe(watch, dict(attached(*ORIGINALS), user_type=0), detail(), finished())
    assert report["binding"] == "unknown" and report["echo_order"] == "unknown"
    partial = observe(watch, attached(*ORIGINALS[:2]), finished())
    assert partial["expected"] == 4 and partial["binding_reason"] == "originals_missing"
    assert observe(watch, attached(*ORIGINALS), finished())["binding"] == "verified"
    assert observe(watch, attached(*ORIGINALS, ""), finished())["binding"] == "unknown"
    assert not watch.receipt.error()


@pytest.mark.parametrize("saved_count,submitted", [(2, 4), (2, 0), (4, 2)])
@pytest.mark.parametrize("actual", [ORIGINALS, ORIGINALS[:2]])
def test_recovery_order_count_precedes_stale_summary(tmp_path, monkeypatch, saved_count, submitted, actual):
    watch = doubao_threads.Delegation()
    watch.receipt.restore(dict(expected=saved_count, submitted_count=submitted, binding="verified"))
    dp = Flow([chain(attached(*actual), detail(actual), finished())], [])
    result = recover(dp, tmp_path, monkeypatch, delegation=watch, reference_count=4)
    report = result["doubao_receipt"]
    assert report["expected"] == 4 and report["count_conflict"]
    assert report["binding"] == "unknown" and report["binding_reason"] == "originals_missing"
    assert not dp.submits and not dp.replies and not result["validation_error"]


@pytest.mark.parametrize("messages", [
    [attached(*ORIGINALS[:2]), dict(attached(*ORIGINALS[2:]), message_id="next", index_in_conv=2)],
    [dict(attached(*ORIGINALS), thread_id="not-main")],
    [dict(attached(*ORIGINALS), is_finish=0)],
    [dict(attached(*ORIGINALS), ext={"is_finish": False})],
])
def test_recovery_requires_one_complete_main_user_message(messages):
    watch = doubao_threads.Delegation()
    watch.receipt.expect(set(), 4)
    report = observe(watch, *messages, detail(), finished())
    assert not watch.receipt.expected
    assert report["binding"] == "unknown" and report["binding_reason"] == "originals_missing"
    assert not watch.receipt.error()


@pytest.mark.parametrize("incomplete", ["raw", "ext", "block", "item", "detail", "creation"])
def test_incomplete_cards_cannot_supply_or_contradict_binding(incomplete):
    for with_video in (False, True):
        current = receipt()
        refs = ORIGINALS[:2] if with_video else ORIGINALS
        row = detail(refs, video={"vid": VID} if with_video else {})
        block = row["content_block"][0]
        item = block["content"]["creation_block"]["creations"][0]
        content = json.loads(item["gen_detail"])
        if incomplete == "creation":
            row = bot(15, user_creation={"347": {"ref_content": content}}, is_finish="0")
        elif incomplete == "detail":
            item["gen_detail"] = dict(content, is_finish=0)
        else:
            {"raw": row, "ext": row["ext"], "block": block, "item": item}[incomplete]["is_finish"] = 0
        current.observe([row], [], False, VID if with_video else "")
        report = current.observe([finished()], [], False, VID)
        assert report["binding"] == "unknown" and not current.error()


@pytest.mark.parametrize("video_model", [
    {"vid": VID, "video_id": "other"},
    {"vid": VID, "video_model": {"videoId": "other"}},
    {"video_model": json.dumps({"VideoID": VID, "videoId": "other"})},
])
def test_conflicting_video_aliases_cannot_seed_cross_poll_or_inline_verification(video_model):
    current = receipt()
    first = current.observe([detail(video=video_model)], [], False, VID)
    assert first["binding"] == "unknown"
    assert current.observe([finished()], [], False, VID)["binding"] == "unknown"
    assert not current.error()
