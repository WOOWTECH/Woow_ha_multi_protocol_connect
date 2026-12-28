#!/usr/bin/env python3
"""Check a Home Assistant custom integration against a pinned, real Home Assistant.

Three subcommands, run in this order by CI:

  requirements  Print the pip requirements a boot needs: the integration's own
                manifest requirements, plus those of every built-in
                integration Home Assistant sets up by default or that the
                integration depends on. CI installs them *before* going
                offline, so the boot itself never touches the network.

  imports       Byte-compile every .py file of the integration, then import
                every module of it as `custom_components.<domain>.*` against
                the installed Home Assistant. Catches syntax errors and
                imports of names Home Assistant no longer has.

  boot          Boot Home Assistant twice, the way `hass` does (bootstrap,
                stages, executor, shutdown), with nothing but the integration
                under test in a fresh config directory:
                  1. create: start, create a config entry (through the real
                     config flow, or by adding it directly when the flow needs
                     a device), check the entry's state, stop.
                  2. restart: start again from the stored entry — the shape
                     every shipped box boots in — check the state, stop.
                Then read the whole log: any ERROR or CRITICAL line, or any
                WARNING about blocking, fails the check. With --offline the
                whole thing runs in a fresh network namespace with only
                loopback, and the check aborts if the network is reachable.

The boot is described by a JSON file (--spec); see `.github/ci/boot.json`:

  {
    "domain": "woow_ha_records",
    "mode": "flow",                   # or "add"
    "answers": {"user": {}},          # flow mode: step_id -> user_input
    "entry": {"title": "...", "data": {}, "options": {}, "unique_id": null},
                                      # add mode: the entry to add
    "accept_states": ["loaded"],      # ConfigEntryState values that pass
    "allow_log": ["regex", ...]       # log lines that may appear, each with a
                                      # reason in "allow_log_reasons"
  }

Exit status 0 means every check passed. The last line printed is a one-line
summary.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import pathlib
import pkgutil
import py_compile
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

# `import pathlib` rather than `from pathlib import Path`: the repos this file
# is copied into sort imports differently, and only plain imports sort the
# same under both.
Path = pathlib.Path

LOG_LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} (\w+) ")
# Always present for a custom integration, and says nothing about its health.
ALWAYS_ALLOWED = [
    r"We found a custom integration \S+ which has not been tested by Home Assistant",
]
BLOCKING = re.compile(r"blocking", re.IGNORECASE)


def _manifest(component_dir: Path) -> dict:
    return json.loads((component_dir / "manifest.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# requirements
# --------------------------------------------------------------------------


def cmd_requirements(args: argparse.Namespace) -> int:
    import homeassistant
    from homeassistant import bootstrap

    components = Path(homeassistant.__file__).parent / "components"
    custom = _manifest(Path(args.component_dir))

    wanted: set[str] = set()
    for name in (
        "CORE_INTEGRATIONS",
        "LOGGING_AND_HTTP_DEPS_INTEGRATIONS",
        "FRONTEND_INTEGRATIONS",
        "DEFAULT_INTEGRATIONS",
    ):
        wanted |= set(getattr(bootstrap, name, set()))
    wanted |= set(custom.get("dependencies") or [])
    wanted |= set(args.extra_domain or [])

    reqs: set[str] = set(custom.get("requirements") or [])
    seen: set[str] = set()
    todo = list(wanted)
    while todo:
        domain = todo.pop()
        if domain in seen:
            continue
        seen.add(domain)
        path = components / domain / "manifest.json"
        if not path.exists():
            continue
        manifest = json.loads(path.read_text(encoding="utf-8"))
        reqs |= set(manifest.get("requirements") or [])
        # after_dependencies are imported when present (analytics imports
        # hassio, for one), so their packages have to be there too.
        todo.extend(manifest.get("dependencies") or [])
        todo.extend(manifest.get("after_dependencies") or [])
    for req in sorted(reqs):
        print(req)
    return 0


# --------------------------------------------------------------------------
# imports
# --------------------------------------------------------------------------


def _stage_component(component_dir: Path, root: Path) -> Path:
    domain = _manifest(component_dir)["domain"]
    target = root / "custom_components" / domain
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        component_dir,
        target,
        ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "tests", "docs", ".devcontainer"
        ),
    )
    return target


def cmd_imports(args: argparse.Namespace) -> int:
    component_dir = Path(args.component_dir).resolve()
    domain = _manifest(component_dir)["domain"]
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="ha-imports-") as tmp:
        staged = _stage_component(component_dir, Path(tmp))
        files = sorted(staged.rglob("*.py"))
        for file in files:
            try:
                py_compile.compile(
                    str(file), doraise=True, cfile=str(Path(tmp) / "compile-check.pyc")
                )
            except py_compile.PyCompileError as err:
                failures.append(
                    f"compile {file.relative_to(staged)}: {err.msg.strip()}"
                )

        sys.path.insert(0, tmp)
        package = f"custom_components.{domain}"
        modules = [package]
        imported = 0
        try:
            pkg = importlib.import_module(package)
            imported += 1
            modules += [
                info.name
                for info in pkgutil.walk_packages(pkg.__path__, prefix=package + ".")
            ]
        except Exception as err:  # noqa: BLE001 - every failure is a finding
            failures.append(f"import {package}: {type(err).__name__}: {err}")
        for name in modules[1:]:
            try:
                importlib.import_module(name)
                imported += 1
            except Exception as err:  # noqa: BLE001
                failures.append(f"import {name}: {type(err).__name__}: {err}")

    for failure in failures:
        print(f"FAIL {failure}")
    print(
        f"imports: {domain}: {len(files)} files compiled, "
        f"{imported}/{len(modules)} modules imported, {len(failures)} failures"
    )
    return 1 if failures else 0


# --------------------------------------------------------------------------
# boot
# --------------------------------------------------------------------------


def _network_reachable() -> bool:
    for host in ("1.1.1.1", "8.8.8.8", "140.82.112.3"):
        try:
            socket.create_connection(
                (host, 53 if host != "140.82.112.3" else 443), timeout=2
            ).close()
            return True
        except OSError:
            continue
    return False


# A box with its LAN cable in and no way out: loopback, plus one interface with
# an address and a multicast route (zeroconf needs both to start), and no
# default route, so anything that reaches for the internet fails at once.
NETNS_SETUP = (
    "ip link set lo up"
    " && ip link add ci0 type dummy"
    " && ip addr add 192.168.250.2/24 dev ci0"
    " && ip link set ci0 multicast on up"
    " && ip route add 224.0.0.0/4 dev ci0"
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


CONFIGURATION_YAML = """\
homeassistant:
  name: CI
  latitude: 25.0330
  longitude: 121.5654
  elevation: 10
  unit_system: metric
  time_zone: Asia/Taipei
  country: TW
  currency: TWD
  language: en

http:
  server_port: {port}

logger:
  default: info
"""


def _phase(phase: str, config_dir: Path, spec: dict, result_file: Path) -> int:
    """One boot of Home Assistant, in this process. Called via a subprocess."""
    from homeassistant import bootstrap, config_entries, runner
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.loader import async_get_integration

    domain = spec["domain"]
    accept = set(spec.get("accept_states") or ["loaded"])
    result: dict = {"phase": phase, "ok": False}

    async def ci_run(runtime_config: runner.RuntimeConfig) -> int:
        hass = await bootstrap.async_setup_hass(runtime_config)
        if hass is None:
            result["error"] = "bootstrap returned no Home Assistant"
            return 1
        if hass.config.recovery_mode:
            result["error"] = "Home Assistant started in recovery mode"
            return 1

        started = asyncio.Event()
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, lambda _e: started.set()
        )
        run_task = asyncio.create_task(hass.async_run())
        try:
            await asyncio.wait_for(
                started.wait(), timeout=spec.get("start_timeout", 300)
            )
        except TimeoutError:
            result["error"] = "Home Assistant did not reach STARTED"
            await hass.async_stop()
            await run_task
            return 1
        result["started_s"] = round(time.monotonic() - t0, 1)

        try:
            if phase == "create":
                if spec.get("mode", "flow") == "flow":
                    flow = hass.config_entries.flow
                    res = await flow.async_init(
                        domain, context={"source": config_entries.SOURCE_USER}
                    )
                    steps = []
                    for _ in range(20):
                        if res["type"] not in ("form", "menu"):
                            break
                        step = res["step_id"]
                        steps.append(step)
                        if res.get("errors"):
                            result["error"] = (
                                f"flow step {step!r} errors: {res['errors']}"
                            )
                            break
                        answer = (spec.get("answers") or {}).get(step, {})
                        res = await flow.async_configure(
                            res["flow_id"], user_input=answer
                        )
                    result["flow_steps"] = steps
                    result["flow_result"] = str(res["type"])
                    if str(res["type"]) not in (
                        "create_entry",
                        "FlowResultType.CREATE_ENTRY",
                    ):
                        result.setdefault(
                            "error", f"flow ended in {res['type']}: {res.get('reason')}"
                        )
                else:
                    integration = await async_get_integration(hass, domain)
                    cf = await integration.async_get_platform("config_flow")
                    handler = config_entries.HANDLERS[domain]
                    seed = spec.get("entry") or {}
                    entry = config_entries.ConfigEntry(
                        data=seed.get("data", {}),
                        discovery_keys={},
                        domain=domain,
                        minor_version=getattr(handler, "MINOR_VERSION", 1),
                        options=seed.get("options", {}),
                        source=config_entries.SOURCE_USER,
                        subentries_data=None,
                        title=seed.get("title", domain),
                        unique_id=seed.get("unique_id"),
                        version=getattr(handler, "VERSION", 1),
                    )
                    del cf
                    await hass.config_entries.async_add(entry)
                await hass.async_block_till_done()

            # Let whatever the integration scheduled after setup run and log,
            # and let a setup that is still in progress finish one way or the
            # other before its state is read.
            await asyncio.sleep(spec.get("settle_seconds", 10))
            entries = hass.config_entries.async_entries(domain)
            result["entries"] = [
                {"title": e.title, "state": str(e.state.value)} for e in entries
            ]
            if not entries:
                result.setdefault("error", f"no {domain} config entry")
            elif any(e.state.value not in accept for e in entries):
                states = [e.state.value for e in entries]
                result.setdefault(
                    "error", f"entry state {states} not in {sorted(accept)}"
                )
            result["ok"] = "error" not in result
        except Exception as err:  # noqa: BLE001 - reported, not raised
            result["error"] = f"{type(err).__name__}: {err}"
        finally:
            await hass.async_stop()
        return await run_task

    t0 = time.monotonic()
    # Opened now: once Home Assistant has run, its loop guard reports a plain
    # open() in this thread as a blocking call, and that would land in the log.
    out = result_file.open("w", encoding="utf-8")
    runner.setup_and_run_hass = ci_run
    runtime = runner.RuntimeConfig(
        config_dir=str(config_dir),
        skip_pip=True,
        log_file=str(config_dir / f"home-assistant.{phase}.log"),
        log_no_color=True,
    )
    code = runner.run(runtime)
    result["exit_code"] = code
    out.write(json.dumps(result, indent=1))
    out.close()
    return 0 if result["ok"] and code == 0 else 1


def _scan_log(path: Path, allow: list[str]) -> tuple[list[str], int]:
    allowed = [re.compile(p) for p in ALWAYS_ALLOWED + allow]
    bad: list[str] = []
    warnings = 0
    if not path.exists():
        return [f"{path.name}: log missing"], 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_LINE.match(line)
        if not match:
            continue
        level = match.group(1)
        if level == "WARNING":
            warnings += 1
        failing = level in ("ERROR", "CRITICAL") or (
            level == "WARNING" and BLOCKING.search(line)
        )
        if failing and not any(p.search(line) for p in allowed):
            bad.append(line[:400])
    return bad, warnings


def cmd_boot(args: argparse.Namespace) -> int:
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    component_dir = Path(args.component_dir).resolve()

    if args.offline and not os.environ.get("HA_CHECK_IN_NETNS"):
        env = dict(os.environ, HA_CHECK_IN_NETNS="1")
        cmd = [
            "unshare",
            "-rn",
            "sh",
            "-c",
            NETNS_SETUP + ' && exec "$@"',
            "sh",
            sys.executable,
            *sys.argv,
        ]
        return subprocess.call(cmd, env=env)
    if args.offline and _network_reachable():
        print("FAIL boot: --offline was asked for but the network is reachable")
        return 1

    from homeassistant.const import __version__ as ha_version

    keep = Path(args.keep) if args.keep else None
    tmp = Path(tempfile.mkdtemp(prefix="ha-boot-"))
    config_dir = tmp / "config"
    config_dir.mkdir()
    (config_dir / "configuration.yaml").write_text(
        CONFIGURATION_YAML.format(port=_free_port()), encoding="utf-8"
    )
    _stage_component(component_dir, config_dir)

    failures: list[str] = []
    summaries: list[str] = []
    for phase in ("create", "restart"):
        result_file = tmp / f"{phase}.json"
        with (tmp / f"{phase}.console.txt").open("w") as console:
            code = subprocess.call(
                [
                    sys.executable,
                    __file__,
                    "_phase",
                    phase,
                    str(config_dir),
                    str(Path(args.spec).resolve()),
                    str(result_file),
                ],
                stdout=console,
                stderr=subprocess.STDOUT,
            )
        result = json.loads(result_file.read_text()) if result_file.exists() else {}
        bad, warnings = _scan_log(
            config_dir / f"home-assistant.{phase}.log", spec.get("allow_log") or []
        )
        states = ",".join(e["state"] for e in result.get("entries", [])) or "-"
        summaries.append(
            f"{phase}: started in {result.get('started_s', '?')}s, entry {states}, "
            f"{len(bad)} failing log lines, {warnings} warnings"
        )
        if code != 0 or not result.get("ok"):
            failures.append(f"{phase}: {result.get('error', f'exit code {code}')}")
        failures += [f"{phase} log: {line}" for line in bad]

    if keep:
        shutil.rmtree(keep, ignore_errors=True)
        shutil.copytree(tmp, keep)
    shutil.rmtree(tmp, ignore_errors=True)

    for failure in failures:
        print(f"FAIL {failure}")
    for summary in summaries:
        print(f"  {summary}")
    print(
        f"boot: {spec['domain']} on Home Assistant {ha_version}"
        f"{' offline' if args.offline else ''}: "
        f"{'PASS' if not failures else 'FAIL'} ({len(failures)} failures)"
    )
    return 1 if failures else 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "_phase":
        _, _, phase, config_dir, spec, result_file = sys.argv
        return _phase(
            phase,
            Path(config_dir),
            json.loads(Path(spec).read_text(encoding="utf-8")),
            Path(result_file),
        )

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("requirements")
    p.add_argument("component_dir")
    p.add_argument("--extra-domain", action="append")
    p.set_defaults(func=cmd_requirements)
    p = sub.add_parser("imports")
    p.add_argument("component_dir")
    p.set_defaults(func=cmd_imports)
    p = sub.add_parser("boot")
    p.add_argument("component_dir")
    p.add_argument("--spec", required=True)
    p.add_argument("--offline", action="store_true")
    p.add_argument("--keep", help="copy the config dir and logs here afterwards")
    p.set_defaults(func=cmd_boot)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
