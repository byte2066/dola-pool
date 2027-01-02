"""Local, receipt-based checks for new Fast video jobs. No network calls."""
import hashlib
import json
import time
from collections import Counter
from pathlib import Path

import config
from dola_pool.dialogue import upstream_error
from dola_pool.generation import doubao_receipts

WINDOW_SECONDS = 2 * 60 * 60


class DuplicateContent(Exception):
    """No generation attempt was made for this task."""


def material_key(row, paths):
    # Do not use URLs, thumbnails, filenames, request IDs or the generation account.
    # Never share history between customers behind the same Relay connection.
    if (not row.get("api_key_hash") or row.get("model") != doubao_receipts.FAST_ID
            or (row["api_key_hash"] in config.RELAY_KEY_HASHES and not row.get("relay_subject"))
            or row.get("task_type") != "video" or row.get("reference_count") != len(paths)
            or row.get("requested_mode") == "work" or row.get("conversation_id")
            or row.get("attempt") or row.get("recover_state") == "watching"):
        return None
    fields = [row.get(k) for k in (
        "api_key_hash", "relay_subject", "model", "duration", "ratio", "requested_resolution",
        "requested_mode", "video_count", "reference_source", "prompt_supplement", "doubao_chat_plan",
    )]
    digest = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode())
    for path in paths:
        with Path(path).open("rb") as source:
            digest.update(hashlib.file_digest(source, "sha256").digest())
    return digest.hexdigest()


def confirmed(row):
    """A generic failure, a risk flag or an echoed prompt is not a refusal."""
    if (row.get("video_url") or row.get("video_link") or row.get("doubao_download_vid")
            or row.get("failure_code") == upstream_error.DUPLICATE_CODE
            or doubao_receipts.failure_stage(row) != "generation_failed"):
        return False
    return bool(upstream_error.public_fields(row, "generation_failed")["failure_code"])


def _grams(text):
    return Counter(text[i:i + 3] for i in range(len(text) - 2))


def similar(prompt, recent):
    # Multiset Dice similarity runs in linear time even for long repeated scripts.
    # This signal is never used for rejection.
    if len(prompt) < 3:
        return False
    grams = None
    for prior in recent:
        text = prior["prompt"]
        total = len(text) + len(prompt) - 4
        if 2 * (min(len(text), len(prompt)) - 2) < .9 * total or not confirmed(prior):
            continue
        if grams is None:
            grams = _grams(prompt)
        if 2 * (grams & _grams(text)).total() >= .9 * total:
            return True
    return False


def prepare(store, row, paths, prompt):
    # The DB can clamp very long prompts on custom installations. Truncated
    # inputs must never be used as evidence that two requests were identical.
    if row.get("prompt") != prompt:
        return None
    material = material_key(row, paths)
    if material:
        check(store, row["id"], material, prompt)
    return material


def check(store, task_id, material, prompt, *, observe=True):
    exact, recent = store.content_history(task_id, material, prompt, time.time() - WINDOW_SECONDS,
                                          observe=observe)
    if any(confirmed(row) for row in exact):
        raise DuplicateContent
    if observe:
        store.update(task_id, risk_material=material, content_observed=int(similar(prompt, recent)))
