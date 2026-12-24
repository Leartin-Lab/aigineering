"""Export publication must never replace a concurrent destination."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from threading import Barrier, Event, Lock, Thread

import pytest

import aigineering.business.export as export_module


class _WindowsOS:
    name = "nt"

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.mark.parametrize(
    "destination_kind", ["file", "empty_directory", "sentinel_directory"]
)
def test_windows_export_refuses_concurrent_destination_without_replacement(
    tmp_path, monkeypatch, destination_kind
):
    output = tmp_path / "export"
    publish_attempted = Event()
    competitor_created = Event()
    competitor_errors = []

    def create_competitor_destination():
        try:
            assert publish_attempted.wait(timeout=5)
            if destination_kind == "file":
                output.write_text("competitor-file", encoding="utf-8")
            else:
                output.mkdir()
                if destination_kind == "sentinel_directory":
                    (output / "sentinel.txt").write_text(
                        "competitor-directory", encoding="utf-8"
                    )
            competitor_created.set()
        except BaseException as exc:
            competitor_errors.append(exc)
            competitor_created.set()

    competitor = Thread(target=create_competitor_destination)
    competitor.start()
    monkeypatch.setattr(export_module, "os", _WindowsOS())
    monkeypatch.setattr(
        export_module,
        "render_bundle",
        lambda *_args, **_kwargs: {"manifest.json": b'{"files":{}}\n'},
    )

    real_replace = Path.replace
    real_rename = Path.rename

    def interpose(publish):
        def publish_after_competitor(staging, target):
            publish_attempted.set()
            assert competitor_created.wait(timeout=5)
            competitor.join(timeout=5)
            assert not competitor.is_alive()
            assert not competitor_errors
            # POSIX rename replaces a file, so model the Windows no-replace
            # contract when this same deterministic seam runs on non-Windows.
            if publish is real_rename and sys.platform != "win32":
                raise FileExistsError("simulated Windows rename collision")
            return publish(staging, target)

        return publish_after_competitor

    monkeypatch.setattr(Path, "replace", interpose(real_replace))
    monkeypatch.setattr(Path, "rename", interpose(real_rename))

    try:
        with pytest.raises(ValueError, match="export directory must not already exist"):
            export_module.export_bundle("report", lambda _asset_id: None, output)
    finally:
        publish_attempted.set()
        competitor.join(timeout=5)

    assert not competitor_errors
    if destination_kind == "file":
        assert output.is_file()
        assert output.read_text(encoding="utf-8") == "competitor-file"
    else:
        assert output.is_dir()
        sentinel = output / "sentinel.txt"
        if destination_kind == "sentinel_directory":
            assert sentinel.read_text(encoding="utf-8") == "competitor-directory"
        else:
            assert not sentinel.exists()
    assert list(tmp_path.glob(".aig-export-*")) == []


def test_two_concurrent_windows_exports_publish_exactly_one_bundle(
    tmp_path, monkeypatch
):
    output = tmp_path / "export"
    monkeypatch.setattr(export_module, "os", _WindowsOS())
    monkeypatch.setattr(
        export_module,
        "render_bundle",
        lambda *_args, **_kwargs: {"manifest.json": b'{"files":{}}\n'},
    )

    publish_barrier = Barrier(2)
    simulated_windows_rename_lock = Lock()
    real_rename = Path.rename

    def synchronized_rename(staging, target):
        publish_barrier.wait(timeout=5)
        if sys.platform != "win32":
            # Model Windows rename's atomic no-replace contract on POSIX.
            with simulated_windows_rename_lock:
                if target.exists() or target.is_symlink():
                    raise FileExistsError("simulated Windows rename collision")
                return real_rename(staging, target)
        return real_rename(staging, target)

    monkeypatch.setattr(Path, "rename", synchronized_rename)
    outcomes = []

    def publish():
        try:
            export_module.export_bundle("report", lambda _asset_id: None, output)
        except ValueError as exc:
            outcomes.append(("conflict", str(exc)))
        else:
            outcomes.append(("published", None))

    publishers = [Thread(target=publish) for _ in range(2)]
    for publisher in publishers:
        publisher.start()
    for publisher in publishers:
        publisher.join(timeout=5)

    assert all(not publisher.is_alive() for publisher in publishers)
    assert sorted(kind for kind, _message in outcomes) == ["conflict", "published"]
    conflict = next(message for kind, message in outcomes if kind == "conflict")
    assert conflict == "export directory must not already exist"
    assert (output / "manifest.json").read_bytes() == b'{"files":{}}\n'
    assert list(tmp_path.glob(".aig-export-*")) == []
