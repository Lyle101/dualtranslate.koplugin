"""Job service tests against a local device mirror (no SSH, no mcp SDK)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from dualtranslate_mcp.config import Config
from dualtranslate_mcp.jobs import JobService
from dualtranslate_mcp.models import (
    ValidationError,
    build_result,
    provider_id_for,
    slugify,
    validate_job,
)
from dualtranslate_mcp.transport import LocalTransport, TransportError

KO_ROOT = "/mnt/us/koreader"
JOB_ID = "20261115_120000_0001"


def make_job() -> dict:
    return {
        "schema": "dualtranslate.job.v1",
        "job_id": JOB_ID,
        "created_at": 1760000000,
        "book": {
            "device_path": "/mnt/us/documents/book.epub",
            "title": "Test Book",
            "source_lang": "en",
            "target_lang": "zh-Hans",
            "spine_count": 3,
            "file_size": 4096,
            "file_mtime": 1760000000,
        },
        "chapters": [{"index": 1, "title": "One"}, {"index": 2, "title": "Two"}],
        "segments": [
            {
                "id": "s000001", "parent_id": "s000001", "part": 1, "parent_total": 2,
                "chapter_index": 1, "chapter_title": "One", "selector": "sel-a",
                "xpointer": "/body/DocFragment/body/p[1]", "source": "Part one",
            },
            {
                "id": "s000002", "parent_id": "s000001", "part": 2, "parent_total": 2,
                "chapter_index": 1, "chapter_title": "One", "selector": "sel-a",
                "xpointer": "/body/DocFragment/body/p[1]", "source": "part two",
            },
            {
                "id": "s000003", "parent_id": "s000003", "part": 1, "parent_total": 1,
                "chapter_index": 2, "chapter_title": "Two", "selector": "sel-b",
                "xpointer": "/body/DocFragment/body/p[2]", "source": "Second chapter",
            },
        ],
        "options": {"max_chars_per_segment": 4500, "split_long_segments": True},
    }


@pytest.fixture()
def service(tmp_path: Path) -> JobService:
    device = tmp_path / "device"
    job_dir = device / "cache/dualtranslate/mcp/jobs" / JOB_ID
    job_dir.mkdir(parents=True)
    (job_dir / "job.json").write_text(json.dumps(make_job()), encoding="utf-8")
    (job_dir / "state.json").write_text(
        json.dumps({"schema": "dualtranslate.state.v1", "status": "exported",
                    "submitted": 0, "total": 3}),
        encoding="utf-8",
    )
    config = Config(
        transport="local",
        ko_root=KO_ROOT,
        local_root=str(device),
        work_dir=tmp_path / "work",
    )
    return JobService(config, LocalTransport(KO_ROOT, str(device)))


def test_validate_job_rejects_missing_selector() -> None:
    job = make_job()
    job["segments"][0]["selector"] = ""
    with pytest.raises(ValidationError):
        validate_job(job)


def test_provider_id_slug_and_hash() -> None:
    assert provider_id_for("GPT-5") == "mcp:gpt-5"
    assert provider_id_for("Claude Sonnet 4.5") == "mcp:claude-sonnet-4.5"
    hashed = provider_id_for("全中文模型")
    assert hashed.startswith("mcp:model-")
    assert len(hashed) <= 4 + 40


def test_list_jobs(service: JobService) -> None:
    jobs = service.list_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job["job_id"] == JOB_ID
    assert job["total"] == 3
    assert job["status"] == "exported"


def test_import_progress_is_visible_without_waiting_for_commit_lock(
    service: JobService, tmp_path: Path
) -> None:
    """A long dt_commit_job holds the per-job lock; status must still answer."""
    service.confirm_model(JOB_ID, "gpt-5")
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    state_path = (
        tmp_path / "device/cache/dualtranslate/mcp/jobs" / JOB_ID / "state.json"
    )
    state_path.write_text(
        json.dumps(
            {
                "schema": "dualtranslate.state.v1",
                "status": "importing",
                "provider_id": "mcp:gpt-5",
                "model_name": "gpt-5",
                "submitted": 1,
                "total": 3,
                "updated_at": 1760000000,
                "progress": {
                    "phase": "import", "done": 1, "total": 3,
                    "started_at": 1759999990, "updated_at": 1760000000,
                },
            }
        ),
        encoding="utf-8",
    )
    # Hold the lock in *this* thread.  An RLock is re-entrant, so calling
    # job_status here would pass even if it used the blocking reader; a second
    # thread proves the read path does not wait for commit.
    lock = service._job_lock(JOB_ID)
    lock.acquire()
    result: dict = {}

    def read_status() -> None:
        result["status"] = service.job_status(JOB_ID)
        result["job"] = service.get_job(JOB_ID)

    thread = threading.Thread(target=read_status)
    thread.start()
    thread.join(timeout=2)
    still_blocked = thread.is_alive()
    lock.release()
    if still_blocked:
        thread.join(timeout=2)
    assert not still_blocked, "job_status waited for the commit lock"
    status = result["status"]
    job = result["job"]
    assert status["status"] == "importing"
    assert status["progress"]["done"] == 1
    assert status["submitted"] == 1
    assert job["progress"]["phase"] == "import"
    assert service.list_jobs()[0]["progress"]["total"] == 3


def test_commit_maps_device_busy_to_retryable_status(tmp_path: Path) -> None:
    """A second PC holding the job lock is not a malformed request."""
    device = tmp_path / "device"
    job_dir = device / "cache/dualtranslate/mcp/jobs" / JOB_ID
    job_dir.mkdir(parents=True)
    (job_dir / "job.json").write_text(json.dumps(make_job()), encoding="utf-8")
    (job_dir / "state.json").write_text(
        json.dumps({"schema": "dualtranslate.state.v1", "status": "exported",
                    "submitted": 0, "total": 3}),
        encoding="utf-8",
    )

    class BusyTransport(LocalTransport):
        def rpc(self, argv, stdin=None):  # noqa: ANN001 - mirrors the protocol
            if argv and argv[0] == "put":
                raise TransportError("DEVICE_BUSY: job is locked by another writer")
            return super().rpc(argv, stdin)

    config = Config(
        transport="local",
        ko_root=KO_ROOT,
        local_root=str(device),
        work_dir=tmp_path / "work",
    )
    service = JobService(config, BusyTransport(KO_ROOT, str(device)))
    service.confirm_model(JOB_ID, "gpt-5")
    service.submit(
        JOB_ID,
        [
            {"id": "s000001", "text": "一"},
            {"id": "s000002", "text": "二"},
            {"id": "s000003", "text": "三"},
        ],
    )
    reply = service.commit(JOB_ID)
    assert reply["ok"] is False
    assert reply["status"] == "import_in_progress"


def test_get_job_carries_options(service: JobService, tmp_path: Path) -> None:
    """17 Q5: the agent reads the user's glossary from dt_get_job."""
    path = tmp_path / "device/cache/dualtranslate/mcp/jobs" / JOB_ID / "job.json"
    job = make_job()
    job["options"].update(
        {
            "glossary": [
                {"source": "Darcy", "target": "达西"},
                {"source": "Netherfield", "target": "内瑟菲尔德"},
            ],
            "style_guide": "保留段落结构",
        }
    )
    path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    reply = service.get_job(JOB_ID)
    assert [term["target"] for term in reply["options"]["glossary"]] == ["达西", "内瑟菲尔德"]
    assert reply["options"]["style_guide"] == "保留段落结构"
    assert reply["options"]["max_chars_per_segment"] == 4500


def test_get_job_options_default_shape(service: JobService) -> None:
    """A job exported before options.glossary existed still answers in shape."""
    reply = service.get_job(JOB_ID)
    assert reply["options"]["glossary"] == []
    assert reply["options"]["style_guide"] == ""
    assert reply["options"]["max_chars_per_segment"] == 4500


def test_get_job_without_options(service: JobService, tmp_path: Path) -> None:
    """A truly old job.json has no options object at all."""
    path = tmp_path / "device/cache/dualtranslate/mcp/jobs" / JOB_ID / "job.json"
    job = make_job()
    job.pop("options")
    path.write_text(json.dumps(job), encoding="utf-8")
    reply = service.get_job(JOB_ID)
    assert reply["options"] == {
        "glossary": [],
        "style_guide": "",
        "max_chars_per_segment": None,
        "split_long_segments": None,
    }


def test_get_segments_pagination_and_context(service: JobService) -> None:
    page = service.get_segments(JOB_ID, offset=0, limit=2, include_context=True)
    assert page["total"] == 3
    assert page["next_offset"] == 2
    first, second = page["segments"]
    assert first["prev"] is None
    # Part 2 sees the tail of the previous part, not another paragraph's text.
    assert second["prev"] == "Part one"
    assert second["part"] == 2 and second["parent_total"] == 2

    tail = service.get_segments(JOB_ID, offset=2, limit=2)
    assert tail["next_offset"] is None
    assert len(tail["segments"]) == 1


def test_submit_validation(service: JobService) -> None:
    with pytest.raises(ValidationError):
        service.submit(JOB_ID, [])
    result = service.submit(JOB_ID, [{"id": "s999999", "text": "x"}])
    assert result["accepted"] == 0
    assert result["rejected"][0]["reason"] == "unknown id"

    result = service.submit(JOB_ID, [{"id": "s000001", "text": "  "}])
    assert result["accepted"] == 0
    assert result["remaining"] == 3

    too_long = "x" * (service.config.max_chars_per_segment + 1)
    result = service.submit(JOB_ID, [{"id": "s000001", "text": too_long}])
    assert result["accepted"] == 0


def test_submit_merges_and_reports_remaining(service: JobService) -> None:
    first = service.submit(JOB_ID, [{"id": "s000001", "text": "第一段上"}])
    assert first["accepted"] == 1
    assert first["submitted"] == 1 and first["remaining"] == 2
    second = service.submit(
        JOB_ID,
        [{"id": "s000002", "text": "第一段下"}, {"id": "s000003", "text": "第二章"}],
    )
    assert second["submitted"] == 3 and second["remaining"] == 0
    # Re-submitting an id overwrites instead of duplicating.
    third = service.submit(JOB_ID, [{"id": "s000003", "text": "第二章（改）"}])
    assert third["submitted"] == 3


def test_confirm_model_keeps_a_buffer_per_provider(service: JobService) -> None:
    service.confirm_model(JOB_ID, "gpt-5")
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    assert service.job_status(JOB_ID)["submitted"] == 1
    # A different model starts from its own (empty) buffer; the first
    # model's uncommitted text is neither inherited nor discarded.
    service.confirm_model(JOB_ID, "other")
    assert service.job_status(JOB_ID)["submitted"] == 0
    service.submit(JOB_ID, [{"id": "s000002", "text": "b"}])
    # Re-confirming the same model keeps its buffer.
    service.confirm_model(JOB_ID, "other")
    assert service.job_status(JOB_ID)["submitted"] == 1
    # Switching back restores the first model's work.
    service.confirm_model(JOB_ID, "gpt-5")
    assert service.job_status(JOB_ID)["submitted"] == 1


def test_submit_before_confirmation_is_adopted(service: JobService) -> None:
    # An agent may submit before asking the user for a model name; that
    # buffer belongs to whichever provider is confirmed next.
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    assert service.job_status(JOB_ID)["submitted"] == 1
    service.confirm_model(JOB_ID, "gpt-5")
    assert service.job_status(JOB_ID)["submitted"] == 1
    work = service._work_dir(JOB_ID)
    assert (work / "translations.mcp_gpt-5.json").exists()
    assert not (work / "translations.unconfirmed.json").exists()
    # A later switch starts clean and does not inherit the pending buffer
    # (it was already assigned to gpt-5).
    service.confirm_model(JOB_ID, "other")
    assert service.job_status(JOB_ID)["submitted"] == 0


def test_legacy_partial_is_adopted(service: JobService) -> None:
    # Upgrading a 3.3.x work dir: one translations.json for the whole job.
    work = service._work_dir(JOB_ID)
    (work / "translations.json").write_text(
        json.dumps({"s000001": "a"}), encoding="utf-8"
    )
    service.confirm_model(JOB_ID, "gpt-5")
    # confirm loads the device state, adopts the legacy file, and reports it.
    assert service.job_status(JOB_ID)["submitted"] == 1
    assert (work / "translations.mcp_gpt-5.json").exists()
    assert not (work / "translations.json").exists()


def test_legacy_partial_follows_confirmed_state(
    service: JobService, tmp_path: Path
) -> None:
    # The device already knows the provider (a 3.3.x job), so the single
    # buffer is adopted by that provider instead of the pending slot.
    state_path = (
        tmp_path / "device/cache/dualtranslate/mcp/jobs" / JOB_ID / "state.json"
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.update({"status": "submitting", "provider_id": "mcp:gpt-5",
                  "model_name": "gpt-5", "submitted": 1, "total": 3})
    state_path.write_text(json.dumps(state), encoding="utf-8")
    work = service._work_dir(JOB_ID)
    (work / "translations.json").write_text(
        json.dumps({"s000001": "a"}), encoding="utf-8"
    )
    assert service.job_status(JOB_ID)["submitted"] == 1
    assert (work / "translations.mcp_gpt-5.json").exists()
    assert not (work / "translations.unconfirmed.json").exists()


def test_corrupt_provider_buffer_is_kept_aside(service: JobService) -> None:
    # 3.3.x wrote the buffer without tmp+rename; a truncated file must not be
    # read as {} and then replaced by the next submit.
    service.confirm_model(JOB_ID, "gpt-5")
    work = service._work_dir(JOB_ID)
    buffer = work / "translations.mcp_gpt-5.json"
    buffer.write_text("{truncated", encoding="utf-8")
    assert service.job_status(JOB_ID)["submitted"] == 0
    assert not buffer.exists()
    corrupt = work / "translations.mcp_gpt-5.json.corrupt"
    assert corrupt.read_text(encoding="utf-8") == "{truncated"
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    assert service.job_status(JOB_ID)["submitted"] == 1
    assert corrupt.exists()


def test_reconfirm_same_model_tolerates_a_failed_upload(
    service: JobService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Re-confirming the same model is a no-op the agent may call again after a
    # restart.  It corrects a stale count locally, but a flaky device link must
    # not turn that into an error.
    service.confirm_model(JOB_ID, "gpt-5")
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    state = service.load_state(JOB_ID)
    state["submitted"] = 0
    service._save_state_local(JOB_ID, state)

    def boom(job_id: str, name: str, payload: dict) -> str:
        raise TransportError("link down")

    monkeypatch.setattr(service, "_upload", boom)
    reply = service.confirm_model(JOB_ID, "gpt-5")
    assert reply["submitted"] == 1
    # The local cache carries the correction; the device copy follows later.
    assert service.load_state(JOB_ID)["submitted"] == 1


def test_commit_does_not_use_another_providers_buffer(service: JobService) -> None:
    service.confirm_model(JOB_ID, "gpt-5")
    service.submit(
        JOB_ID,
        [
            {"id": "s000001", "text": "a"},
            {"id": "s000002", "text": "b"},
            {"id": "s000003", "text": "c"},
        ],
    )
    service.confirm_model(JOB_ID, "other")
    reply = service.commit(JOB_ID)
    assert reply["ok"] is False
    assert reply["status"] == "incomplete_job"
    assert reply["remaining"] == 3
    # Switching back restores the first model's complete buffer, so commit
    # proceeds (and stops only because LocalTransport cannot run dtctl).
    service.confirm_model(JOB_ID, "gpt-5")
    reply = service.commit(JOB_ID)
    assert reply["ok"] is False
    assert reply["status"] == "import_unavailable"
    assert reply["translated"] == 3


def test_legacy_partial_merges_when_state_has_provider(
    service: JobService, tmp_path: Path
) -> None:
    # Real 3.3.x upgrade with a confirmed model: the legacy buffer is merged
    # into that provider's file, and the per-provider file wins conflicts.
    state_path = (
        tmp_path / "device/cache/dualtranslate/mcp/jobs" / JOB_ID / "state.json"
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.update({"status": "submitting", "provider_id": "mcp:gpt-5",
                  "model_name": "gpt-5", "submitted": 2, "total": 3})
    state_path.write_text(json.dumps(state), encoding="utf-8")
    work = service._work_dir(JOB_ID)
    (work / "translations.mcp_gpt-5.json").write_text(
        json.dumps({"s000001": "old", "s000002": "kept"}), encoding="utf-8"
    )
    (work / "translations.json").write_text(
        json.dumps({"s000001": "legacy", "s000003": "new"}), encoding="utf-8"
    )
    assert service.job_status(JOB_ID)["submitted"] == 3
    merged = json.loads((work / "translations.mcp_gpt-5.json").read_text(encoding="utf-8"))
    assert merged["s000001"] == "old"
    assert merged["s000002"] == "kept"
    assert merged["s000003"] == "new"
    assert not (work / "translations.json").exists()


def test_corrupt_legacy_partial_is_not_deleted(service: JobService) -> None:
    # A damaged buffer is user data too: never read it as {}, then unlink it.
    work = service._work_dir(JOB_ID)
    (work / "translations.json").write_text("{not json", encoding="utf-8")
    service.confirm_model(JOB_ID, "gpt-5")
    assert (work / "translations.json").read_text(encoding="utf-8") == "{not json"
    assert service.job_status(JOB_ID)["submitted"] == 0


def test_legacy_partial_merges_into_existing_provider_file(
    service: JobService,
) -> None:
    work = service._work_dir(JOB_ID)
    (work / "translations.mcp_gpt-5.json").write_text(
        json.dumps({"s000001": "old", "s000002": "kept"}), encoding="utf-8"
    )
    (work / "translations.json").write_text(
        json.dumps({"s000001": "legacy", "s000003": "new"}), encoding="utf-8"
    )
    service.confirm_model(JOB_ID, "gpt-5")
    assert service.job_status(JOB_ID)["submitted"] == 3
    merged = json.loads((work / "translations.mcp_gpt-5.json").read_text(encoding="utf-8"))
    # The pre-confirmation buffer is the current session's work, so it wins
    # on a conflicting id; every other id survives.
    assert merged["s000001"] == "legacy"
    assert merged["s000002"] == "kept"
    assert merged["s000003"] == "new"
    assert not (work / "translations.json").exists()


def test_commit_requires_model_confirmation(service: JobService) -> None:
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    reply = service.commit(JOB_ID)
    assert reply["ok"] is False
    assert reply["status"] == "needs_model_confirmation"


def test_commit_rejects_incomplete_job(service: JobService) -> None:
    service.confirm_model(JOB_ID, "gpt-5")
    service.submit(JOB_ID, [{"id": "s000001", "text": "a"}])
    reply = service.commit(JOB_ID)
    assert reply["ok"] is False
    assert reply["status"] == "incomplete_job"
    assert reply["remaining"] == 2


def test_commit_without_dtctl_reports_error(service: JobService) -> None:
    """A transport that cannot run dtctl must say so, not park the result."""
    state = service.confirm_model(JOB_ID, "GPT-5")
    assert state["provider_id"] == "mcp:gpt-5"
    service.submit(
        JOB_ID,
        [
            {"id": "s000001", "text": "第一段上"},
            {"id": "s000002", "text": "第一段下"},
            {"id": "s000003", "text": "第二章"},
        ],
    )
    reply = service.commit(JOB_ID)
    assert reply["ok"] is False
    assert reply["status"] == "import_unavailable"
    assert "dtctl" in reply["message"]
    assert reply["translated"] == 3


def test_build_result_keeps_job_order(service: JobService) -> None:
    segment_ids = service.status(JOB_ID)["segment_ids"]
    state = service.confirm_model(JOB_ID, "gpt-5")
    translations = {"s000003": "c", "s000001": "a"}
    result = build_result(JOB_ID, segment_ids, state, translations)
    assert [row["id"] for row in result["translations"]] == ["s000001", "s000003"]
    assert result["stats"]["rejected"] == 1


def test_job_meta_is_cached(service: JobService, monkeypatch) -> None:
    calls = {"n": 0}
    original = service.status

    def counting(job_id: str) -> dict:
        calls["n"] += 1
        return original(job_id)

    monkeypatch.setattr(service, "status", counting)
    first = service.job_meta(JOB_ID)
    second = service.job_meta(JOB_ID)
    assert first["total"] == 3 and second["segment_ids"] == first["segment_ids"]
    assert calls["n"] == 1
    service.job_meta(JOB_ID, refresh=True)
    assert calls["n"] == 2
