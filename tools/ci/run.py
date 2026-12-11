#!/usr/bin/env python3
"""Run the repository's verification plan locally.

GitHub Actions is not used for this repository (see `tools/ci/plan.yml`), so this script
is the runner: it reads the plan, starts any throwaway service containers the job needs,
runs the job's steps in order, and tears the containers down again.

    uv run python tools/ci/run.py                  # every job, dependency order
    uv run python tools/ci/run.py checks e2e       # named jobs only
    uv run python tools/ci/run.py --list           # print the jobs, run nothing

Behaviour worth knowing:

* Services are published on **ephemeral loopback ports** (`-p 127.0.0.1::5432`), so this
  works on a machine that already has a database on the default port. The plan's DSNs use
  `{service}` placeholders, substituted with the port the container actually got.
* Each job waits for its services' `health` command (run inside the container) before its
  first step, and fails the job with that container's logs if the wait times out.
* A failing step stops the run immediately, with the job and step named. Containers are
  removed either way, so a Ctrl-C does not leave databases behind.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
PLAN = Path(__file__).with_name("plan.yml")
PREFIX = "qc-ci"
# A first-boot MySQL initialises InnoDB before it answers a ping. That has taken over 90 s on a
# busy machine (measured 2026-12-10, while a benchmark used the CPU) and it was still
# initialising at the old 240 s deadline on 2026-12-11 — that run failed on the timeout and
# passed on the retry, with no code change between them. The timeout is not a performance
# assertion, it is a guard against hanging forever, and a timeout prints the container's own
# log, so a real failure is still legible; 480 s keeps the guard without failing a cold start.
HEALTH_TIMEOUT = 480


class PlanError(Exception):
    """The plan is malformed, or asks for something this machine cannot do."""


def load() -> dict[str, Any]:
    data = yaml.safe_load(PLAN.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
        raise PlanError(f"{PLAN} has no `jobs` mapping")
    return data


def ordered(jobs: dict[str, Any], selected: list[str]) -> list[str]:
    """Selected jobs plus their `needs`, in the plan's declared order."""
    wanted: set[str] = set()

    def add(name: str) -> None:
        if name in wanted:
            return
        if name not in jobs:
            raise PlanError(f"unknown job {name!r}; plan has {sorted(jobs)}")
        for need in jobs[name].get("needs", []):
            add(need)
        wanted.add(name)

    for name in selected:
        add(name)
    return [name for name in jobs if name in wanted]


def run(command: str, *, cwd: Path, env: dict[str, str], step: str) -> None:
    print(f"\033[1m→ {step}\033[0m", flush=True)
    print(f"  $ {command}", flush=True)
    result = subprocess.run(command, shell=True, cwd=cwd, env=env)  # noqa: S602 - the plan is trusted, local input
    if result.returncode != 0:
        raise PlanError(f"step failed (exit {result.returncode}): {step}")


def docker(*args: str, capture: bool = False) -> str:
    command = ["docker", *args]
    if capture:
        return subprocess.check_output(command, text=True, stderr=subprocess.STDOUT).strip()
    subprocess.run(command, check=True)
    return ""


def start_service(job: str, name: str, spec: dict[str, Any]) -> tuple[str, str]:
    """Start one container; return (container name, host port)."""
    container = f"{PREFIX}-{job}-{name}"
    # A crashed previous run may have left the name behind; removing it is cheaper than
    # explaining a name collision.
    subprocess.run(["docker", "rm", "-f", container], capture_output=True)
    args = [
        "run",
        "-d",
        "--rm",
        "--name",
        container,
        "-p",
        f"127.0.0.1::{spec['container_port']}",
    ]
    for key, value in (spec.get("env") or {}).items():
        args += ["-e", f"{key}={value}"]
    args += [str(spec["image"])]
    try:
        docker(*args)
    except subprocess.CalledProcessError as error:
        raise PlanError(f"could not start {spec['image']}: {error}") from error

    published = docker("port", container, f"{spec['container_port']}/tcp", capture=True)
    # `127.0.0.1:49153`
    port = published.rsplit(":", 1)[-1]
    return container, port


def wait_for(container: str, health: str) -> None:
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        check = subprocess.run(
            ["docker", "exec", container, "sh", "-c", health],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if check.returncode == 0:
            return
        if subprocess.run(
            ["docker", "ps", "-q", "--filter", f"name={container}"],
            capture_output=True,
            text=True,
        ).stdout.strip() == "":
            break
        time.sleep(1)

    logs = subprocess.run(
        ["docker", "logs", "--tail", "20", container], capture_output=True, text=True
    )
    raise PlanError(
        f"{container} did not become healthy within {HEALTH_TIMEOUT}s "
        f"(`{health}`)\n{logs.stdout}{logs.stderr}"
    )


def run_job(job: str, spec: dict[str, Any]) -> None:
    print(f"\n\033[1;34m== {job}: {spec.get('description', '')}\033[0m", flush=True)
    containers: list[str] = []
    ports: dict[str, str] = {}
    try:
        for name, service in (spec.get("services") or {}).items():
            container, port = start_service(job, name, service)
            containers.append(container)
            ports[name] = port
            print(f"  {name}: {service['image']} on 127.0.0.1:{port}", flush=True)

        for container, name in zip(containers, ports, strict=True):
            wait_for(container, spec["services"][name]["health"])

        env = dict(os.environ)
        for key, template in (spec.get("env") or {}).items():
            try:
                env[key] = str(template).format(**ports)
            except KeyError as missing:
                raise PlanError(
                    f"{job}: env {key} refers to service {missing} which the job does not start"
                ) from missing

        for step in spec.get("steps") or []:
            run(step["run"], cwd=ROOT, env=env, step=step.get("name", step["run"]))
    finally:
        for container in containers:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local verification plan.")
    parser.add_argument("jobs", nargs="*", help="jobs to run (default: all)")
    parser.add_argument("--list", action="store_true", help="print the jobs and exit")
    args = parser.parse_args(argv)

    data = load()
    jobs: dict[str, Any] = data["jobs"]

    if args.list:
        for name, spec in jobs.items():
            needs = spec.get("needs") or []
            suffix = f" (needs {', '.join(needs)})" if needs else ""
            print(f"{name:<16} {spec.get('description', '')}{suffix}")
        return 0

    selected = args.jobs or list(jobs)
    try:
        order = ordered(jobs, selected)
        for name in order:
            run_job(name, jobs[name])
    except PlanError as error:
        print(f"\n\033[1;31m[ci] {error}\033[0m", file=sys.stderr)
        return 1
    print(f"\n\033[1;32m[ci] passed: {', '.join(order)}\033[0m")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
