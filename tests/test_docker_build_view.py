"""Tests for scripts/docker_build.py's BuildKit plain-progress parser.

Feeds it canned `--progress=plain` output (the same shape real `docker
build` emits) rather than requiring a running Docker daemon, so this runs
anywhere pytest does.
"""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "docker_build.py"
_spec = importlib.util.spec_from_file_location("docker_build", _SCRIPT)
docker_build = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = docker_build
_spec.loader.exec_module(docker_build)  # type: ignore[union-attr]

BuildView = docker_build.BuildView

_SAMPLE_LINES = [
    "#1 [internal] load build definition from Dockerfile",
    "#1 transferring dockerfile: 852B done",
    "#1 DONE 0.0s",
    "#2 [internal] load metadata for docker.io/library/python:3.11-slim",
    "#2 DONE 1.2s",
    "#3 [1/6] FROM docker.io/library/python:3.11-slim@sha256:abc",
    "#3 CACHED",
    "#4 [2/6] RUN apt-get update && apt-get install -y git",
    '#4 0.523 Get:1 http://deb.debian.org/debian bookworm InRelease',
    "#4 DONE 4.1s",
]


def _feed(view: BuildView, lines: list[str]) -> None:
    for line in lines:
        view.feed(line)
    view.finish()


def test_parses_titles_durations_and_cache_status():
    view = BuildView(tty=False, log_file=io.StringIO())
    _feed(view, _SAMPLE_LINES)
    summary = view.summary()
    assert summary["total_steps"] == 4
    assert summary["cached_steps"] == 1
    assert summary["failed_steps"] == []

    by_id = {s["id"]: s for s in summary["steps"]}
    assert by_id["1"]["status"] == "done" and by_id["1"]["duration_s"] == 0.0
    assert by_id["3"]["status"] == "cached" and by_id["3"]["duration_s"] is None
    assert by_id["4"]["status"] == "done" and by_id["4"]["duration_s"] == 4.1
    assert by_id["4"]["title"].startswith("[2/6] RUN apt-get update")


def test_parses_error_step():
    lines = _SAMPLE_LINES + [
        "#5 [3/6] RUN pip install --no-cache-dir .",
        '#5 ERROR: process "/bin/sh -c pip install --no-cache-dir ." '
        "did not complete successfully: exit code: 1",
    ]
    view = BuildView(tty=False, log_file=io.StringIO())
    _feed(view, lines)
    summary = view.summary()
    assert len(summary["failed_steps"]) == 1
    failed = summary["failed_steps"][0]
    assert failed["id"] == "5"
    assert "exit code: 1" in failed["error"]


def test_unparsed_lines_do_not_crash_or_create_phantom_steps():
    view = BuildView(tty=False, log_file=io.StringIO())
    _feed(view, ["not a buildkit line at all", "", "=== random noise ==="])
    summary = view.summary()
    assert summary["total_steps"] == 0


def test_full_log_is_written_verbatim():
    log = io.StringIO()
    view = BuildView(tty=False, log_file=log)
    _feed(view, _SAMPLE_LINES)
    for line in _SAMPLE_LINES:
        assert line in log.getvalue()


@pytest.mark.parametrize("name,presets", [
    ("PIP_MIRRORS", docker_build.PIP_MIRRORS),
    ("APT_MIRRORS", docker_build.APT_MIRRORS),
    ("REGISTRY_MIRRORS", docker_build.REGISTRY_MIRRORS),
])
def test_mirror_presets_have_a_default(name, presets):
    assert "default" in presets, f"{name} must define a 'default' preset"


def test_resolve_passes_through_unknown_values_verbatim():
    # The whole point of _resolve: an arbitrary custom mirror URL/host/prefix
    # must pass through unchanged, not be rejected as an unknown preset.
    custom = "https://my-private-mirror.example.com/simple"
    assert docker_build._resolve(custom, docker_build.PIP_MIRRORS) == custom
