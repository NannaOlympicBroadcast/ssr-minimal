#!/usr/bin/env python3
"""Drive `docker build` for the ssr-minimal image with a live, step-by-step
progress view, and mirror shortcuts for restricted/CN networks.

Usage:
    python scripts/docker_build.py
    python scripts/docker_build.py --pip-mirror tsinghua --apt-mirror aliyun \\
        --registry-mirror daocloud
    python scripts/docker_build.py --tag ssr-minimal:dev --no-cache

What "visualize" means here: BuildKit's `--progress=plain` output is a
stream of `#N <event>` lines per build step (title / log lines / a terminal
DONE|CACHED|ERROR). This script parses that stream and renders it as:

* a live one-line status ("N/M steps · ▶ current step · Xs elapsed"),
  overwritten in place on a TTY,
* a scrolling, finalized line per step the moment it completes
  (✔/✘, duration or "cached"),
* a final summary table, plus a JSON report (docker-build-report.json) and
  the full raw log (docker-build.log) for anything not shown live.

No third-party dependencies — stdlib only, consistent with this repo's
"no CLI/TUI framework" stance; this is a small dev-tooling script, not part
of the agent runtime itself.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_IMAGE = "python:3.11-slim"

# Known-good presets; any value not in the map is used verbatim (so a raw
# URL / hostname / registry prefix always works too — the presets are just
# shortcuts for common CN mirrors, not an exhaustive or guaranteed list).
PIP_MIRRORS = {
    "default": "https://pypi.org/simple",
    "tsinghua": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "aliyun": "https://mirrors.aliyun.com/pypi/simple",
    "ustc": "https://pypi.mirrors.ustc.edu.cn/simple",
    "tencent": "https://mirrors.cloud.tencent.com/pypi/simple",
}
APT_MIRRORS = {
    "default": "",  # leave apt's built-in sources alone
    "aliyun": "mirrors.aliyun.com",
    "tsinghua": "mirrors.tuna.tsinghua.edu.cn",
    "ustc": "mirrors.ustc.edu.cn",
    "tencent": "mirrors.cloud.tencent.com",
}
REGISTRY_MIRRORS = {
    "default": "",  # pull BASE_IMAGE from docker.io directly
    "daocloud": "docker.m.daocloud.io",
}


def _resolve(value: str, presets: dict[str, str]) -> str:
    return presets.get(value, value)


# --------------------------------------------------------------------- parse
_STEP_RE = re.compile(r"^#(\d+) (.*)$")
_DONE_RE = re.compile(r"^DONE (\d+(?:\.\d+)?)s$")


@dataclass
class Step:
    id: str
    title: str = ""
    status: str = "running"  # running | done | cached | error
    duration: float | None = None
    error: str = ""
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "status": self.status,
            "duration_s": self.duration, "error": self.error or None,
        }


class BuildView:
    """Parses BuildKit `--progress=plain` lines and renders them live."""

    def __init__(self, *, tty: bool, log_file):
        self.tty = tty
        self.log_file = log_file
        self.steps: "dict[str, Step]" = {}
        self.order: list[str] = []
        self._last_active: str | None = None
        self._unparsed = 0

    def feed(self, line: str) -> None:
        self.log_file.write(line + "\n")
        m = _STEP_RE.match(line)
        if not m:
            self._unparsed += 1
            if not self.tty and line.strip():
                print(f"  {line}")
            return
        step_id, rest = m.group(1), m.group(2)
        step = self.steps.get(step_id)
        if step is None:
            step = Step(id=step_id)
            self.steps[step_id] = step
            self.order.append(step_id)

        if rest == "CACHED":
            step.status, step.finished_at = "cached", time.monotonic()
            self._finalize(step)
        elif (dm := _DONE_RE.match(rest)) is not None:
            step.status = "done"
            step.duration = float(dm.group(1))
            step.finished_at = time.monotonic()
            self._finalize(step)
        elif rest.startswith("ERROR"):
            step.status, step.error = "error", rest[len("ERROR"):].strip(": ")
            step.finished_at = time.monotonic()
            self._finalize(step)
        elif rest.startswith("[") and not step.title:
            step.title = rest
            self._last_active = step_id
            self._render_live()
        else:
            # A log/progress sub-line for an already-titled step — only
            # nudges the live view, not worth its own printed line.
            self._last_active = step_id
            self._render_live()

    def _finalize(self, step: Step) -> None:
        icon = "✘" if step.status == "error" else "✔"
        if step.status == "cached":
            suffix = "cached"
        elif step.duration is not None:
            suffix = f"{step.duration:.1f}s"
        else:
            suffix = ""
        title = step.title or f"step #{step.id}"
        line = f"{icon} #{step.id} {title}  {suffix}".rstrip()
        if step.error:
            line += f"\n    {step.error}"
        if self.tty:
            sys.stdout.write("\r\x1b[K" + line + "\n")
        else:
            print(line)
        self._render_live()

    def _render_live(self) -> None:
        if not self.tty:
            return
        done = sum(1 for s in self.steps.values() if s.status != "running")
        total = len(self.steps)
        active = self.steps.get(self._last_active) if self._last_active else None
        if active is not None and active.status == "running":
            elapsed = time.monotonic() - active.started_at
            current = f"▶ {active.title or ('#' + active.id)}  {elapsed:.1f}s"
        else:
            current = "▶ …"
        sys.stdout.write(f"\r\x1b[K[{done}/{total} steps] {current}")
        sys.stdout.flush()

    def finish(self) -> None:
        if self.tty:
            sys.stdout.write("\r\x1b[K")
            sys.stdout.flush()

    def summary(self) -> dict:
        steps = [self.steps[i].to_dict() for i in self.order]
        return {
            "steps": steps,
            "total_steps": len(steps),
            "cached_steps": sum(1 for s in steps if s["status"] == "cached"),
            "failed_steps": [s for s in steps if s["status"] == "error"],
        }


# ------------------------------------------------------------------- driver
def build(args: argparse.Namespace) -> int:
    base_image = _resolve(args.registry_mirror, REGISTRY_MIRRORS)
    base_image = f"{base_image}/library/{DEFAULT_BASE_IMAGE}" if base_image else DEFAULT_BASE_IMAGE
    pip_index = _resolve(args.pip_mirror, PIP_MIRRORS)
    apt_mirror = _resolve(args.apt_mirror, APT_MIRRORS)

    context = Path(args.context).resolve()
    dockerfile = Path(args.dockerfile).resolve() if args.dockerfile else context / "Dockerfile"

    cmd = [
        "docker", "build",
        "--progress=plain",
        "-f", str(dockerfile),
        "-t", args.tag,
        "--build-arg", f"BASE_IMAGE={base_image}",
        "--build-arg", f"PIP_INDEX_URL={pip_index}",
        "--build-arg", f"APT_MIRROR={apt_mirror}",
    ]
    for kv in args.build_arg:
        cmd += ["--build-arg", kv]
    if args.no_cache:
        cmd.append("--no-cache")
    cmd.append(str(context))

    print("Mirrors: registry=%s  pip=%s  apt=%s" % (
        base_image if args.registry_mirror != "default" else "(default: docker.io)",
        pip_index, apt_mirror or "(default)",
    ))
    print("$ " + " ".join(cmd))

    log_path = context / "docker-build.log"
    report_path = context / "docker-build-report.json"
    tty = sys.stdout.isatty() and not args.plain

    env = {**os.environ, "DOCKER_BUILDKIT": "1"}
    started = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as log_file:
        view = BuildView(tty=tty, log_file=log_file)
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
        )
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                view.feed(line.rstrip("\n"))
        except KeyboardInterrupt:
            proc.terminate()
            raise
        finally:
            view.finish()
        code = proc.wait()

    elapsed = time.monotonic() - started
    summary = view.summary()
    summary["elapsed_s"] = round(elapsed, 1)
    summary["tag"] = args.tag
    summary["exit_code"] = code
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")

    print(f"\n{summary['total_steps']} steps, {summary['cached_steps']} cached, "
          f"{elapsed:.1f}s total")
    print(f"log: {log_path}\nreport: {report_path}")
    if code == 0:
        print(f"✔ built {args.tag}")
    else:
        print(f"✘ build failed (exit {code})")
        for f in summary["failed_steps"]:
            print(f"  #{f['id']} {f['title']}: {f['error']}")
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tag", default="ssr-minimal:latest", help="image tag (default: ssr-minimal:latest)")
    parser.add_argument("--context", default=str(REPO_ROOT), help="build context directory")
    parser.add_argument("--dockerfile", default="", help="Dockerfile path (default: <context>/Dockerfile)")
    # No `choices=` on the mirror flags: presets are a convenience, not a
    # closed set — any URL/hostname/registry-prefix must pass through as-is.
    parser.add_argument("--pip-mirror", default="default", metavar="{%s|<url>}" % "|".join(PIP_MIRRORS),
                         help="pip index mirror preset, or any URL")
    parser.add_argument("--apt-mirror", default="default", metavar="{%s|<host>}" % "|".join(APT_MIRRORS),
                         help="apt mirror preset, or any hostname")
    parser.add_argument("--registry-mirror", default="default", metavar="{%s|<prefix>}" % "|".join(REGISTRY_MIRRORS),
                         help="base-image registry mirror preset, or any registry prefix")
    parser.add_argument("--build-arg", action="append", default=[], metavar="KEY=VALUE",
                         help="extra --build-arg, repeatable")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--plain", action="store_true", help="disable the live TTY view (sequential lines only)")
    args = parser.parse_args()
    return build(args)


if __name__ == "__main__":
    raise SystemExit(main())
