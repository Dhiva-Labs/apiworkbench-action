#!/usr/bin/env python3
"""Helper for the apiworkbench-action composite action.

Sub-commands, each run by one step of action.yml:

  resolve   work out the release, the archive name and the platform
  install   fetch (or reuse the cached) archive, verify its sha256, unpack
  run       run apiworkbench-cli, set the outputs, write the job summary

Every input arrives as an INPUT_* environment variable, never as text pasted
into a shell script. Standard library only (Python 3.9 or newer).
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

REPO = "Dhiva-Labs/ApiWorkbench"
API = "https://api.github.com"
DOWNLOAD = f"https://github.com/{REPO}/releases/download"
REPORT_FILES = {"json": "report.json", "junit": "report.xml", "html": "report.html"}
MAX_SUMMARY_ROWS = 100
MAX_FAILURES = 50


class ActionError(Exception):
    pass


# --- GitHub plumbing -------------------------------------------------------


def _append(env_name: str, text: str) -> None:
    path = os.environ.get(env_name)
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


def set_output(name: str, value: str) -> None:
    if "\n" in value:
        raise ActionError(f"output {name} must be a single line")
    _append("GITHUB_OUTPUT", f"{name}={value}\n")


def error(message: str) -> None:
    print(f"::error::{message.splitlines()[0]}", flush=True)
    for line in message.splitlines()[1:]:
        print(line, flush=True)


# --- platform and release --------------------------------------------------


def detect_platform(runner_os: str, machine: str) -> tuple[str, str]:
    """Return (os, arch) as used in the archive names."""
    os_name = {"Linux": "linux", "Windows": "windows"}.get(runner_os)
    if os_name is None:
        if runner_os == "macOS":
            raise ActionError(
                "apiworkbench-cli has no macOS build yet. "
                "Run this action on a Linux or Windows runner (x64 or arm64), "
                "or use the container image ghcr.io/dhiva-labs/apiworkbench-cli."
            )
        raise ActionError(f"unsupported runner OS '{runner_os}' (Linux or Windows)")
    m = machine.lower()
    if m in ("x64", "x86_64", "amd64"):
        arch = "x64"
    elif m in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        raise ActionError(f"unsupported runner architecture '{machine}' (x64 or arm64)")
    return os_name, arch


def archive_name(version: str, os_name: str, arch: str) -> str:
    ext = "zip" if os_name == "windows" else "tar.gz"
    return f"apiworkbench-cli-{version}-{os_name}-{arch}.{ext}"


def _request(url: str, token: str | None, accept: str | None = None):
    headers = {"User-Agent": "apiworkbench-action"}
    if accept:
        headers["Accept"] = accept
    # The token goes to the API host only, never to a download redirect.
    if token and url.startswith(API + "/"):
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def fetch(url: str, token: str | None = None, accept: str | None = None) -> bytes:
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(_request(url, token, accept), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410, 422):  # not worth retrying
                raise
            last = e
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise ActionError(f"could not fetch {url}: {last}")


def resolve_version(requested: str, token: str | None) -> str:
    requested = (requested or "latest").strip()
    if requested != "latest":
        v = requested[1:] if requested.startswith("v") else requested
        if not re.fullmatch(r"\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?", v):
            raise ActionError(f"version '{requested}' is not 'latest' or a version like 1.6.0")
        return v
    try:
        data = json.loads(fetch(f"{API}/repos/{REPO}/releases/latest", token, "application/vnd.github+json"))
    except urllib.error.HTTPError as e:
        raise ActionError(f"could not look up the latest release of {REPO}: HTTP {e.code}") from e
    tag = str(data.get("tag_name", ""))
    if not tag:
        raise ActionError(f"{REPO} has no published release")
    return tag[1:] if tag.startswith("v") else tag


def cmd_resolve(env=os.environ) -> None:
    token = env.get("INPUT_GITHUB_TOKEN") or None
    os_name, arch = detect_platform(env.get("RUNNER_OS", ""), env.get("RUNNER_ARCH", platform.machine()))
    version = resolve_version(env.get("INPUT_VERSION", "latest"), token)
    name = archive_name(version, os_name, arch)
    print(f"apiworkbench-cli {version} for {os_name} {arch}: {name}")
    set_output("version", version)
    set_output("os", os_name)
    set_output("arch", arch)
    set_output("archive", name)


# --- install ---------------------------------------------------------------


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_sha256_file(text: str, name: str) -> str:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].lstrip("*") == name:
            return parts[0].lower()
    if len(text.split()) == 1:  # a bare hash
        return text.split()[0].lower()
    raise ActionError(f"no checksum for {name} in the .sha256 file")


def safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()

    def check(member_name: str) -> None:
        target = (dest / member_name).resolve()
        if root != target and root not in target.parents:
            raise ActionError(f"archive member '{member_name}' escapes the target folder")

    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for n in z.namelist():
                check(n)
            z.extractall(dest)
    else:
        with tarfile.open(archive, "r:gz") as t:
            for m in t.getmembers():
                check(m.name)
                if m.issym() or m.islnk() or m.isdev():
                    raise ActionError(f"archive member '{m.name}' is a link or device")
            if hasattr(tarfile, "data_filter"):
                t.extractall(dest, filter="data")
            else:
                t.extractall(dest)


def cmd_install(env=os.environ) -> None:
    version = env["AW_VERSION"]
    name = env["AW_ARCHIVE"]
    os_name = env["AW_OS"]
    cache = Path(env["AW_CACHE_DIR"])
    install = Path(env["AW_INSTALL_DIR"])
    cache.mkdir(parents=True, exist_ok=True)

    base = f"{DOWNLOAD}/v{version}"
    try:
        sha_text = fetch(f"{base}/{name}.sha256").decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise ActionError(
            f"release v{version} of {REPO} has no {name}.sha256 (HTTP {e.code}). "
            "The standalone archives are attached to releases from 1.6.0 on; "
            "pick a newer 'version'."
        ) from e
    want = parse_sha256_file(sha_text, name)

    archive = cache / name
    if archive.exists() and sha256_of(archive) == want:
        print(f"using the cached {name}")
    else:
        print(f"downloading {base}/{name}")
        data = fetch(f"{base}/{name}")
        tmp = archive.with_suffix(archive.suffix + ".part")
        tmp.write_bytes(data)
        got = sha256_of(tmp)
        if got != want:
            tmp.unlink()
            raise ActionError(f"sha256 of {name} is {got}, the release says {want}; refusing to use it")
        tmp.replace(archive)
    print(f"sha256 verified: {want}")

    folder = name.removesuffix(".tar.gz").removesuffix(".zip")
    target = install / folder
    if install.exists():
        shutil.rmtree(install)
    safe_extract(archive, install)
    exe = target / "bin" / ("apiworkbench-cli.exe" if os_name == "windows" else "apiworkbench-cli")
    if not exe.is_file():
        raise ActionError(f"{exe} is not in the archive")
    if os_name != "windows":
        exe.chmod(0o755)
    out = subprocess.run([str(exe), "--version"], capture_output=True, text=True)
    if out.returncode != 0:
        raise ActionError(f"{exe} --version failed:\n{out.stdout}{out.stderr}")
    print(f"installed apiworkbench-cli {out.stdout.strip()} at {exe}")
    _append("GITHUB_PATH", f"{exe.parent}\n")
    set_output("path", str(exe))


# --- run -------------------------------------------------------------------


def build_command(exe: str, env, report_dir: Path) -> tuple[list[str], dict[str, Path]]:
    """The apiworkbench-cli command line, and the report files it will write."""
    collection = env.get("INPUT_COLLECTION", "").strip()
    if not collection:
        raise ActionError("the 'collection' input is required")
    extra = shlex.split(env.get("INPUT_ARGS", "") or "")
    cmd = [exe, "run", collection]
    for flag, key in (("-e", "ENVIRONMENT"), ("-g", "GLOBALS"), ("-d", "DATA"), ("-n", "ITERATIONS")):
        v = env.get(f"INPUT_{key}", "").strip()
        if v:
            cmd += [flag, v]
    reporters = [r.strip() for r in (env.get("INPUT_REPORTERS", "") or "cli,junit").split(",") if r.strip()]
    # The json report feeds the job summary, so it is always written.
    if "json" not in reporters:
        reporters.append("json")
    cmd += ["-r", ",".join(reporters)]
    reports: dict[str, Path] = {}
    for r in reporters:
        if r not in REPORT_FILES:
            continue
        flag = f"--reporter-{r}-export"
        mine = report_dir / REPORT_FILES[r]
        given = [i for i, a in enumerate(extra) if a == flag or a.startswith(flag + "=")]
        if given:
            a = extra[given[0]]
            val = a.split("=", 1)[1] if "=" in a else (extra[given[0] + 1] if given[0] + 1 < len(extra) else "")
            if val:
                reports[r] = Path(val)
            continue
        cmd += [flag, str(mine)]
        reports[r] = mine
    cmd += ["--no-color"] if "--color" not in extra and "--no-color" not in extra else []
    cmd += extra
    return cmd, reports


def md_cell(text: object) -> str:
    s = str(text).replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")
    return " ".join(s.split())


def render_summary(report: dict | None, exit_code: int, version: str = "") -> str:
    title = "## ApiWorkbench run"
    if report is None:
        return (
            f"{title}\n\n:x: apiworkbench-cli exited with code {exit_code} and wrote no JSON report "
            "(a wrong argument or an unreadable collection; see the step log).\n"
        )
    passed = bool(report.get("passed")) and exit_code == 0
    coll = md_cell((report.get("collection") or {}).get("name", ""))
    env = report.get("environment")
    lines = [
        f"{title}: {coll}",
        "",
        f"{':white_check_mark: Passed' if passed else ':x: Failed'}"
        + (f" with environment `{md_cell(env)}`" if env else "")
        + f" in {report.get('durationMs', 0)} ms"
        + (" (stopped early)" if report.get("stoppedEarly") else ""),
        "",
        "| | executed | failed |",
        "|---|---:|---:|",
    ]
    summary = report.get("summary") or {}
    for key in ("iterations", "requests", "tests", "assertions"):
        s = summary.get(key) or {}
        executed = s.get("executed", 0)
        lines.append(f"| {key} | {executed} | {s.get('failed', 0)} |")
    rt = summary.get("responseTimeMs") or {}
    if rt:
        lines += ["", f"Response time: average {rt.get('average', 0)} ms, min {rt.get('min', 0)} ms, max {rt.get('max', 0)} ms."]

    executions = report.get("executions") or []
    failures = []
    for ex in executions:
        for a in ex.get("assertions") or []:
            if not a.get("passed"):
                failures.append((ex, a.get("name", ""), a.get("message", "")))
        for t in ex.get("tests") or []:
            if not t.get("passed"):
                failures.append((ex, t.get("name", ""), t.get("message", "") or t.get("error", "")))
        err = (ex.get("response") or {}).get("error")
        if err:
            failures.append((ex, "request error", err))
        if ex.get("scriptError"):
            failures.append((ex, "script error", ex["scriptError"]))
    if failures:
        lines += ["", f"### Failures ({len(failures)})", "", "| iteration | request | check | message |", "|---:|---|---|---|"]
        for ex, name, msg in failures[:MAX_FAILURES]:
            lines.append(f"| {ex.get('iteration', '')} | {md_cell(ex.get('name', ''))} | {md_cell(name)} | {md_cell(msg)} |")
        if len(failures) > MAX_FAILURES:
            lines.append(f"\n{len(failures) - MAX_FAILURES} more failures are in the reports.")

    if executions:
        lines += ["", "<details><summary>Requests</summary>", "", "| iteration | request | status | time | result |", "|---:|---|---|---:|---|"]
        for ex in executions[:MAX_SUMMARY_ROWS]:
            resp = ex.get("response") or {}
            code = resp.get("code", "")
            req = ex.get("request") or {}
            label = f"{req.get('method', '')} {ex.get('name', '')}".strip()
            result = "skipped" if ex.get("skipped") else ("pass" if ex.get("passed") else "fail")
            lines.append(f"| {ex.get('iteration', '')} | {md_cell(label)} | {code} | {resp.get('responseTimeMs', '')} ms | {result} |")
        if len(executions) > MAX_SUMMARY_ROWS:
            lines.append(f"\n{len(executions) - MAX_SUMMARY_ROWS} more requests are in the reports.")
        lines += ["", "</details>"]
    if version:
        lines += ["", f"<sub>apiworkbench-cli {md_cell(version)}</sub>"]
    return "\n".join(lines) + "\n"


def cmd_run(env=os.environ) -> int:
    exe = env["AW_EXE"]
    workspace = Path(env.get("GITHUB_WORKSPACE") or os.getcwd())
    report_dir = Path(env.get("INPUT_REPORT_DIRECTORY", "").strip() or "apiworkbench-reports")
    if not report_dir.is_absolute():
        report_dir = workspace / report_dir
    report_dir.mkdir(parents=True, exist_ok=True)
    cwd = Path(env.get("INPUT_WORKING_DIRECTORY", "").strip() or ".")
    if not cwd.is_absolute():
        cwd = workspace / cwd
    if not cwd.is_dir():
        raise ActionError(f"working-directory '{cwd}' is not a folder")

    cmd, reports = build_command(exe, env, report_dir)
    # A report left by an earlier run must not pass for this run's.
    for path in reports.values():
        (path if path.is_absolute() else cwd / path).unlink(missing_ok=True)
    print("$ " + " ".join(shlex.quote(c) for c in cmd), flush=True)
    code = subprocess.run(cmd, cwd=cwd).returncode

    set_output("exit-code", str(code))
    set_output("report-directory", report_dir.as_posix())
    for kind, path in reports.items():
        p = path if path.is_absolute() else cwd / path
        if p.is_file():
            set_output(f"{kind}-report", p.as_posix())
    report = None
    jp = reports.get("json")
    if jp is not None:
        jp = jp if jp.is_absolute() else cwd / jp
        if jp.is_file():
            try:
                report = json.loads(jp.read_text(encoding="utf-8"))
            except ValueError:
                report = None
    md = render_summary(report, code, (report or {}).get("version", ""))
    _append("GITHUB_STEP_SUMMARY", md)
    if code != 0:
        print(f"::error::apiworkbench-cli exited with code {code}", flush=True)
    return code


def main(argv: list[str]) -> int:
    commands = {"resolve": cmd_resolve, "install": cmd_install, "run": cmd_run}
    if len(argv) != 2 or argv[1] not in commands:
        print(f"usage: awcli.py {'|'.join(commands)}", file=sys.stderr)
        return 2
    try:
        result = commands[argv[1]]()
    except ActionError as e:
        error(str(e))
        return 1
    return result or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
