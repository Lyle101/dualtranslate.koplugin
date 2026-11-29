"""Transport tests: path rebasing, rpc commands, sftp parsing and key policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dualtranslate_mcp.config import Config
from dualtranslate_mcp.transport import (
    HeadlessUnavailable,
    LocalTransport,
    SshTransport,
    TransportError,
    parse_sftp_ls,
)

KO_ROOT = "/mnt/us/koreader"
JOBS = f"{KO_ROOT}/cache/dualtranslate/mcp/jobs"


def make_config(tmp_path: Path, **overrides) -> Config:
    values = {
        "transport": "local",
        "ko_root": KO_ROOT,
        "local_root": str(tmp_path / "device"),
        "work_dir": tmp_path / "work",
    }
    values.update(overrides)
    return Config(**values)


def make_ssh(tmp_path: Path, **overrides) -> SshTransport:
    key = tmp_path / "id_test"
    key.write_text("dummy", encoding="utf-8")
    values = {"transport": "ssh", "write_key": str(key)}
    values.update(overrides)
    return SshTransport(make_config(tmp_path, **values))


def _write_job(device: Path) -> str:
    job_dir = device / "cache/dualtranslate/mcp/jobs/2026_2"
    job_dir.mkdir(parents=True)
    job = {
        "schema": "dualtranslate.job.v1", "job_id": "2026_2", "created_at": 1,
        "book": {"device_path": "/mnt/us/documents/book.epub", "title": "T",
                 "source_lang": "en", "target_lang": "zh-Hans", "spine_count": 1,
                 "file_size": 10, "file_mtime": 1},
        "chapters": [{"index": 1, "title": "One"}],
        "segments": [
            {"id": "s000001", "parent_id": "s000001", "part": 1, "parent_total": 1,
             "chapter_index": 1, "chapter_title": "One", "selector": "p[1]",
             "xpointer": "/body/p[1]", "source": "Hello"},
        ],
        "options": {"max_chars_per_segment": 4500},
    }
    (job_dir / "job.json").write_text(json.dumps(job), encoding="utf-8")
    (job_dir / "state.json").write_text(
        json.dumps({"schema": "dualtranslate.state.v1", "status": "exported"}),
        encoding="utf-8",
    )
    return f"{JOBS}/2026_2/job.json"


def test_local_rpc_mirrors_device_commands(tmp_path: Path) -> None:
    device = tmp_path / "device"
    remote_job = _write_job(device)
    transport = LocalTransport(KO_ROOT, str(device))

    jobs = transport.rpc(["list-jobs"])["jobs"]
    assert len(jobs) == 1 and jobs[0]["job_id"] == "2026_2"

    status = transport.rpc(["job-status", "--job", remote_job])
    assert status["total"] == 1 and status["segment_ids"] == ["s000001"]
    assert status["target_lang"] == "zh-Hans"
    assert status["progress"] is None and status["updated_at"] == 0
    # Same options shape as the device dtctl (17 Q5).
    assert status["options"] == {
        "glossary": [], "style_guide": "",
        "max_chars_per_segment": 4500, "split_long_segments": None,
    }

    segments = transport.rpc(
        ["get-segments", "--job", remote_job, "--offset", "0", "--limit", "5"]
    )
    assert segments["segments"][0]["source"] == "Hello"
    assert segments["next_offset"] is None

    cat = transport.rpc(["cat", "--job", remote_job, "--name", "state.json"])
    assert cat["exists"] is True and "exported" in cat["content"]
    missing = transport.rpc(["cat", "--job", remote_job, "--name", "result.json"])
    assert missing["exists"] is False


def test_local_job_status_reports_import_progress(tmp_path: Path) -> None:
    device = tmp_path / "device"
    remote_job = _write_job(device)
    state_path = device / "cache/dualtranslate/mcp/jobs/2026_2/state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema": "dualtranslate.state.v1",
                "status": "importing",
                "submitted": 1,
                "updated_at": 1760000000,
                "progress": {"phase": "import", "done": 2, "total": 7},
            }
        ),
        encoding="utf-8",
    )
    transport = LocalTransport(KO_ROOT, str(device))
    status = transport.rpc(["job-status", "--job", remote_job])
    assert status["status"] == "importing"
    # The fixture is old, so both transports expose the stale marker without
    # touching the file.
    assert status["progress"] == {
        "phase": "import", "done": 2, "total": 7, "stale": True,
    }
    jobs = transport.rpc(["list-jobs"])["jobs"]
    assert jobs[0]["progress"]["done"] == 2
    assert jobs[0]["progress"]["stale"] is True


def test_local_job_status_prefers_meta_options(tmp_path: Path) -> None:
    """Mirror dtctl: meta.json is the index the device answers from."""
    device = tmp_path / "device"
    remote_job = _write_job(device)
    meta = device / "cache/dualtranslate/mcp/jobs/2026_2/meta.json"
    meta.write_text(
        json.dumps({"schema": "dualtranslate.job.meta.v1", "job_id": "2026_2",
                    "total": 1,
                    "options": {"glossary": [{"source": "a", "target": "b"}],
                                "style_guide": "x", "max_chars_per_segment": 10}}),
        encoding="utf-8",
    )
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["glossary"] == [{"source": "a", "target": "b"}]
    assert status["options"]["style_guide"] == "x"
    assert status["options"]["max_chars_per_segment"] == 10

    # A meta from before options existed keeps its top-level max_chars.
    meta.write_text(
        json.dumps({"schema": "dualtranslate.job.meta.v1", "job_id": "2026_2",
                    "total": 1, "max_chars_per_segment": 4500}),
        encoding="utf-8",
    )
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["glossary"] == []
    assert status["options"]["max_chars_per_segment"] == 4500

    # An unusable meta (wrong schema) must be ignored like dtctl's loadMeta,
    # so the job.json options still reach the agent.
    meta.write_text(json.dumps({"schema": "something-else", "total": 1}),
                    encoding="utf-8")
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["glossary"] == []
    assert status["options"]["max_chars_per_segment"] == 4500


def test_local_job_status_reads_options_file(tmp_path: Path) -> None:
    """New exports keep the glossary out of meta.json so listing stays cheap."""
    device = tmp_path / "device"
    remote_job = _write_job(device)
    job_dir = device / "cache/dualtranslate/mcp/jobs/2026_2"
    (job_dir / "meta.json").write_text(
        json.dumps({"schema": "dualtranslate.job.meta.v1", "job_id": "2026_2",
                    "total": 1, "max_chars_per_segment": 4500}),
        encoding="utf-8",
    )
    (job_dir / "options.json").write_text(
        json.dumps({"schema": "dualtranslate.job.options.v1", "job_id": "2026_2",
                    "options": {"glossary": [{"source": "Darcy", "target": "达西"}],
                                "style_guide": "保留段落结构",
                                "max_chars_per_segment": 4500,
                                "split_long_segments": True}}),
        encoding="utf-8",
    )
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["glossary"] == [{"source": "Darcy", "target": "达西"}]
    assert status["options"]["style_guide"] == "保留段落结构"
    assert status["options"]["split_long_segments"] is True

    # A corrupt options file must fall back to the copy in job.json instead of
    # silently emptying the glossary (dtctl reads the same head copy).
    (job_dir / "options.json").write_text("{not json", encoding="utf-8")
    job_doc = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    job_doc["options"] = {
        "max_chars_per_segment": 4500, "split_long_segments": True,
        "glossary": [{"source": "Lizzy", "target": "莉齐"}],
        "style_guide": "民国白话",
    }
    (job_dir / "job.json").write_text(json.dumps(job_doc), encoding="utf-8")
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["glossary"] == [{"source": "Lizzy", "target": "莉齐"}]
    assert status["options"]["style_guide"] == "民国白话"

    # Not JSON, not UTF-8, and not an object: every damaged shape must answer
    # from job.json instead of failing job-status.
    (job_dir / "options.json").write_bytes(b"\xff")
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["glossary"] == [{"source": "Lizzy", "target": "莉齐"}]
    (job_dir / "options.json").unlink()
    (job_dir / "meta.json").write_text("[]", encoding="utf-8")
    status = LocalTransport(KO_ROOT, str(device)).rpc(["job-status", "--job", remote_job])
    assert status["options"]["max_chars_per_segment"] == 4500


def test_local_rpc_refuses_write_and_escape(tmp_path: Path) -> None:
    device = tmp_path / "device"
    remote_job = _write_job(device)
    transport = LocalTransport(KO_ROOT, str(device))
    with pytest.raises(HeadlessUnavailable):
        transport.rpc(["put", "--job", remote_job, "--name", "state.json"])
    with pytest.raises(TransportError):
        transport.rpc(["job-status", "--job", "/etc/passwd"])
    with pytest.raises(TransportError):
        # ".." must not climb out even when the prefix matches.
        transport.rpc(["job-status", "--job", f"{KO_ROOT}/../../etc/passwd"])


def test_parse_sftp_ls_strips_prompt_and_absolute_paths() -> None:
    # Captured from the device: sftp echoes the batch and `ls -1 <abs>` prints
    # absolute paths, which used to survive valid_job_id and yield [].
    output = (
        "sftp> ls -1 /mnt/us/koreader/cache/dualtranslate/mcp/jobs\n"
        "/mnt/us/koreader/cache/dualtranslate/mcp/jobs/20261116_031914_6988\n"
        "\n"
    )
    assert parse_sftp_ls(output) == ["20261116_031914_6988"]


def test_ssh_requires_write_key(tmp_path: Path) -> None:
    with pytest.raises(TransportError):
        SshTransport(make_config(tmp_path, transport="ssh"))
    with pytest.raises(TransportError):
        SshTransport(make_config(tmp_path, transport="ssh",
                                 write_key=str(tmp_path / "missing")))


def test_ssh_read_key_is_optional(tmp_path: Path) -> None:
    transport = make_ssh(tmp_path)
    # Without a read key, reads use the write key (still dtctl-locked).
    assert transport.read_key_path == transport.write_key_path


def test_control_paths_separate_identities(tmp_path: Path) -> None:
    transport = make_ssh(tmp_path)
    read_path = transport._control_path(read=True)
    write_path = transport._control_path(read=False)
    assert read_path != write_path
    assert "cm-ro-" in read_path and "cm-rw-" in write_path


def test_import_and_extract_use_the_long_timeout(tmp_path: Path, monkeypatch) -> None:
    transport = make_ssh(tmp_path)
    seen: list[int | None] = []

    def fake_run(command, input_bytes=None, timeout=None):
        seen.append(timeout)

        class Result:
            returncode = 0
            stdout = b'{"ok":true}'
            stderr = b""

        return Result()

    monkeypatch.setattr(transport, "_run", fake_run)
    job = f"{JOBS}/2026_2/job.json"
    transport.rpc(["import", "--job", job])
    transport.rpc(["list-jobs"])
    assert seen[0] == transport.config.long_timeout
    assert seen[1] is None
