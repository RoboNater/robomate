"""Start and stop a checkout's hub, and answer its operator questions."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

from agent_hub_common import (
    MAX_STATEMENT_BYTES,
    SHA_HEX_40_RE,
    HubSettings,
    load_or_create_token,
    read_token_file,
    reserve_stdout,
)
from agent_hub_common.compatibility import installed_version, source_revision
from agent_hub_common.constants import UNKNOWN
from agent_hub_common.discovery import (
    BINDING_FILENAME,
    HUB_ID_ENV,
    Binding,
    DiscoveryError,
    HubEndpoint,
    HubPlacement,
    LocalHub,
    Repository,
    checkout_git_dir,
    create_hub_dirs,
    derive_hub_name,
    ensure_excluded,
    entry_hub,
    find_hub,
    hub_checkout,
    is_legacy_state_dir,
    is_linked_worktree,
    legacy_state_dir,
    local_hub,
    plan_hub_placement,
    read_binding,
    read_hub_json,
    repository_dir,
    resolve_checkout,
    resolve_repository,
    select_hub,
    stale_partial_text,
    state_dir,
    token_file,
    validate_agent_name,
    validate_hub_name,
    verify_local_hub,
    write_binding,
    write_hub_json,
)
from agent_hub_common.grants import parse_ttl_seconds
from agent_hub_common.logging_setup import default_log_file, setup_hub_logging
from agent_hub_common.registry import (
    HEALTHZ_LIVE_PID_TIMEOUT_S,
    HEALTHZ_TIMEOUT_S,
    RegistryError,
    check_healthz,
    hub_entries,
    live_entries,
    mark_stopped,
    operator_token_path,
    process_alive,
    recorded_entries,
    register,
)
from agent_hub_common.registry import (
    forget as forget_entry,
)
from agent_hub_common.relocation import relocate_hub, relocation_targets
from agent_hub_common.sharing import SHARING_RETRY_DELAYS_S, retry_sharing_violation
from agent_hub_common.startup import stage
from agent_hub_common.startup import stages as startup_stages
from agent_hub_common.stdio import escape_terminal_controls, escape_unencodable_output
from agent_hub_common.workspace import create_clone

if TYPE_CHECKING:
    from agent_hub.forge_preflight import PreflightCheck
    from agent_hub.gitlab_gate import GitLabProject
    from agent_hub.merge_gate import GitHubProject


DEFAULT_BASE_PORT = 8420


def _first_free_base() -> int:
    """Base of the first-free port scan (#198).

    Production default is 8420. Tests set ROBOMATE_BASE_PORT to a reserved
    high port block so the scan does not share 842x with other hubs or test
    runs on the same host.
    """

    raw = os.environ.get("ROBOMATE_BASE_PORT", "").strip()
    if not raw:
        return DEFAULT_BASE_PORT
    try:
        base = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"ROBOMATE_BASE_PORT must be an integer, got {raw!r}") from exc
    if not 1 <= base <= 65535:
        raise RuntimeError(f"ROBOMATE_BASE_PORT must be between 1 and 65535, got {raw!r}")
    return base


# Errors that make the first-free scan move on to the next port: the port is
# in use (EADDRINUSE, WSAEADDRINUSE 10048), or this process may not bind it
# (EACCES, WSAEACCES 10013: a Windows excluded range or an exclusive holder,
# or a privileged port on POSIX) (#229).
_SKIPPED_BIND_ERRORS = frozenset({errno.EADDRINUSE, 10048, errno.EACCES, 10013})


def _bind(
    host: str, port: int | None, avoid: frozenset[int] = frozenset()
) -> tuple[socket.socket, int]:
    """Bind the pinned or saved port, or the first free one from the base not in `avoid`.

    The first-free scan skips ports in use or forbidden to this process. A
    pinned or saved port is never moved: any bind failure stops startup, since
    remote agents are configured with that port (#229).
    """

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    base = DEFAULT_BASE_PORT if port is not None else _first_free_base()
    if port is not None:
        ports: Iterator[int] = iter([port])
    else:
        ports = (p for p in range(base, 65536) if p not in avoid)
    for candidate in ports:
        sock = socket.socket(family, socket.SOCK_STREAM)
        if sys.platform != "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, candidate))
            sock.listen()
            return sock, candidate
        except OSError as exc:
            sock.close()
            if port is not None or exc.errno not in _SKIPPED_BIND_ERRORS:
                raise RuntimeError(
                    f"port {candidate} is unavailable; choose --port: {exc}"
                ) from exc
    raise RuntimeError(f"no free port from {base} upward")


# Long enough for a loaded host (a CI runner mid-suite) to answer: at 2 s,
# `down` and `answer` timed out against a live hub (#207).
_RPC_TIMEOUT_S = 15.0
# `hub.submit` runs forge preflight in-request: GitLab up to 3 base + 2 policy
# `glab` calls, GitHub up to 2 `gh` calls, each allowed 30 s (worst-case ~150 s).
# A 15 s client timeout would report failure while the hub goes on to queue the
# run and emit `work_submitted`, and a retry then fails -32002 (r1-1). Submit
# gets its own deadline above that worst case.
_SUBMIT_RPC_TIMEOUT_S = 180.0


def _timed_out(exc: BaseException) -> bool:
    """Whether a urllib failure is a timeout, not a refused or reset connection."""

    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, TimeoutError)
    return isinstance(exc, TimeoutError)


def _rpc(
    url: str,
    token: str,
    method: str,
    *,
    operator_token: str | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = _RPC_TIMEOUT_S,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if operator_token is not None:
        headers["X-Robomate-Operator"] = operator_token
    request = urllib.request.Request(
        f"{url.rstrip('/')}/rpc",
        data=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        ).encode(),
        headers=headers,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        result: dict[str, Any] = json.load(response)
    if "error" in result:
        error = result["error"]
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            raise RuntimeError(f"hub refused {method}: {error['message']} ({error.get('code')})")
        raise RuntimeError(str(error))
    value = result["result"]
    if not isinstance(value, dict):
        raise RuntimeError("invalid hub RPC response")
    return value


class HubLockBusy(RuntimeError):
    """Another process holds this hub's up.lock (it is running or starting)."""


@contextmanager
def _hub_lock(state: Path) -> Iterator[None]:
    """Hold this hub's OS file lock for its lifetime, including startup.

    The lock is per hub, in its state directory: it never blocks a sibling hub.

    Raises HubLockBusy when another process holds the lock (the hub is
    running or starting).
    """

    fd = os.open(state / "up.lock", os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        try:
            if sys.platform == "win32":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            info = read_hub_json(state) or {}
            url = info.get("url")
            message = f"hub already running at {url}" if url else "hub already starting"
            raise HubLockBusy(message) from exc
        yield
    finally:
        try:
            if locked:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


async def gitlab_preflight(origin: str) -> list[PreflightCheck]:
    """Run the GitLab startup preflight, importing the forge stack only here (#378)."""

    from agent_hub.forge_preflight import gitlab_preflight as run_gitlab_preflight

    return await run_gitlab_preflight(origin)


async def serve_http(
    settings: HubSettings,
    sockets: list[socket.socket],
    hub_info: dict[str, Any],
    on_started: Callable[[], None],
) -> None:
    """Serve the hub, importing the FastAPI/uvicorn stack only when `up` serves (#378)."""

    from agent_hub.main import serve_http as run_serve_http

    await run_serve_http(settings, sockets, hub_info, on_started)


async def _up(args: argparse.Namespace) -> None:
    escape_unencodable_output()
    # Always on (#372): a startup that stalls names on stderr the last stage
    # it reached, in CI diagnostics and in an operator's terminal alike.
    with startup_stages():
        stage("command started")
        repo = resolve_repository(Path.cwd(), probe_cli=args.forge is None)
        stage("repository resolved")
        if args.forge:
            repo = replace(repo, forge=args.forge)
        if args.name is not None:
            validate_hub_name(args.name)
        placement = plan_hub_placement(repo, args.name)
        create_hub_dirs(placement)
        with _hub_lock(placement.state_dir):
            stage("checkout lock held")
            await _run_up(args, repo, placement)


def _hub_name(requested: str | None, recorded: object, checkout: Path) -> str:
    """The recorded name, else the requested or derived one (spec §4 "Hub name")."""

    if recorded:
        if requested is not None and requested != recorded:
            raise RuntimeError(
                f"this hub is named {recorded!r}; a hub's name is fixed once recorded, "
                "because agent worktrees and branches carry it"
            )
        return str(recorded)
    return validate_hub_name(requested) if requested is not None else derive_hub_name(checkout)


def _entry_port(entry: dict[str, Any]) -> int | None:
    port = entry.get("port") or urllib.parse.urlparse(str(entry.get("url") or "")).port
    return int(port) if port else None


async def _run_up(args: argparse.Namespace, repo: Repository, placement: HubPlacement) -> None:
    # Deferred so the non-serving commands keep pydantic out of `import robomate.cli` (#647).
    from agent_hub_common.config_layers import load_config_layers

    directory = placement.state_dir
    layered_config = load_config_layers(
        hub_config=directory / "config.toml",
        git_common_dir=repo.git_common_dir,
    )
    for warning in layered_config.warnings:
        print(f"Warning: {warning}", flush=True)
    if placement.legacy:
        ensure_excluded(repo.git_common_dir)
    old = read_hub_json(directory) or {}
    old_pid = int(old.get("pid") or 0)
    if old_pid and old.get("url") and process_alive(old_pid):
        health = check_healthz(str(old["url"]), HEALTHZ_LIVE_PID_TIMEOUT_S)
        if health.hub_id is not None and health.hub_id == old.get("hub_id"):
            raise RuntimeError(f"hub already running at {old['url']}")
        # Silent, with its process alive: most likely the hub itself, too busy
        # to answer. Starting another over it would share its state (#230).
        if health.timed_out:
            raise RuntimeError(
                f"hub at {old['url']} {health.describe()}; recorded pid {old_pid} is alive. "
                "Wait for it, or stop it with robomate down"
            )
    stage("previous hub checked")
    hub_id = str(old.get("hub_id") or uuid.uuid4().hex)
    # A hub forgotten with `robomate forget` (#159) carries an explicit
    # `released_port` marker in hub.json: its port counts as released, so the
    # next up takes the first free port instead of reusing a saved one, and
    # says so once the new port is known. Registry absence alone means
    # nothing: a hub.json written without registering (or a lost registry)
    # keeps its saved port pinned, as before.
    released_port: int | None = None
    if old.get("hub_id") == hub_id and old.get("released_port") is not None:
        try:
            released_port = int(old["released_port"])
        except (TypeError, ValueError):
            released_port = None
    recorded = old.get("name")
    if recorded and args.name is not None and args.name != recorded:
        # A name is claimed only while its hub is registered. A hub whose
        # registry entry is gone (forgotten with `robomate forget`, #159) may
        # be renamed explicitly at its next up, since a sibling hub may have
        # taken the old name; otherwise the name stays fixed because agent
        # worktrees and branches carry it.
        if any(item.get("hub_id") == hub_id for item in hub_entries()):
            raise RuntimeError(
                f"this hub is named {recorded!r}; a hub's name is fixed once recorded, "
                "because agent worktrees and branches carry it"
            )
        name = validate_hub_name(args.name)
    else:
        name = _hub_name(args.name, old.get("name"), repo.root)
    # M2 Step 7b (#314): `robomate up --agents a,b,c` names are validated
    # here; worktrees are created after the hub identity is recorded (below),
    # via the same WorktreeManager `hub.workspace` uses (r1-2). `robomate
    # workspace` goes through the operator-only `hub.workspace` RPC once the
    # hub answers; `up --agents` creates directly in the starting hub after
    # `hub.json`/registry claim so a refused name never leaves locked
    # worktrees bound to an unrecorded hub_id.
    up_agents: list[str] = []
    if getattr(args, "agents", None):
        seen: set[str] = set()
        for raw in str(args.agents).split(","):
            item = raw.strip()
            if not item:
                continue
            cleaned = validate_agent_name(item)
            if cleaned not in seen:
                seen.add(cleaned)
                up_agents.append(cleaned)
    identity = {
        "hub_id": hub_id,
        "name": name,
        "checkout": str(repo.root),
        # The same directory, for readers from before checkout scope (#147),
        # and for hub.info and hub.status callers such as the #133 driver.
        "repo_root": str(repo.root),
        "git_common_dir": str(repo.git_common_dir),
    }
    entry = identity | {
        "state_dir": str(directory),
        "token_file": str(placement.token_file),
    }
    if placement.legacy and is_linked_worktree(repo.root, repo.git_common_dir):
        print(
            f"Warning: this hub's state is in {directory}, inside a linked worktree; "
            "`git worktree remove` deletes it, with the hub's history and run reports. "
            "Move it out of the checkout with robomate relocate while the hub is stopped.",
            flush=True,
        )
    if repo.forge == "unknown":
        print(
            "Warning: forge is unknown; check_merge_gate will use the GitHub gate. "
            "Choose --forge github|gitlab to override. An orchestrator join is refused "
            "on a hub whose forge is unknown, so restart with "
            "`robomate up --forge github` or `robomate up --forge gitlab` before joining.",
            flush=True,
        )
    elif repo.forge == "gitlab":
        checks = await gitlab_preflight(repo.origin)
        for check in checks:
            print(f"{check.status.upper()}: {check.name}: {check.detail}", flush=True)
        if any(check.status == "refuse" for check in checks):
            raise RuntimeError(
                "GitLab preflight refused startup; disable the named unsupported "
                "settings or correct the origin before running up again"
            )
    # The owner binding (spec §4) is this checkout's own record of the hub it
    # owns and where its state and token are; it holds no token. It is written
    # with the identity, before hub.json, so a sibling `up` of this checkout
    # that looks while this one starts finds the hub bound, and meets the
    # lock, not a "name taken" directory.
    git_dir = checkout_git_dir(repo.root)
    previous_binding = read_binding(git_dir)
    binding = Binding("owner", hub_id, name, repo.root, directory, placement.token_file)
    if previous_binding != binding:
        write_binding(git_dir, binding)
    # Record the identity, then claim the name among the repository's hubs
    # before anything starts. The registry prunes an entry without hub.json,
    # so the file comes first, and is restored if the name is refused (the
    # binding with it).
    # `released_port` was read above from the forget marker in hub.json: while
    # it is set the startup entry claims no port, so the released port is
    # reusable by a sibling hub at once.
    write_hub_json(directory, old | identity)
    stage("identity written")
    try:
        register(
            entry
            | (
                {"url": None, "port": None, "pid": None}
                if released_port is not None and args.port is None
                else {"url": old.get("url"), "port": old.get("port"), "pid": None}
            )
        )
    except RegistryError:
        # Attempt both restorations even if one fails; neither may hide the
        # registry error that caused startup to fail.
        try:
            if old:
                write_hub_json(directory, old)
            else:
                retry_sharing_violation(
                    lambda: (directory / "hub.json").unlink(missing_ok=True),
                    SHARING_RETRY_DELAYS_S,
                )
        except Exception as exc:
            print(f"Warning: could not restore hub metadata: {exc}", file=sys.stderr)
        try:
            if previous_binding is not None:
                write_binding(git_dir, previous_binding)
            else:
                retry_sharing_violation(
                    lambda: (git_dir / BINDING_FILENAME).unlink(missing_ok=True),
                    SHARING_RETRY_DELAYS_S,
                )
        except Exception as exc:
            print(f"Warning: could not restore checkout binding: {exc}", file=sys.stderr)
        raise
    stage("registered")
    if args.port is not None:
        requested_port = args.port
        released_port = None
    elif released_port is not None:
        requested_port = None
    else:
        requested_port = old.get("port")
    taken = frozenset(
        port
        for item in hub_entries()
        if item.get("hub_id") != hub_id and (port := _entry_port(item)) is not None
    )
    stage("registry listed")
    # Validate the operator-token path before binding (#192): an unsafe path
    # inside the repository or hub state is refused with the token-path
    # diagnostic even when the saved or requested port is occupied. Binding
    # first would mask it with the port-unavailable diagnostic.
    _validate_operator_token_path(operator_token_path(), repo, placement)
    sock, port = _bind(
        args.bind, int(requested_port) if requested_port is not None else None, taken
    )
    stage(f"socket bound to port {port}")
    # Worktrees for `up --agents` are created here, after `hub.json`/registry
    # claim and a successful port bind, so a refused name (RegistryError above)
    # never leaves locked worktrees bound to an unrecorded hub_id (r1-2).
    if up_agents:
        if layered_config.worktree_root is None:
            raise RuntimeError("hub has no worktree root; cannot create agent worktrees")
        from agent_hub.worktrees import WorktreeManager

        _up_manager = WorktreeManager(
            hub_id=hub_id,
            hub_name=name,
            checkout=repo.root,
            git_common_dir=repo.git_common_dir,
            default_branch=repo.default_branch,
            worktree_root=layered_config.worktree_root,
            state_dir=directory,
            token_file=placement.token_file,
        )
        for agent in up_agents:
            _up_path, _ = _up_manager.ensure(agent)
            print(str(_up_path), flush=True)
        stage("agent worktrees ready")
    overlay = dict(os.environ)
    overlay.update(
        {
            "HUB_STATE_DIR": str(directory),
            "HUB_HOST": args.bind,
            "HUB_PORT": str(port),
            "HUB_DB_PATH": str(directory / "hub.db"),
            "HUB_TOKEN_FILE": str(placement.token_file),
            "HUB_CALL_ACCOUNTING": "0" if args.no_call_accounting else "1",
            # `up` writes its hub log to its own state directory (#652), so
            # like the other values it sets it ignores an exported HUB_LOG_FILE.
            "HUB_LOG_FILE": str(default_log_file(directory)),
        }
    )
    overlay.pop("HUB_TOKEN", None)
    if args.public_url:
        overlay["HUB_PUBLIC_URL"] = args.public_url
    try:
        settings = HubSettings.from_env(overlay)
        # One shared setup with the `hub` entry point (#652): the level comes
        # from HUB_LOG_LEVEL, which `up` honours because it does not set it.
        setup_hub_logging(settings.log_level, settings.log_file)
        stage("settings resolved")
        load_or_create_token(settings.token, settings.token_file)
        stage("token ready")
        _provision_operator_token(settings, repo, placement)
        stage("operator token provisioned")
        info: dict[str, Any] = {
            **identity,
            "origin": repo.origin,
            "forge": repo.forge,
            "default_branch": repo.default_branch,
            "url": settings.public_url,
            "port": port,
            "pid": os.getpid(),
            "started_at": datetime.now(UTC).isoformat(),
            "robomate_version": installed_version("robomate-cli"),
        }

        def started() -> None:
            stage("serving")
            # No marker between these two: the gap stays as short as it was,
            # since `ls` can read the registry in it (#350). hub.json shows it.
            write_hub_json(directory, info)
            register(entry | {"url": settings.public_url, "port": port, "pid": os.getpid()})
            stage("registered live")
            print(f"Hub {name} running at {settings.public_url}", flush=True)
            if released_port is not None and released_port != port:
                print(
                    f"Hub {name} previously used port {released_port}; its port was "
                    f"released, so it now runs at port {port}. Remote agents "
                    "configured with the old port need the new one.",
                    flush=True,
                )
            elif released_port is not None:
                print(
                    f"Hub {name} port {port} was released; it was still the first "
                    "free port, so the hub reuses it.",
                    flush=True,
                )
            print(f"Hub checkout: {repo.root}", flush=True)
            print(f"Hub state: {directory}", flush=True)
            print(f"ROBOMATE_HUB_URL={settings.public_url}", flush=True)
            print(f"ROBOMATE_TOKEN_FILE={settings.token_file}", flush=True)

        try:
            await serve_http(settings, [sock], info, started)
        finally:
            # The shutdown write can hit a transient Windows sharing
            # violation while a reader holds hub.json (#114). It must never
            # skip mark_stopped, so the registry update runs even if the
            # read or write still fails after retries.
            try:
                current = read_hub_json(directory)
                if (
                    current
                    and current.get("hub_id") == info["hub_id"]
                    and current.get("pid") == os.getpid()
                ):
                    current["pid"] = None
                    current["started_at"] = None
                    write_hub_json(directory, current)
            finally:
                mark_stopped(hub_id, pid=os.getpid())
    finally:
        sock.close()


def _operator_token_off_limits(repo: Repository, placement: HubPlacement) -> tuple[Path, ...]:
    """Where agents read: the repository, the hub's state and token, and its namespace."""

    places = [
        repo.root,
        placement.state_dir,
        placement.token_file.parent,
        repository_dir(repo.git_common_dir),
    ]
    if not placement.legacy:
        # `<worktree_root>/<hub>/` also holds the hub's agent worktrees (spec §6).
        places.append(placement.state_dir.parent)
    return tuple(places)


def _validate_operator_token_path(
    path: Path | None, repo: Repository, placement: HubPlacement
) -> Path | None:
    """Refuse an operator-token path inside the repository or hub state (#128, #192).

    Pure validation without creating any credential, so `_run_up` can run it
    before binding the port. The token and its path are never printed.
    """

    if path is None:
        return None
    resolved = path.resolve()
    for place in _operator_token_off_limits(repo, placement):
        if resolved.is_relative_to(place.resolve()):
            raise RuntimeError(
                f"the operator token file must not be inside the repository or the "
                f"hub's state ({place})"
            )
    return resolved


def _provision_operator_token(
    settings: HubSettings, repo: Repository, placement: HubPlacement
) -> None:
    """Create the operator credential beside the machine registry (#128).

    Agents read the repository, its checkouts and the hub's state, so a path
    into any of them is refused rather than handing them the one credential
    they must not hold. The token and its path are never printed.
    """

    resolved = _validate_operator_token_path(settings.operator_token_file, repo, placement)
    if resolved is None:
        return
    resolved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    load_or_create_token(None, resolved, label="operator token")


def _connect(selector: str | None) -> tuple[HubEndpoint, LocalHub | None]:
    """The selected or discovered hub's endpoint, and the local hub when one was found."""

    hub = find_hub(Path.cwd(), selector=selector)
    if isinstance(hub, LocalHub):
        verify_local_hub(hub)
        return hub.endpoint(), hub
    return hub, None


def _pinned_label(hub_id: str) -> str:
    """A pinned hub as messages name it: its registered name and id, else its id."""

    for entry in recorded_entries():
        if str(entry.get("hub_id")) == hub_id:
            name = entry.get("name")
            return f"hub {name} ({hub_id})" if name else f"hub {hub_id}"
    return f"hub {hub_id}"


def _refuse_pinned_down(selector: str | None) -> None:
    """Refuse `down` when the launcher's pin and this checkout name different hubs (#541).

    `find_hub` ranks `ROBOMATE_HUB_ID` above the checkout binding (#511), so in
    a launched agent's environment a hand-run smoke `robomate down` from the
    smoke checkout would stop the run's hub: an operator-only action. That
    mismatch is the smoke state, so refuse and name both hubs instead of acting.
    """

    if selector is not None:
        return
    pinned = (os.environ.get(HUB_ID_ENV) or "").strip()
    if not pinned:
        return
    try:
        checkout, _ = resolve_checkout(Path.cwd())
    except DiscoveryError:
        return
    bound = local_hub(checkout)
    if bound is None or bound.hub_id == pinned:
        return
    raise DiscoveryError(
        f"refusing to stop pinned {_pinned_label(pinned)}: checkout {checkout} is bound "
        f"to {bound.label()} ({bound.hub_id}). {HUB_ID_ENV} names the launcher's hub, "
        "not this checkout's; stop this checkout's hub with "
        "`robomate down --hub <name | hub_id | checkout path>`"
    )


def _down(selector: str | None) -> None:
    _refuse_pinned_down(selector)
    endpoint, hub = _connect(selector)
    label = hub.label() if hub is not None else "hub"
    operator_token = read_token_file(operator_token_path(), "operator token")
    try:
        result = _rpc(endpoint.url, endpoint.token, "hub.shutdown", operator_token=operator_token)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"{label} at {endpoint.url} rejected shutdown (HTTP {exc.code})"
        ) from exc
    except (OSError, urllib.error.URLError) as exc:
        pid = int(hub.info.get("pid") or 0) if hub is not None else 0
        # Name the stale state a hung or killed `up` left behind (#301).
        stale = ""
        if hub is not None:
            stale = (
                f"; stale state remains in {hub.state_dir / 'hub.json'} "
                f"(hub_id {hub.hub_id}, pid {pid or '-'}, "
                f"port {hub.info.get('port') or '-'})"
            )
        if _timed_out(exc):
            alive = f"; pid {pid} is still alive" if process_alive(pid) else ""
            raise RuntimeError(
                f"{label} at {endpoint.url} did not answer shutdown within "
                f"{_RPC_TIMEOUT_S:g} s{alive}{stale}"
            ) from exc
        if process_alive(pid):
            raise RuntimeError(
                f"{label} at {endpoint.url} is unreachable; pid {pid} is still alive{stale}"
            ) from exc
        raise RuntimeError(f"{label} at {endpoint.url} is not running{stale}") from exc
    if not result.get("stopping"):
        raise RuntimeError("hub did not acknowledge shutdown")
    print(f"Stopping {label} at {endpoint.url}")


def _down_all(as_json: bool) -> None:
    """Stop every live hub in the machine registry (operator-only, #159).

    Uses the operator credential, as `robomate down` does. Reports what was
    stopped and what failed; hub state and run reports are kept.
    """

    entries = live_entries()
    if not entries:
        if as_json:
            print(json.dumps([]))
        else:
            print("No live hubs.")
        return
    operator_token = read_token_file(operator_token_path(), "operator token")
    outcomes: list[dict[str, Any]] = []
    for entry in entries:
        name = entry.get("name") or "(unnamed)"
        url = str(entry.get("url") or "")
        hub_id = str(entry.get("hub_id") or "")
        try:
            token = token_file(entry).read_text(encoding="utf-8").strip()
            result = _rpc(url, token, "hub.shutdown", operator_token=operator_token)
            if not result.get("stopping"):
                raise RuntimeError("hub did not acknowledge shutdown")
            outcomes.append({"hub_id": hub_id, "name": name, "url": url, "stopped": True})
            if not as_json:
                print(f"Stopping hub {name} at {url}")
        except (
            OSError,
            ValueError,
            KeyError,
            urllib.error.URLError,
            urllib.error.HTTPError,
            RuntimeError,
        ) as exc:
            outcomes.append(
                {"hub_id": hub_id, "name": name, "url": url, "stopped": False, "error": str(exc)}
            )
            if not as_json:
                print(f"Failed to stop hub {name} at {url}: {exc}")
    if as_json:
        print(json.dumps(outcomes))
    elif outcomes and all(item["stopped"] for item in outcomes):
        print(f"Stopped {len(outcomes)} hub(s).")
    if any(not item["stopped"] for item in outcomes):
        failed = sum(1 for item in outcomes if not item["stopped"])
        raise RuntimeError(f"failed to stop {failed} of {len(outcomes)} hub(s)")


# Joined launcher and certification children carry these; an operator's shell
# does not. `robomate forget` is operator-only, and its name shares the
# `robomate forge` string prefix that Claude Code's `robomate forge*`
# excludedCommands matches (#1034). Refusing while any marker is set keeps the
# excluded command from changing the machine registry; clearing a marker needs
# a different command line, which no longer matches the exclusion and stays in
# the sandbox.
AGENT_CONTEXT_ENV_MARKERS = (
    "AGENT_NAME",
    HUB_ID_ENV,
    "ROBOMATE_HUB_URL",
    "ROBOMATE_LAUNCH_HUB_CHECKOUT",
    "ROBOMATE_TOKEN",
    "ROBOMATE_TOKEN_FILE",
)


def _refuse_operator_only_in_agent_context(command: str) -> None:
    """Refuse an operator-only command under a launched agent's environment (#1034)."""

    present = sorted(name for name in AGENT_CONTEXT_ENV_MARKERS if os.environ.get(name, "").strip())
    if present:
        raise RuntimeError(
            f"robomate {command} is operator-only and refuses to run in a launched agent "
            f"environment ({', '.join(present)} is set); run it from the operator's shell"
        )


def _forget(selectors: list[str], forget_all: bool, as_json: bool) -> None:
    """Forget stopped hubs: remove the registry entry and release
    the port; keep the stored state (#159).

    Nothing is deleted: hub.db and run reports stay. hub.json keeps its
    identity and last address, records the released port, and clears pid and
    started_at. A forgotten hub's next `up` takes the first free port and
    says so. Only a legacy hub's name becomes reusable.
    Live hubs are never forgotten; stop them first.

    Operator-only: refuses to run with a joined agent's environment variables
    set (#1034), before reading or writing the registry.
    """

    _refuse_operator_only_in_agent_context("forget")
    if forget_all and selectors:
        raise ValueError("give either hub names or --all, not both")
    if not forget_all and not selectors:
        checkout, _ = resolve_checkout(Path.cwd())
        hub = local_hub(checkout)
        if hub is None:
            raise DiscoveryError(f"no hub is recorded for checkout {checkout}")
        selectors = [hub.hub_id]
    entries = {str(item.get("hub_id")): item for item in hub_entries()}
    targets: list[dict[str, Any]] = []
    if forget_all:
        targets = [item for item in entries.values() if not item["live"]]
        if not targets:
            if as_json:
                print(json.dumps([]))
            else:
                print("No stopped hubs to forget.")
            return
    else:
        for selector in selectors:
            hub = select_hub(selector)
            entry = entries.get(hub.hub_id)
            if entry is None:
                raise DiscoveryError(
                    f"--hub {selector}: hub {hub.hub_id} is not registered; it is already forgotten"
                )
            if entry["live"]:
                raise RuntimeError(
                    f"hub {entry.get('name')} is live at {entry.get('url')}; "
                    "stop it with robomate down first"
                )
            targets.append(entry)
    outcomes: list[dict[str, Any]] = []
    for entry in targets:
        outcomes.append(_forget_one(entry, forget_all=forget_all, as_json=as_json))
    if as_json:
        print(json.dumps(outcomes))


def _forget_one(entry: dict[str, Any], *, forget_all: bool, as_json: bool) -> dict[str, Any]:
    """Forget one registry entry under its checkout's `_hub_lock` (r1-1).

    The lock serializes against a concurrent `up` in that checkout, which
    holds the same lock from startup through shutdown: either this wins and
    the later `up` sees the forget marker, or `up` wins and this fails
    instead of deleting its fresh entry. Liveness is re-checked after the
    lock is held, so a hub that started in between is refused, not removed.
    """

    hub_id = str(entry.get("hub_id"))
    name = entry.get("name") or "(unnamed)"
    if not entry.get("state_dir") and hub_checkout(entry) is None:
        raise RuntimeError(f"hub {name} names no state location; cannot forget it")
    entry_state = state_dir(entry)
    with ExitStack() as stack:
        try:
            stack.enter_context(_hub_lock(entry_state))
        except HubLockBusy as exc:
            # Lock contention (r2-1): a concurrent `up` holds the checkout
            # lock. Read fresh state to say whether that hub is live or still
            # starting. Under --all this is a skip, never an abort: the loop
            # continues and the JSON array is still printed.
            current = next(
                (item for item in hub_entries() if str(item.get("hub_id")) == hub_id), None
            )
            if current is not None and current["live"]:
                reason = (
                    f"hub {name} is live at {current.get('url')}; stop it with robomate down first"
                )
            else:
                reason = f"hub {name} is starting; wait for robomate up to finish and try again"
            if forget_all:
                if not as_json:
                    print(f"Skipping {reason}")
                return {"hub_id": hub_id, "name": name, "forgotten": False, "reason": reason}
            raise RuntimeError(reason) from exc
        fresh = {str(item.get("hub_id")): item for item in hub_entries()}
        current = fresh.get(hub_id)
        if current is None:
            if not as_json:
                print(f"Hub {name} is already forgotten.")
            return {"hub_id": hub_id, "name": name, "forgotten": False}
        if current["live"]:
            if forget_all:
                if not as_json:
                    print(f"Skipping live hub {name} at {current.get('url')}; stop it first")
                return {"hub_id": hub_id, "name": name, "forgotten": False}
            raise RuntimeError(
                f"hub {current.get('name')} is live at {current.get('url')}; "
                "stop it with robomate down first"
            )
        removed = forget_entry(hub_id)
        if removed is None:
            if not as_json:
                print(f"Hub {name} is already forgotten.")
            return {"hub_id": hub_id, "name": name, "forgotten": False}
        port = removed.get("port") or _entry_port(removed)
        state = str(removed.get("state_dir") or entry_state)
        # Release the saved port: record it as released so the next up takes
        # the first free port and says so. The last URL and port stay in
        # hub.json so `status` still reports the stopped hub; only pid and
        # started_at are cleared. Anything else — hub_id, name, checkout,
        # origin — stays, as does hub.db.
        stored = read_hub_json(entry_state)
        if stored is not None and stored.get("hub_id") == hub_id:
            stored["pid"] = None
            stored["started_at"] = None
            try:
                stored["released_port"] = int(port) if port is not None else None
            except (TypeError, ValueError):
                stored["released_port"] = None
            if stored.get("released_port") is None:
                stored.pop("released_port", None)
            write_hub_json(entry_state, stored)
        # A hub kept beside its worktrees still holds its name as the directory
        # <worktree_root>/<hub>/, which its state occupies (spec §4, operator
        # decision Q2 on #243): only a legacy hub's name is released.
        name_released = is_legacy_state_dir(Path(state))
        if not as_json:
            released = ["its name"] if name_released else []
            released += [f"port {port}"] if port else []
            print(
                f"Forgot hub {name} (hub_id {hub_id}): released "
                + (" and ".join(released) or "its registry entry")
                + f"; state kept at {state}"
                + (
                    ""
                    if name_released
                    else f"; the name stays taken by {Path(state).parent} until that state "
                    "is removed or relocated"
                )
            )
        return {
            "hub_id": hub_id,
            "name": name,
            "forgotten": True,
            "name_released": name_released,
            "port": port,
            "state_dir": state,
        }


def _age(elapsed: timedelta) -> str:
    seconds = max(0, int(elapsed.total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


STALL_NOTE = (
    "STALLED is an activity warning, not a lifecycle state: no substantive hub call, "
    "task progress or event consumption within the threshold, while the bridge may "
    "still heartbeat. A long non-hub command (tests, CI) can cause it; it does not "
    "prove a provider fault. 'lost' means the bridge heartbeat itself stopped."
)


def _seconds(value: object) -> timedelta | None:
    return timedelta(seconds=float(value)) if isinstance(value, int | float) else None


def _stall_evidence(activity: dict[str, Any]) -> str:
    """One line of evidence for a stalled agent: reasons, ages and IDs (#144)."""

    parts = []
    reasons = activity.get("reasons") or []
    silence = _seconds(activity.get("silence_s"))
    if "no_hub_call" in reasons and silence is not None:
        last = activity.get("last_call")
        parts.append(
            f"no hub call for {_age(silence)}" + (f" (last: {last})" if last else " (none seen)")
        )
    progress = _seconds(activity.get("progress_age_s"))
    if "no_task_progress" in reasons and progress is not None:
        parts.append(f"task {activity.get('task_id')} no progress for {_age(progress)}")
    if "event_backlog" in reasons:
        for event in activity.get("stale_events") or []:
            age = _seconds(event.get("age_s"))
            parts.append(
                f"event {event.get('id')} ({event.get('kind')}) queued"
                f" {_age(age) if age is not None else '?'} undelivered"
            )
    heartbeat = _seconds(activity.get("heartbeat_age_s"))
    parts.append(
        "no bridge heartbeat seen"
        if heartbeat is None
        else f"bridge heartbeat {_age(heartbeat)} ago"
    )
    threshold = _seconds(activity.get("threshold_s"))
    if threshold is not None:
        parts.append(f"threshold {_age(threshold)}")
    return "; ".join(parts)


_ORCHESTRATOR_STATE_LABELS = {
    "finished": "finished",
    "paused": "paused",
    "active": "active",
    "idle": "idle",
    "not_seen": "not seen by this hub",
}


def _orchestrator_lines(status: dict[str, Any]) -> list[str]:
    """The orchestrator's status lines: what she is doing apart from bridge liveness (#95).

    `last_seen` moves with every bridge heartbeat, so it says only that the
    bridge process is alive; a finished or idle Alice looked freshly seen.
    The activity's state and last call say what she is doing, and the bridge
    is reported beside them.
    """

    orchestrator = status["orchestrator"]
    activity = status.get("orchestrator_activity")
    if not isinstance(activity, dict) or "state" not in activity:
        # A hub older than #95. An age, not the hub's UTC timestamp, which
        # read as hours stale in other zones (#65).
        if not orchestrator:
            return ["Orchestrator: none"]
        seen = datetime.fromisoformat(orchestrator["last_seen"])
        return [
            f"Orchestrator: {orchestrator['name']}  session {orchestrator['session']}"
            f"  last seen {_age(datetime.now(UTC) - seen)} ago"
        ]
    name = (
        orchestrator["name"]
        if orchestrator
        else activity.get("last_call_actor") or activity.get("actor")
    )
    if not name:
        return ["Orchestrator: none"]
    state = activity["state"]
    hold = _seconds(activity.get("hold_age_s"))
    if state == "holding":
        label = f"waiting in {activity.get('holding')}" + (
            f" {_age(hold)}" if hold is not None else ""
        )
    else:
        label = _ORCHESTRATOR_STATE_LABELS.get(state, str(state))
    call_age = _seconds(activity.get("last_call_age_s"))
    if call_age is None:
        call = "no hub call seen"
    else:
        notes = [activity.get("last_call") or "?"]
        if activity.get("last_call_restored"):
            notes.append("before hub restart")
        call = f"last call {_age(call_age)} ago ({', '.join(notes)})"
    bridge = activity.get("bridge")
    bridge_age = _seconds(activity.get("bridge_age_s"))
    if bridge == "connected":
        context = ["bridge connected"]
    elif bridge == "disconnected":
        context = ["bridge disconnected"] + (
            [f"last heard {_age(bridge_age)} ago"] if bridge_age is not None else []
        )
    else:
        context = ["bridge not seen by this hub"]
    workflow = status.get("workflow")
    if workflow and workflow.get("status") != "active":
        context.append(f"workflow {workflow['status']}")
    open_tasks = len(status.get("tasks") or [])
    if state == "idle" and open_tasks:
        context.append(f"{open_tasks} open task{'s' if open_tasks != 1 else ''}")
    lines = [f"Orchestrator: {name}  {label}  {call}  ({', '.join(context)})"]
    session = orchestrator["session"] if orchestrator else None
    lines.append(f"  session {session or 'none seen by this hub process'}")
    return lines


def _stopped_at(value: str | None) -> str | None:
    """Normalize an operator-supplied stop time to UTC ISO 8601, or refuse it."""

    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(
            f"--stopped-at {value!r} is not an ISO 8601 time, e.g. 2026-10-08T12:00:00Z"
        ) from None
    if moment.tzinfo is None:
        raise ValueError("--stopped-at needs a timezone, e.g. 2026-10-08T12:00:00Z")
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def render_snapshot(snapshot: dict[str, Any]) -> str:
    """The before-snapshot block exactly as `resume-<agent>.prompt.md` expects it (#146)."""

    stopped = snapshot.get("stopped_at")
    workflow = snapshot.get("workflow")
    orchestrator = snapshot.get("orchestrator")
    lines = [
        "Operator before-snapshot",
        f"- Snapshot time: {snapshot['taken_at']} (when this was read, not a process stop time)",
        "- Old process stop time: "
        + (f"{stopped} (operator-supplied)" if stopped else "not supplied"),
        f"- Hub ID: {snapshot.get('hub_id') or 'unknown'}",
        "- Workflow: " + ("none" if not workflow else f"{workflow['id']} ({workflow['status']})"),
        "- Alice RPC session: "
        + (
            "none seen by this hub process"
            if not orchestrator
            else f"{orchestrator['session']} ({orchestrator['name']},"
            f" last seen {orchestrator['last_seen']})"
        ),
        f"- Open tasks: {len(snapshot['tasks'])}",
    ]
    for task in snapshot["tasks"]:
        lines.append(
            f"  - task {task['id']}: owner {task['assignee'] or '-'}, role {task['role']},"
            f" state {task['state']}"
        )
    lines.append(f"- Unacknowledged deliveries: {len(snapshot['deliveries'])}")
    for delivery in snapshot["deliveries"]:
        lines.append(
            f"  - event {delivery['event_id']} ({delivery['kind']}): delivery"
            f" {delivery['delivery_id']}, attempt {delivery['attempt']},"
            f" delivered_at {delivery['delivered_at']},"
            f" delivery_expires {delivery['delivery_expires']}"
        )
    lines.append(f"- Queued, never delivered events: {snapshot['queued_events']}")
    return "\n".join(lines)


def _snapshot(as_json: bool, stopped_at: str | None, selector: str | None) -> None:
    """Print the operator's before-snapshot from bearer-only reads (#146)."""

    stopped = _stopped_at(stopped_at)
    endpoint, _ = _connect(selector)
    snapshot = _rpc(endpoint.url, endpoint.token, "hub.snapshot") | {"stopped_at": stopped}
    if as_json:
        print(json.dumps(snapshot))
    else:
        print(render_snapshot(snapshot))


def _hub_location(
    local: LocalHub | None, checkout: Path | None, hub_id: object
) -> tuple[Path, Path] | None:
    """A hub's state directory and token file, as the resolver finds them.

    A hub selected by URL has no binding; its state is only known when this
    machine's registry or the checkout it reports holds it.
    """

    if local is not None:
        return local.state_dir, local.token_file
    for entry in recorded_entries():
        if hub_id and entry.get("hub_id") == hub_id:
            return state_dir(entry), token_file(entry)
    if checkout is not None:
        legacy = legacy_state_dir(checkout)
        if (legacy / "hub.json").is_file():
            return legacy, legacy / "token"
    return None


_STATUS_RULE_WIDTH = 70
_STATUS_NOTE_WIDTH = 160
_STATUS_FIELD_WIDTH = 11


def _status_field(label: str, text: str) -> str:
    heading = f"{label}:"
    width = max(_STATUS_FIELD_WIDTH, len(heading) + 1)
    return f"{heading:<{width}}{text}"


def _short_sha(value: object) -> str:
    return value[:7] if isinstance(value, str) and value.strip() else "-"


def _headline_age(seconds: object) -> str:
    """An age for the headline: seconds, then whole minutes, hours and days (#653)."""

    if not isinstance(seconds, int | float) or isinstance(seconds, bool):
        return "-"
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} s"
    if total < 3600:
        return f"{total // 60} m"
    if total < 86400:
        return f"{total // 3600} h"
    return f"{total // 86400} d"


def _utc_clock(value: object) -> str:
    """A hub timestamp as UTC `HH:MM:SS`, or `-` when it is absent or malformed."""

    if not isinstance(value, str):
        return "-"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return "-"
    return moment.astimezone(UTC).strftime("%H:%M:%S")


def _run_started(created: object, now: object, age: object) -> str:
    """The run's start, with its date when it did not start today, and its age."""

    if not isinstance(created, str):
        return "started -"
    try:
        moment = datetime.fromisoformat(created)
    except ValueError:
        return f"started {_printable(created)}"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    current = datetime.now(UTC)
    if isinstance(now, str):
        with suppress(ValueError):
            current = datetime.fromisoformat(now)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    stamp = moment.astimezone(UTC)
    shown = (
        stamp.strftime("%Y-%m-%d %H:%M:%S")
        if stamp.date() != current.astimezone(UTC).date()
        else stamp.strftime("%H:%M:%S")
    )
    return f"started {shown} ({_headline_age(age)} ago)"


def _pr_number(url: object) -> str:
    if not isinstance(url, str):
        return "?"
    match = re.search(r"/(?:pull|merge_requests)/(\d+)/?$", url)
    return "?" if match is None else match.group(1)


def _run_target(run: dict[str, Any]) -> str:
    """The issue the run addresses, or else its statement source and short SHA."""

    issue = run.get("issue")
    if isinstance(issue, str) and issue:
        return f"for #{_printable(issue)}"
    source = run.get("statement_source")
    sha = run.get("statement_sha256")
    short = _short_sha(sha)
    if isinstance(source, str) and source:
        return f"for statement {_printable(source)}" + ("" if short == "-" else f" @{short}")
    if short != "-":
        return f"for statement @{short}"
    return "for -"


def _wanted_check(bucket: str, ci: object) -> bool:
    if ci == "pending":
        return bucket not in ("pass", "skipping")
    if ci == "fail":
        return bucket == "fail"
    if ci == "cancelled":
        return bucket == "cancel"
    return False


def _check_names(checks: object, ci: object) -> str:
    """The pending or failed check names for a gate line, from stored checks."""

    if not isinstance(checks, list):
        return ""
    names = [
        _printable(str(check.get("name") or "-"))
        for check in checks
        if isinstance(check, dict) and _wanted_check(str(check.get("bucket") or ""), ci)
    ]
    if not names:
        return ""
    shown = ", ".join(names[:5]) + (", ..." if len(names) > 5 else "")
    return f" ({shown})"


def _gate_line(reading: object, *, live: bool = False) -> str:
    """One Gate line from a stored or live reading; `live` adds the label."""

    if not isinstance(reading, dict):
        return _status_field("Gate", "no gate reading yet")
    stamp = _utc_clock(reading.get("at"))
    head = f"live {stamp}" if live else f"{stamp} ({_headline_age(reading.get('age_s'))} ago)"
    parts = [head]
    ci = reading.get("ci")
    error = reading.get("error_code")
    if isinstance(ci, str) and ci:
        parts.append(f"CI {ci}{_check_names(reading.get('checks'), ci)}")
    elif isinstance(error, int) and not isinstance(error, bool):
        parts.append(f"error (code {error})")
    else:
        parts.append("no CI reported")
    head_matches = reading.get("head_matches")
    if isinstance(head_matches, bool):
        parts.append(f"head matches: {'yes' if head_matches else 'no'}")
    behind = reading.get("base_behind_main")
    if isinstance(behind, bool):
        parts.append(f"base behind: {'yes' if behind else 'no'}")
    mergeable = reading.get("mergeable")
    if isinstance(mergeable, str) and mergeable:
        state = reading.get("merge_state_status")
        shown = f"mergeable: {mergeable}"
        if isinstance(state, str) and state:
            shown += f" ({_printable(state)})"
        parts.append(shown)
    return _status_field("Gate", "  ".join(parts))


def _last_call_text(activity: dict[str, Any]) -> str:
    """`<kind> HH:MM:SS (age ago)`, or that no hub call was seen."""

    kind = activity.get("last_call")
    if not isinstance(kind, str) or not kind:
        return "no hub call seen"
    clock = _utc_clock(activity.get("last_call_at"))
    age = _headline_age(activity.get("last_call_age_s"))
    when = clock if age == "-" else f"{clock} ({age} ago)"
    return f"{_printable(kind)} {when}"


def _heard_from_this_hub(agent: dict[str, Any]) -> bool:
    """The hub's additive heard-from signal (#785); older hubs are unchanged."""

    heard = agent.get("heard_since_start")
    return True if heard is None else bool(heard)


_AGENT_LIFE_LABELS = {
    "alive": "alive",
    "not_heard": "not heard from since restart",
    "stalled": "STALLED",
    "lost": "lost",
    "released": "released",
}


def _agent_life_state(agent: dict[str, Any]) -> str:
    """One closed-set lifecycle state for the headline and agent lines (#785)."""

    if agent.get("status") == "released":
        return "released"
    if agent.get("stalled"):
        return "stalled"
    if not agent.get("alive", True):
        return "lost"
    if not _heard_from_this_hub(agent):
        return "not_heard"
    return "alive"


def _idle_after_s(status: dict[str, Any]) -> float:
    """The hub's idle threshold, or the shipped default for an older hub (#660)."""

    value = status.get("idle_after_s")
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return float(value)
    from agent_hub.activity import IDLE_AFTER_S

    return IDLE_AFTER_S


def _listening_state(status: dict[str, Any], agent: dict[str, Any]) -> str | None:
    """Derive one agent's operator listening state from existing status fields (#660).

    ``None`` means the hub predates the activity assessment (#144), so there
    is nothing to derive. The states keep the healthy hold, an open task, the
    terminal run, a queued run and the released/lost lifecycle separate; only
    ``not_listening`` warrants a nudge.
    """

    activity = agent.get("activity")
    if agent.get("status") == "released":
        return "released"
    if agent.get("status") == "lost" or not agent.get("alive", True):
        return "lost"
    if not isinstance(activity, dict) or "silence_s" not in activity:
        return None
    workflow = status.get("workflow")
    run_status = workflow.get("status") if isinstance(workflow, dict) else None
    # A held wait is healthy whenever the agent makes it, including before a
    # workflow exists and during standby, so it precedes run-state hints.
    if activity.get("holding"):
        return "holding"
    if run_status in ("paused", "escalated"):
        return str(run_status)
    if run_status == "queued":
        return "queued"
    if run_status in ("done", "abandoned"):
        return str(run_status)
    if agent.get("current_task"):
        return "working"
    silence = _seconds(activity.get("silence_s"))
    if silence is not None and silence.total_seconds() >= _idle_after_s(status):
        return "not_listening_no_run" if workflow is None else "not_listening"
    return "recent"


def _listening_lines(status: dict[str, Any], agent: dict[str, Any]) -> list[str]:
    """The operator's continuation hint below one agent line (#660).

    The nudge in a live session is the primary remedy; the exact-session
    resume is for a CLI that already exited. Both are prompts to the operator:
    neither grants workflow, task or role authority.
    """

    state = _listening_state(status, agent)
    activity = agent.get("activity")
    if state is None or not isinstance(activity, dict):
        return []
    name = _printable(str(agent.get("name") or "-"))
    if state == "holding":
        hold = _printable(str(activity.get("holding") or "?"))
        age = _seconds(activity.get("hold_age_s"))
        waited = f" for {_age(age)}" if age is not None and age.total_seconds() >= 1 else ""
        lines = [f"    listening: holding {hold}{waited}; no nudge needed"]
        workflow = status.get("workflow")
        if isinstance(workflow, dict) and workflow.get("status") == "done":
            lines.append(
                "      workflow done: stop this launcher, then start a fresh launcher for the "
                "next queued or new run"
            )
        return lines
    if state in ("not_listening", "not_listening_no_run"):
        last = activity.get("last_call")
        shown = (
            f"last hub call {_last_call_text(activity)}"
            if isinstance(last, str) and last
            else "no hub call seen"
        )
        if state == "not_listening":
            return [
                f"    not listening: {shown}; no task or hold",
                '      nudge its live session with "Continue."; if its CLI already exited, '
                "resume the exact conversation with agent-launcher.py resume "
                f"{name} (never --last or --continue)",
            ]
        return [
            f"    not listening: {shown}; no task, hold or workflow",
            '      nudge its live session with "Continue."; if its CLI already exited, wait for '
            f"the submission, then start a fresh launcher (agent-launcher.py start {name}): "
            "there is no workflow to resume yet",
        ]
    if state == "paused":
        return [
            "    workflow paused: no nudge; after the operator resumes the run, continue this "
            f"exact conversation with agent-launcher.py resume {name} if its launcher stopped"
        ]
    if state == "escalated":
        return [
            "    workflow escalated: no nudge; the operator's answer ends it and the live "
            "launcher keeps supervising this conversation"
        ]
    if state == "queued":
        return ["    queued: this run has not started; start fresh launchers when it is active"]
    if state == "done":
        return [
            "    workflow done: supervision is per workflow; if a launcher is still attached, "
            "stop it, then start a fresh launcher for the next queued or new run "
            "(this conversation is not reused)"
        ]
    if state == "abandoned":
        return ["    workflow abandoned: this run has ended"]
    # `working`, `recent`, `released` and `lost` already read distinctly above.
    return []


def _wait_profile_lines(profile: Any, *, indent: str = "    ") -> list[str]:
    """Explain a launched agent's negotiated hold against its harness profile (#775).

    A known mode is compared directly, so a short advertisement or hub ceiling
    is a warning. A fallback is judged only when the bridge reported the mode
    its launch used; without it the join may be a manual bridge or a rejoin that
    did not re-advertise its mode, so it gets an informational line instead of a
    warning (#852). The condition is shared with the bridge's durable join
    record.
    """

    if not isinstance(profile, dict):
        return []
    from agent_hub_common.waits import assess_wait_profile

    assessment = assess_wait_profile(profile)
    shortfall = assessment.shortfall
    if shortfall is None:
        if assessment.unjudged_fallback_s is None:
            return []
        return [
            f"{indent}wait profile: launch mode unknown,"
            f" {assessment.unjudged_fallback_s:g} s hold (fallback)"
        ]
    kind = "interactive" if shortfall.intended_mode == "interactive" else "headless"
    cause = " (fallback)" if shortfall.fallback else ""
    return [
        f"{indent}WARNING: {kind} {_printable(shortfall.harness)} launch negotiated a"
        f" {shortfall.hold_s:g} s hold{cause}, below the"
        f" {_printable(shortfall.intended_mode)} profile's"
        f" {shortfall.profile_s:g} s; check HUB_MCP_TIMEOUT_S, the client timeout and"
        f" HUB_MAX_WAIT_S, then run robomate install {_printable(shortfall.harness)}"
    ]


def _orchestrator_nudge_lines(status: dict[str, Any]) -> list[str]:
    """Alice's continuation hint, kept apart from her bridge liveness (#660)."""

    activity = status.get("orchestrator_activity")
    workflow = status.get("workflow")
    if not isinstance(activity, dict) or not isinstance(workflow, dict):
        return []
    orchestrator = status.get("orchestrator") or {}
    name = (
        (orchestrator.get("name") if isinstance(orchestrator, dict) else None)
        or activity.get("last_call_actor")
        or activity.get("actor")
    )
    if not isinstance(name, str) or not name:
        return []
    printable = _printable(name)
    if activity.get("state") == "finished":
        if workflow.get("status") == "abandoned":
            return ["  workflow abandoned: see robomate report for the ended run"]
        return [
            "  workflow done: supervision is per workflow; if a launcher is still attached, "
            "stop it, then start a fresh launcher for the next queued or new run"
        ]
    if (
        activity.get("state") == "idle"
        and activity.get("bridge") == "connected"
        and workflow.get("status") == "active"
        and not status.get("tasks")
    ):
        return [
            f'  not listening: nudge {printable}\'s live session with "Continue."; if its CLI '
            "already exited, resume the exact conversation with agent-launcher.py resume "
            f"{printable}"
        ]
    return []


def _activity_lines(status: dict[str, Any]) -> list[str]:
    """One headline line per agent, orchestrator included (#653).

    Only closed-set call kinds and validated IDs appear; no payload text.
    """

    rows: list[tuple[str, dict[str, Any], str]] = []
    orchestrator = status.get("orchestrator") or {}
    alice = status.get("orchestrator_activity")
    alice_name: str | None = None
    # A not_seen state is shown only when something proves Alice exists: her
    # joined row, the dispatcher's session, or her restored last call.
    alice_known = bool(
        orchestrator
        or (isinstance(alice, dict) and (alice.get("last_call_actor") or alice.get("actor")))
        or any(
            isinstance(agent, dict) and agent.get("standing_role") == "orchestrator"
            for agent in status.get("agents") or []
        )
    )
    if (
        isinstance(alice, dict)
        and alice.get("state") is not None
        and (alice.get("state") != "not_seen" or alice_known)
    ):
        name = (
            orchestrator.get("name")
            or alice.get("last_call_actor")
            or alice.get("actor")
            or "alice"
        )
        alice_name = str(name)
        holding = alice.get("holding")
        if holding:
            extra = f"holding {_printable(str(holding))}"
        elif alice.get("state") != "finished" and alice.get("bridge") in (
            "not_seen",
            "disconnected",
        ):
            # #785: her row stays idle, but a silent bridge is not plainly
            # alive. A finished run keeps its end state, like released workers.
            extra = "not heard from since restart"
        else:
            extra = "-"
        rows.append((alice_name, alice, extra))
    for agent in status.get("agents") or []:
        if not isinstance(agent, dict):
            continue
        if (
            alice_name is not None
            and agent.get("standing_role") == "orchestrator"
            and str(agent.get("name") or "-") == alice_name
        ):
            # Her join also wrote an agent row; the line above already keeps
            # the orchestrator_activity detail, so she is not listed twice (#786).
            continue
        activity = agent.get("activity")
        if not isinstance(activity, dict):
            activity = {}
        holding = activity.get("holding")
        task = agent.get("current_task")
        if holding:
            extra = f"holding {_printable(str(holding))}"
        elif task:
            extra = f"task {_short_sha(str(task))}"
        elif agent.get("status") == "released":
            extra = "released"
        elif agent.get("status") is not None and not agent.get("alive", True):
            extra = "lost"
        elif not _heard_from_this_hub(agent):
            extra = "not heard from since restart"
        else:
            extra = "-"
        rows.append((str(agent.get("name") or "-"), activity, extra))
    return [
        f"  {_printable(name):<8} {_last_call_text(activity):<30} {extra}".rstrip()
        for name, activity, extra in rows
    ]


def _live_gate(status: dict[str, Any], pr_url: str, expected_head: str) -> Any:
    """One read-only forge query for the run's PR; imported here like #378."""

    from agent_hub.gitlab_gate import GitLabGate, GitLabProject
    from agent_hub.merge_gate import GitHubGate, GitHubProject

    origin = str(status.get("origin") or "")
    if status.get("forge") == "gitlab":
        gate: Any = GitLabGate(project=GitLabProject.from_origin(origin), poll_timeout_s=0)
    else:
        gate = GitHubGate(project=GitHubProject.from_origin(origin), poll_timeout_s=0)
    return gate.check(pr_url, expected_head)


def _live_branch_prs(status: dict[str, Any], branch: str) -> list[tuple[str, str]]:
    """Open PRs/MRs whose head is the run's branch, in this hub's own repository.

    Read-only, and never written back: the run's PR binding still comes only
    from a submitted result (#671). Raises when the forge cannot be read, so
    `--live` can label it and fall back to the stored reading.
    """

    import anyio

    origin = str(status.get("origin") or "")
    if status.get("forge") == "gitlab":
        from agent_hub.gitlab_gate import GitLabProject

        gitlab_project = GitLabProject.from_origin(origin)
        return anyio.run(_gitlab_prs_by_branch, gitlab_project, branch)
    from agent_hub.merge_gate import GitHubProject

    github_project = GitHubProject.from_origin(origin)
    return anyio.run(_github_prs_by_branch, github_project, branch)


async def _github_prs_by_branch(project: GitHubProject, branch: str) -> list[tuple[str, str]]:
    """One `gh pr list` restricted to this project and head branch (#671)."""

    from agent_hub.merge_gate import MergeGateError, run_gh

    args = [
        "pr",
        "list",
        "--repo",
        f"{project.host}/{project.owner}/{project.repo}",
        "--head",
        branch,
        "--state",
        "open",
        "--json",
        "url,headRefOid",
        # Two is enough to tell "exactly one" from "several".
        "--limit",
        "2",
    ]
    result = await run_gh(args)
    if result.returncode != 0:
        detail = result.stderr.strip()[:500] or f"exit {result.returncode}"
        raise MergeGateError(f"gh pr list failed: {detail}")
    try:
        data: Any = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise MergeGateError("gh pr list printed invalid JSON") from exc
    if not isinstance(data, list):
        raise MergeGateError("gh pr list did not print a JSON array")
    matches: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            raise MergeGateError("gh pr list printed a pull request that is not an object")
        url = item.get("url")
        head = item.get("headRefOid")
        if not isinstance(url, str) or not isinstance(head, str):
            raise MergeGateError("gh pr list printed a pull request without a URL and head")
        if not SHA_HEX_40_RE.fullmatch(head):
            raise MergeGateError("gh pr list printed a head that is not a commit SHA")
        # Only this project's own PRs reach the caller, whatever gh printed.
        matches.append((project.parse_pr_url(url).url, head.lower()))
    return matches


async def _gitlab_prs_by_branch(project: GitLabProject, branch: str) -> list[tuple[str, str]]:
    """One `glab api` merge-request query for this project's source branch (#671)."""

    from agent_hub.gitlab_gate import GitLabGateError, run_glab

    query = f"merge_requests?state=opened&source_branch={urllib.parse.quote(branch, safe='')}"
    args = project.api(query)
    result = await run_glab(args)
    if result.returncode != 0:
        detail = result.stderr.strip()[:500] or f"exit {result.returncode}"
        raise GitLabGateError(f"glab api merge_requests failed: {detail}")
    text = result.stdout.strip()
    if not text:
        return []
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise GitLabGateError("glab api merge_requests printed invalid JSON") from exc
    if not isinstance(data, list):
        raise GitLabGateError("glab api merge_requests did not print a JSON array")
    matches: list[tuple[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            raise GitLabGateError("glab api merge_requests printed an MR that is not an object")
        url = item.get("web_url")
        head = item.get("sha")
        if not isinstance(url, str) or not isinstance(head, str):
            raise GitLabGateError("glab api merge_requests printed an MR without a URL and head")
        if not SHA_HEX_40_RE.fullmatch(head):
            raise GitLabGateError("glab api merge_requests printed a head that is not a commit SHA")
        # Only this project's own MRs reach the caller, whatever glab printed.
        matches.append((project.parse_mr_url(url).url, head.lower()))
    return matches


def _live_gate_reading(status: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Run `--live`'s read-only query without writing or failing `status` (#653, #671).

    A recorded PR is used as-is, with no branch query. Otherwise the hub-named
    run branch is looked up on the forge, and exactly one open PR in this
    repository is used, labelled as found by branch.
    """

    if "run" not in status:
        return None, "unavailable: not reported by this hub"
    run = status.get("run")
    if not isinstance(run, dict):
        return None, "unavailable: no PR yet"
    pr_url: object = run.get("pr_url")
    head: object
    found_by_branch = False
    if not isinstance(pr_url, str) or not pr_url:
        branch = run.get("branch")
        if not isinstance(branch, str) or not branch:
            return None, "unavailable: no PR yet"
        try:
            matches = _live_branch_prs(status, branch)
        except Exception as exc:  # --live never fails status; the caller falls back
            detail = _printable(str(exc))[:500] or type(exc).__name__
            return None, f"failed: {detail}"
        shown = _printable(branch)
        if not matches:
            return None, f"none found: no open PR for branch {shown}"
        if len(matches) > 1:
            return None, f"none found: {len(matches)} open PRs match branch {shown}"
        pr_url, head = matches[0]
        found_by_branch = True
    else:
        head = run.get("head_sha") or run.get("approved_sha")
    if not isinstance(pr_url, str) or not pr_url:
        return None, "unavailable: no PR yet"
    if not isinstance(head, str) or not SHA_HEX_40_RE.fullmatch(head):
        return None, "unavailable: no head recorded yet"
    try:
        import anyio

        report = anyio.run(_live_gate, status, pr_url, head)
    except Exception as exc:  # --live never fails status; the caller falls back
        detail = _printable(str(exc))[:500] or type(exc).__name__
        return None, f"failed: {detail}"
    return (
        {
            "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "age_s": 0.0,
            "ci": getattr(report.ci, "value", report.ci),
            "checks": [{"name": check.name, "bucket": check.bucket} for check in report.checks],
            "pr_state": getattr(report.pr_state, "value", report.pr_state),
            "head_matches": report.head_matches,
            "expected_head_sha": report.expected_head_sha,
            "current_head_sha": report.current_head_sha,
            "base_behind_main": report.base_behind_main,
            "mergeable": getattr(report.mergeable, "value", report.mergeable),
            "merge_state_status": report.merge_state_status,
            "error_code": None,
            # Additive for #671: where this reading's PR came from.
            "pr_url": pr_url,
            "pr_found_by_branch": found_by_branch,
        },
        None,
    )


def _headline_lines(
    status: dict[str, Any],
    *,
    activity: bool,
    live: dict[str, Any] | None = None,
    live_error: str | None = None,
) -> list[str]:
    """The operator headline block: state, questions, step, PR, gate, agents (#653)."""

    workflow = status.get("workflow") or {}
    reported_run = status.get("run")
    project_run = "run" in status
    run: dict[str, Any] | None = (
        cast(dict[str, Any], reported_run) if isinstance(reported_run, dict) else None
    )
    run_id = workflow.get("run_id") or status.get("run_id") or "-"
    title = f"RUN {_printable(str(run_id))}" if workflow else "RUN none"
    heading = f"── {title} "
    lines = [heading + "─" * max(0, _STATUS_RULE_WIDTH - len(heading))]
    run_status = workflow.get("status")
    # Legacy rows can carry unexpected text: escape every hub-supplied field.
    lines.append(
        _status_field("State", _printable(str(run_status).upper()) if run_status else "NONE")
    )
    questions = status.get("operator_questions")
    if isinstance(questions, int) and not isinstance(questions, bool):
        plural = "" if questions == 1 else "s"
        hint = "  (see robomate inbox)" if questions else ""
        lines.append(
            _status_field("Questions", f"{questions} open operator question{plural}{hint}")
        )
        for recovery in status.get("operator_question_worker_returns", []):
            notice = _worker_return_notice(recovery)
            if notice:
                lines.append(f"{' ' * _STATUS_FIELD_WIDTH}[{recovery['question_id']}] {notice}")
    else:
        # Absent from a hub older than #130, which may still be running.
        lines.append(_status_field("Questions", "not reported by this hub"))
    if not project_run:
        # An older hub that predates the #653 projection.
        lines.append(_status_field("Step", "not reported by this hub"))
        lines.append(_status_field("PR", "not reported by this hub"))
    elif run is None:
        lines.append(_status_field("Step", "none"))
        lines.append(_status_field("PR", "none yet"))
    else:
        reported_current = run.get("current_task")
        current: dict[str, Any] = (
            cast(dict[str, Any], reported_current) if isinstance(reported_current, dict) else {}
        )
        head = current.get("head_sha") or run.get("head_sha")
        approved_sha = run.get("approved_sha")
        approved = (
            isinstance(head, str)
            and isinstance(approved_sha, str)
            and head.lower() == approved_sha.lower()
        )
        verdict = f"approved: {'yes' if approved else 'no'}"
        if current:
            role = _printable(str(current.get("role") or "-").upper())
            round_no = current.get("review_round")
            kind = f"{role} r{round_no}" if isinstance(round_no, int) else role
            who = _printable(str(current.get("assignee") or "-"))
            step = f"{kind} ({who})   {verdict}"
        elif isinstance(run.get("last_task"), dict):
            last = run["last_task"]
            role = _printable(str(last.get("role") or "-").upper())
            who = _printable(str(last.get("assignee") or "-"))
            state = _printable(str(last.get("state") or "-"))
            step = f"none — last {role} ({who}) {state}   {verdict}"
        else:
            step = f"none   {verdict}"
        lines.append(_status_field("Step", step))
        pr_url = run.get("pr_url")
        branch = run.get("branch")
        target = _run_target(run)
        started = _run_started(run.get("created"), status.get("assessed_at"), run.get("age_s"))
        # --live may find the open PR by the run's branch before any result
        # binds it; it is labelled as found, never as recorded (#671).
        live_pr_url: str | None = None
        live_pr_head: object = None
        if isinstance(live, dict) and live.get("pr_found_by_branch") is True:
            reported_live_pr = live.get("pr_url")
            if isinstance(reported_live_pr, str) and reported_live_pr:
                live_pr_url = reported_live_pr
                live_pr_head = live.get("current_head_sha")
        if isinstance(pr_url, str) and pr_url:
            lines.append(
                _status_field(
                    "PR",
                    f"#{_pr_number(pr_url)} @ {_short_sha(head)}   {target}   {started}",
                )
            )
        elif live_pr_url is not None:
            lines.append(
                _status_field(
                    "PR",
                    f"#{_pr_number(live_pr_url)} @ {_short_sha(live_pr_head)}"
                    f"   found by branch   {target}   {started}",
                )
            )
        elif isinstance(branch, str) and branch:
            lines.append(
                _status_field(
                    "PR",
                    f"none recorded (branch {_printable(branch)})   {target}   {started}",
                )
            )
        else:
            lines.append(_status_field("PR", f"none yet   {target}   {started}"))
    if run is not None and "delivery_state" in run:
        delivery = _printable(str(run["delivery_state"]))
        unresolved = run.get("unresolved_findings")
        incomplete = run.get("incomplete_closeout_steps")
        steps = "not recorded" if incomplete is None else f"{incomplete} incomplete"
        lines.append(_status_field("Delivery", delivery))
        lines.append(_status_field("Findings", f"{unresolved} unresolved"))
        lines.append(_status_field("Closeout", f"steps {steps}"))
        submitted = run.get("retrospective_submitted_count")
        expected = run.get("retrospective_expected_count")
        if submitted is not None and expected is not None:
            collection = status.get("closeout")
            collection_state = collection.get("state") if isinstance(collection, dict) else None
            progress = (
                "collection not requested"
                if collection_state == "not_requested"
                else f"{submitted}/{expected} submitted"
            )
            lines.append(_status_field("Retrospectives", progress))
    if live is not None:
        lines.append(_gate_line(live, live=True))
    elif live_error is not None:
        lines.append(_status_field("Gate", f"live {live_error}"))
        lines.append(_gate_line(status.get("gate")))
    elif "gate" not in status:
        lines.append(_status_field("Gate", "not reported by this hub"))
    else:
        lines.append(_gate_line(status.get("gate")))
    agents = [agent for agent in status.get("agents") or [] if isinstance(agent, dict)]
    states = [_agent_life_state(agent) for agent in agents]
    alive = states.count("alive")
    stalled = states.count("stalled")
    released = states.count("released")
    lost = states.count("lost")
    not_heard = states.count("not_heard")
    queue = status.get("queue_length")
    if not isinstance(queue, int) or isinstance(queue, bool):
        queue = len(status.get("queue") or [])
    summary = f"{alive} alive · {stalled} stalled · {lost} lost"
    if not_heard:
        summary += f" · {not_heard} not heard from since restart"
    if released:
        summary += f" · {released} released"
    lines.append(_status_field("Agents", f"{summary}    Queue: {queue}"))
    if activity:
        lines.extend(_activity_lines(status))
    lines.append("─" * _STATUS_RULE_WIDTH)
    return lines


def _truncate_note(text: str) -> str:
    if len(text) <= _STATUS_NOTE_WIDTH:
        return text
    return text[: _STATUS_NOTE_WIDTH - 3] + "..."


def _agent_progress_lines(agent: dict[str, Any], *, notes: bool) -> list[str]:
    """The escaped latest progress note for one agent, untrusted and inert."""

    note = agent.get("latest_note")
    if not isinstance(note, str):
        return []
    from agent_hub.closeout_export import literal, single_line

    if notes:
        lines = literal(note).split("\n")
        rendered = [f"    note: {lines[0]}"]
        rendered.extend(f"          {line}" for line in lines[1:])
        return rendered
    return [f"    note: {_truncate_note(single_line(note))}"]


def _status(
    as_json: bool,
    selector: str | None,
    *,
    brief: bool = False,
    activity: bool = False,
    inbox: bool = False,
    notes: bool = False,
    live: bool = False,
) -> None:
    """Show the selected or discovered hub, retaining local metadata for stopped hubs."""

    escape_unencodable_output()

    hub = find_hub(Path.cwd(), selector=selector)
    local = hub if isinstance(hub, LocalHub) else None

    def stopped(url: str, port: object, reason: str | None = None) -> NoReturn:
        report: dict[str, Any] = {
            "running": False,
            "repo_root": str(local.checkout) if local else None,
            "url": url,
            "port": port,
        }
        if local is not None:
            report |= {
                "name": local.name,
                "checkout": str(local.checkout),
                "state_dir": str(local.state_dir),
                "token_file": str(local.token_file),
            }
        if reason is not None:
            report["reason"] = reason
        if as_json:
            print(json.dumps(report))
        else:
            who = "Hub"
            if local is not None:
                who = " ".join(filter(None, ("Hub", local.name, f"({local.checkout})")))
            print(f"{who}: {reason or 'not running'} (URL: {url}, port: {port})")
        raise SystemExit(1)

    if local is not None:
        url = local.url
        port = local.info.get("port")
        pid = int(local.info.get("pid") or 0)
        if not url:
            if (local.state_dir / "hub.json").is_file():
                # A startup that failed before serving left identity without
                # an address: report the stale partial record, not bare
                # "not running" (#301). A bound hub whose state directory
                # holds no hub.json yet is still starting: it reports bare
                # "not running" below, like `down` does.
                stopped(url, port, stale_partial_text(local))
            stopped(url, port)
        # A worker in another PID namespace cannot see the hub process. The
        # matching HTTP hub ID is the authoritative live check in that case.
        alive = process_alive(pid)
        health = check_healthz(url, HEALTHZ_LIVE_PID_TIMEOUT_S if alive else HEALTHZ_TIMEOUT_S)
        if health.hub_id != local.hub_id:
            if health.hub_id is not None:
                stopped(url, port, f"answers as hub {health.hub_id}, not {local.hub_id}")
            if alive:
                stopped(url, port, f"{health.failure}; recorded pid {pid} is visible")
            if health.timed_out:
                stopped(url, port, health.failure)
            stopped(url, port)
        endpoint = local.endpoint()
    else:
        assert isinstance(hub, HubEndpoint)
        endpoint = hub
        url = hub.url
        port = urllib.parse.urlparse(url).port
    try:
        status = _rpc(url, endpoint.token, "hub.status")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"hub at {url} rejected status (HTTP {exc.code})") from exc
    except (OSError, urllib.error.URLError):
        stopped(url, port)
    reported = status.get("checkout") or status.get("repo_root")
    location = _hub_location(local, Path(reported) if reported else None, status.get("hub_id"))
    live_reading: dict[str, Any] | None = None
    live_error: str | None = None
    if live:
        live_reading, live_error = _live_gate_reading(status)
    if as_json:
        # Operator tools find durable state through this projection (spec §4).
        report = status | {
            "state_dir": str(location[0]) if location else None,
            "token_file": str(location[1]) if location else None,
        }
        if live:
            # Additive and only on request: the stored reading stays in `gate`.
            report |= {"live_gate": live_reading, "live_gate_error": live_error}
        print(json.dumps(report))
        return
    questions = status.get("operator_questions")
    if not isinstance(questions, int) or isinstance(questions, bool):
        questions = None
    for line in _headline_lines(
        status, activity=activity, live=live_reading, live_error=live_error
    ):
        print(line)
    if inbox and questions:
        endpoint_questions = _open_questions(url, endpoint.token)
        for line in _inbox_lines(endpoint_questions):
            print(line)
    if brief:
        return
    # name, checkout and git_common_dir are absent from a hub older than #147.
    name = status.get("name") or (local.name if local else None)
    checkout = Path(status.get("checkout") or status["repo_root"])
    common = status.get("git_common_dir")
    print(f"Hub: {name or '(unnamed)'}  {status['url']}")
    print(f"Checkout: {checkout}")
    print(f"Repository: {repository_dir(Path(common)) if common else checkout}")
    print(f"State: {location[0] if location else 'unknown (hub selected by URL)'}")
    if location is not None:
        print(f"Log: {default_log_file(location[0])}")
    print(f"Origin: {status['origin']}")
    print(f"Forge: {status['forge']}  Default branch: {status['default_branch']}")
    workflow = status["workflow"]
    if workflow:
        run_id = workflow.get("run_id") or status.get("run_id") or "-"
        print(f"Workflow: {workflow['status']} — {workflow['headline'][:120]}")
        print(f"Run ID: {run_id}")
        if workflow.get("statement_sha256"):
            print(f"Statement: {workflow['statement_sha256']}")
    else:
        print("Workflow: none")
    closeout = status.get("closeout")
    if closeout:
        print(
            f"Closeout: {closeout['state']} "
            f"({closeout['submitted_count']}/{closeout['expected_count']})"
        )
        if closeout.get("deadline"):
            print(f"  Deadline: {closeout['deadline']}")
        for report in closeout["submitted"]:
            print(f"  Submitted: {report['author']} ({report['timing']})")
        for missing in closeout["missing"]:
            print(f"  Missing: {missing['author']} ({missing['reason']})")
        if "closeout_export_errors" not in status and closeout.get("export_error"):
            print(f"  Export error: {closeout['export_error']}; retry on hub restart")
    for failure in status.get("closeout_export_errors", []):
        print(
            f"Closeout export error: {failure['run_id']} {failure['error']}; retry on hub restart"
        )
    # Queued runs (M2 Step 3): the sequential queue behind the live run.
    # Step 4 shows each queued statement and its SHA-256 (mvp-spec §7.1).
    queue_length = status.get("queue_length")
    queue = status.get("queue") or []
    if queue_length is None:
        queue_length = len(queue)
    print(f"Queue length: {queue_length}")
    for entry in queue:
        print(f"  queued {entry.get('run_id', '-')}: {entry.get('statement_sha256', '-')}")
    if queue:
        print(
            "  next run: supervision is per workflow; start a fresh launcher for each agent "
            "once it is active"
        )
    # Absent from a hub older than #144, which may still be running.
    stalled = False
    from agent_hub_common.launcher_observations import (
        permission_diagnostic,
        sandbox_override_diagnostic,
    )

    sessions_dir = location[0] / "sessions" if location else None
    hub_id = status.get("hub_id", "")
    workflow_id = workflow.get("id") if workflow else None
    for line in _orchestrator_lines(status):
        print(line)
    for line in _orchestrator_nudge_lines(status):
        print(line)

    def permission_line(agent_name: str) -> None:
        diagnostic = permission_diagnostic(sessions_dir, agent_name, hub_id, workflow_id)
        if diagnostic:
            print(f"  STALLED — {diagnostic}")

    orchestrator = status.get("orchestrator")
    orch_name = (orchestrator or {}).get("name")
    if isinstance(orch_name, str) and orch_name:
        sandbox_warning = sandbox_override_diagnostic(sessions_dir, orch_name, hub_id, workflow_id)
        if sandbox_warning:
            print(f"  WARNING: {sandbox_warning}")
        for wait_line in _wait_profile_lines((orchestrator or {}).get("wait_profile"), indent="  "):
            print(wait_line)
    alice = status.get("orchestrator_activity")
    if alice and alice.get("stalled"):
        stalled = True
        print(f"  STALLED — {_stall_evidence(alice)}")
        permission_line((status.get("orchestrator") or {}).get("name", "alice"))
    print(f"Agents: {len(status['agents'])}")
    for agent in status["agents"]:
        state = _agent_life_state(agent)
        if state == "stalled":
            stalled = True
        life = _AGENT_LIFE_LABELS[state]
        print(
            f"  {agent['name']}: {agent['harness']} / {agent['model']}  {life}"
            f"  task {agent['current_task'] or '-'}"
        )
        sandbox_warning = sandbox_override_diagnostic(
            sessions_dir, agent["name"], hub_id, workflow_id
        )
        if sandbox_warning:
            print(f"    WARNING: {sandbox_warning}")
        if "last_call_at" in agent:
            # Additive for #653: an older hub omits these and keeps today's line.
            details: list[str] = []
            role = agent.get("current_task_role")
            if isinstance(role, str) and role:
                details.append(f"role {_printable(role)}")
            call_activity = agent.get("activity") or {}
            details.append(f"last call {_last_call_text(call_activity)}")
            progress_at = agent.get("last_progress_at")
            progress_age = agent.get("last_progress_age_s")
            if isinstance(progress_age, int | float) and not isinstance(progress_age, bool):
                progress = f"{_utc_clock(progress_at)} ({_headline_age(progress_age)} ago)"
            else:
                progress = "-"
            details.append(f"last progress {progress}")
            log = agent.get("session_log")
            details.append(f"log {_printable(log) if isinstance(log, str) else '-'}")
            print("    " + "  ".join(details))
        if agent.get("alive", True) and agent.get("status") != "released":
            for wait_line in _wait_profile_lines(agent.get("wait_profile")):
                print(wait_line)
        for note_line in _agent_progress_lines(agent, notes=notes):
            print(note_line)
        if agent.get("stalled"):
            print(f"    {_stall_evidence(agent['activity'])}")
            if agent["harness"] == "opencode":
                permission_line(agent["name"])
        for listening_line in _listening_lines(status, agent):
            print(listening_line)
        agent_activity = agent.get("activity") or {}
        if agent_activity.get("redelivery_count", 0) >= 2:
            print(
                f"    repeated assignment: task {agent['current_task']} "
                f"redelivered {agent_activity['redelivery_count']} times "
                f"(last {agent_activity['last_redelivery_age_s']}s ago)"
            )
    print(f"Open tasks: {len(status['tasks'])}")
    for task in status["tasks"]:
        print(
            f"  {task['id']}: {task['role']}  {task['assignee'] or '-'}  {task['state']}"
            f"  PR {task['pr_url'] or '-'}  head {task['head_sha'] or '-'}"
        )
    print(f"Pending questions: {status['pending_questions']}")
    # Absent from a hub older than #130, which may still be running.
    operator_questions = status.get("operator_questions")
    if operator_questions is not None:
        hint = "  (see robomate inbox)" if operator_questions else ""
        print(f"Operator questions: {operator_questions}{hint}")
    active_grants = status.get("active_join_grants") or []
    if active_grants:
        print(f"Active join grants: {len(active_grants)}")
        for grant in active_grants:
            extras: list[str] = []
            if grant.get("adopt_workspace"):
                extras.append("adopt-workspace")
            if grant.get("start_from"):
                extras.append(f"start-from={_printable(str(grant['start_from']))}")
            suffix = f"  [{', '.join(extras)}]" if extras else ""
            print(
                f"  {grant['id']}: {grant['agent_name']} ({grant['standing_role']})"
                f"  {grant['token_kind']}  expires {grant['expires_at']}{suffix}"
            )
    if stalled:
        print(STALL_NOTE)


def _printable(text: str) -> str:
    """Escape control characters in agent-written text before it reaches a terminal.

    Questions and options are untrusted (§5 rails); an escape sequence in one
    must not be able to rewrite what the operator sees.
    """

    return escape_terminal_controls(text)


def _open_questions(url: str, token: str) -> list[dict[str, Any]]:
    questions = _rpc(url, token, "hub.questions").get("questions")
    if not isinstance(questions, list):
        raise RuntimeError("invalid hub.questions response")
    return questions


def _worker_return_notice(question: dict[str, Any]) -> str | None:
    agent, rejoined_at = question.get("waiting_on_agent"), question.get("worker_rejoined_at")
    if isinstance(agent, str) and isinstance(rejoined_at, str):
        return f"{_printable(agent)} rejoined at {_printable(rejoined_at)}"
    return None


def _inbox_lines(questions: list[dict[str, Any]]) -> list[str]:
    """Render open questions exactly as `robomate inbox` does."""

    if not questions:
        return ["No open questions."]
    now = datetime.now(UTC)
    lines: list[str] = []
    for question in questions:
        asked = datetime.fromisoformat(question["asked"])
        lines.append(
            f"[{question['question_id']}] asked {question['asked']}"
            f" ({_age(now - asked)} ago) by {_printable(question['actor'])}"
        )
        for line in _printable(question["question"]).splitlines() or [""]:
            lines.append(f"    {line}")
        notice = _worker_return_notice(question)
        if notice:
            lines.append(f"    {notice}")
        for number, option in enumerate(question["options"] or [], start=1):
            lines.append(f"    --option {number}: {_printable(option)}")
    lines.append('Answer with: robomate answer <id> "<text>"  or  robomate answer <id> --option N')
    return lines


def _report(run_id: str | None, selector: str | None) -> None:
    """Read the selected run's Markdown through the operator-only hub route."""
    escape_unencodable_output()
    operator_token = read_token_file(operator_token_path(), "operator token")
    endpoint, _ = _connect(selector)
    result = _rpc(
        endpoint.url,
        endpoint.token,
        "hub.report",
        operator_token=operator_token,
        params={} if run_id is None else {"run_id": run_id},
    )
    markdown = result.get("markdown")
    if not isinstance(markdown, str):
        raise RuntimeError("invalid hub report response")
    print(markdown, end="")


def _abandon(reason: str | None, selector: str | None) -> None:
    """Pin the live run before calling the operator-only terminal operation."""
    if reason is not None and not reason.strip():
        raise ValueError("abandonment reason must not be empty")
    operator_token = read_token_file(operator_token_path(), "operator token")
    endpoint, _ = _connect(selector)
    workflow = _rpc(endpoint.url, endpoint.token, "hub.status").get("workflow")
    if not isinstance(workflow, dict) or workflow.get("status") not in (
        "active",
        "paused",
        "escalated",
    ):
        raise RuntimeError("there is no live run to abandon")
    params = {"run_id": workflow["run_id"]}
    if reason is not None:
        params["reason"] = reason
    result = _rpc(
        endpoint.url,
        endpoint.token,
        "hub.abandon",
        operator_token=operator_token,
        params=params,
    )
    print(f"Abandoned run {result['run_id']}.")


_TIMELINE_FOLLOW_WAIT_S = 15.0


def _log(
    *,
    run_id: str | None,
    notes: bool,
    as_json: bool,
    follow: bool,
    tail: int | None,
    limit: int | None,
    cursor: str | None,
    selector: str | None,
) -> None:
    """Read the selected hub's payload-free operator timeline (M4 Step 6b, #724)."""
    from agent_hub.timeline import format_timeline_lines, validate_tail

    if tail is not None:
        if cursor is not None:
            raise ValueError("--tail cannot be combined with --cursor")
        if limit is not None:
            raise ValueError("--tail cannot be combined with --limit")
        tail = validate_tail(tail)

    escape_unencodable_output()
    operator_token = read_token_file(operator_token_path(), "operator token")
    endpoint, _ = _connect(selector)

    def fetch(
        *,
        page_cursor: str | None = None,
        watermarks: dict[str, int] | None = None,
        page_tail: int | None = None,
        wait_s: float = 0.0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"notes": notes}
        if run_id is not None:
            params["run_id"] = run_id
        if limit is not None:
            params["limit"] = limit
        if page_cursor is not None:
            params["cursor"] = page_cursor
        if page_tail is not None:
            params["tail"] = page_tail
        if watermarks is not None:
            params["after_watermarks"] = watermarks
            if wait_s > 0:
                params["wait_s"] = wait_s
        return _rpc(
            endpoint.url,
            endpoint.token,
            "hub.timeline",
            operator_token=operator_token,
            params=params,
            timeout=_RPC_TIMEOUT_S if wait_s <= 0 else wait_s + _RPC_TIMEOUT_S,
        )

    if not follow:
        page = fetch(page_cursor=cursor, page_tail=tail)
        if as_json:
            print(json.dumps(page))
            return
        lines, _ = format_timeline_lines(page.get("items", []), scoped_to_run=run_id is not None)
        for line in lines:
            print(line)
        excluded = int(page.get("excluded_no_run", 0) or 0)
        if run_id is not None and excluded > 0:
            print(
                f"Note: {excluded} record(s) with no run excluded"
                " (some may belong to a run that was never recorded)."
            )
        if page.get("has_more") and isinstance(page.get("next_cursor"), str):
            print(f"... more records available (--cursor {page['next_cursor']})")
        return

    try:
        last_date: str | None = None
        # Rows above the starting snapshot that the catch-up pages already
        # printed. Follow returns every later row by ID, so these come back
        # once more; dropping them before formatting keeps their date lines and
        # carried date out of the output (#758).
        printed_above: set[tuple[str, int]] = set()

        page = fetch(page_cursor=cursor, page_tail=tail)
        start_watermarks = page.get("start_watermarks")
        if not isinstance(start_watermarks, dict):
            raise RuntimeError(
                "hub did not report timeline start watermarks; restart the hub from this checkout"
            )
        while True:
            items = page.get("items", [])
            for record in items:
                source = record.get("source")
                if isinstance(source, str) and int(record["row_id"]) > int(
                    start_watermarks.get(source, 0)
                ):
                    printed_above.add((source, int(record["row_id"])))
            if as_json:
                for record in items:
                    print(json.dumps(record), flush=True)
            else:
                lines, last_date = format_timeline_lines(
                    items,
                    scoped_to_run=run_id is not None,
                    previous_date=last_date,
                )
                for line in lines:
                    print(line, flush=True)
            if not page.get("has_more"):
                excluded = int(page.get("excluded_no_run", 0) or 0)
                if not as_json and run_id is not None and excluded > 0:
                    print(
                        f"Note: {excluded} record(s) with no run excluded"
                        " (some may belong to a run that was never recorded).",
                        flush=True,
                    )
                watermarks = dict(start_watermarks)
                break
            page = fetch(page_cursor=page.get("next_cursor"))

        catching_up = False
        while True:
            wait_s = 0.0 if catching_up else _TIMELINE_FOLLOW_WAIT_S
            page = fetch(watermarks=watermarks, wait_s=wait_s)
            watermarks = dict(page["watermarks"])
            items = []
            for record in page.get("items", []):
                key = (record.get("source"), int(record["row_id"]))
                if key in printed_above:
                    printed_above.discard(key)
                    continue
                items.append(record)
            if as_json:
                for record in items:
                    print(json.dumps(record), flush=True)
            else:
                lines, last_date = format_timeline_lines(
                    items,
                    scoped_to_run=run_id is not None,
                    previous_date=last_date,
                )
                for line in lines:
                    print(line, flush=True)
            catching_up = bool(page.get("has_more"))
    except KeyboardInterrupt:
        return


def _inbox(as_json: bool, selector: str | None) -> None:
    """List the questions the orchestrator is waiting on the operator to answer."""

    escape_unencodable_output()
    endpoint, _ = _connect(selector)
    questions = _open_questions(endpoint.url, endpoint.token)
    if as_json:
        print(json.dumps(questions))
        return
    for line in _inbox_lines(questions):
        print(line)


def _replace_agent(args: argparse.Namespace) -> None:
    """Commit the handoff before optionally starting a fresh launcher."""
    escape_unencodable_output()
    endpoint, hub = _connect(args.hub)
    if args.relaunch and (hub is None or not args.relaunch.is_file()):
        raise ValueError("--relaunch requires a local hub and a path to agent-launcher.py")
    params = {"agent": args.agent, "model": args.model}
    if args.harness is not None:
        params["harness"] = args.harness
    result = _rpc(
        endpoint.url,
        endpoint.token,
        "hub.replace_agent",
        operator_token=read_token_file(operator_token_path(), "operator token"),
        params=params,
    )
    profile = result["new_profile"]
    print(
        f"Reserved task {result['new_task_id']} for {args.agent} "
        f"on {_printable(profile['harness'])} / {_printable(profile['model'])}. "
        "The previous session is fenced. Stop its process before using the worktree.",
        flush=True,
    )
    if args.relaunch:
        assert hub is not None
        code = subprocess.call(
            [
                sys.executable,
                str(args.relaunch),
                "start",
                args.agent,
                "--role",
                result["standing_role"],
                "--harness",
                profile["harness"],
                "--model",
                profile["model"],
                "--hub",
                str(hub.checkout),
            ]
        )
        if code:
            raise RuntimeError(
                f"launcher exited with code {code} after replacement. Check robomate status "
                "before retrying the launcher"
            )


def _answer(question_id: int, text: str | None, option: int | None, selector: str | None) -> None:
    """Answer one open question with the operator credential (#130)."""

    if (text is None) == (option is None):
        raise ValueError("give either an answer text or --option N, exactly one")
    escape_unencodable_output()
    endpoint, _ = _connect(selector)
    operator_token = read_token_file(operator_token_path(), "operator token")
    if option is not None:
        question = next(
            (
                q
                for q in _open_questions(endpoint.url, endpoint.token)
                if q["question_id"] == question_id
            ),
            None,
        )
        if question is None:
            raise RuntimeError(f"question {question_id} is not open; see robomate inbox")
        options = question["options"] or []
        if not 1 <= option <= len(options):
            raise ValueError(
                f"question {question_id} has no option {option}"
                + (f"; choose 1 to {len(options)}" if options else "; answer with text")
            )
        text = options[option - 1]
    assert text is not None
    try:
        _rpc(
            endpoint.url,
            endpoint.token,
            "hub.answer",
            operator_token=operator_token,
            params={"question_id": question_id, "answer": text},
        )
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"hub at {endpoint.url} rejected the answer (HTTP {exc.code})") from exc
    print(f"Answered question {question_id}: {_printable(text)}")


def _parse_policy_override(spec: str) -> tuple[str, Any]:
    """Parse one `--policy k=v` override with TOML value typing (M2 Step 4).

    Values use TOML typing so `max_review_rounds=5` is int 5 and
    `allow_no_ci=true` is bool; a bare word TOML rejects (`auto`, `squash`)
    stays a string. Lists use TOML arrays (`k=["a","b"]`).
    """

    if "=" not in spec:
        raise ValueError(f"--policy must be k=v, got {spec!r}")
    key, _, raw = spec.partition("=")
    key = key.strip()
    raw = raw.strip()
    if not key or not raw:
        raise ValueError(f"--policy must be k=v with non-empty key and value, got {spec!r}")
    try:
        value: Any = tomllib.loads(f"x = {raw}")["x"]
    except tomllib.TOMLDecodeError:
        value = raw
    return key, value


def _read_submit_text(file: str | None, issue: int | None) -> tuple[str, str]:
    """Read the statement bytes verbatim, preserving CRLF and trailing newline.

    Returns (text, source) with source `file`, `issue` or `stdin`. File and
    stdin bytes must be UTF-8; `--issue` renders the standard one-issue
    statement (stored like any other). Empty statements are refused.
    """

    if file is not None and issue is not None:
        raise ValueError("--issue and a file are mutually exclusive; give one statement source")
    if issue is not None:
        if issue <= 0:
            raise ValueError("--issue must be a positive issue number")
        # Rendered after connecting (needs forge); placeholder replaced by caller.
        return "", "issue"
    if file is None or file == "-":
        try:
            data = sys.stdin.buffer.read()
        except OSError as exc:
            raise ValueError(f"cannot read statement from stdin: {exc}") from exc
        source = "stdin"
    else:
        path = Path(file)
        try:
            data = path.read_bytes()
        except FileNotFoundError as exc:
            raise ValueError(f"statement file {file} does not exist") from exc
        except OSError as exc:
            raise ValueError(f"statement file {file} is not readable: {exc}") from exc
        source = "file"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"statement must be a readable UTF-8 text file: {exc}") from exc
    if not text.strip():
        raise ValueError("statement must not be empty; write the statement of work first")
    return text, source


def _render_issue_statement(issue: int, origin: str, forge: str) -> str:
    """The standard one-issue statement, stored like any other (M2 Step 4)."""

    slug: str | None = None
    if forge == "gitlab":
        try:
            from agent_hub.gitlab_gate import GitLabProject

            slug = GitLabProject.from_origin(origin).path
        except Exception:
            slug = None
    else:
        from agent_hub.forge_preflight import parse_github_slug

        slug = parse_github_slug(origin)
    target = f"{slug}#{issue}" if slug else f"#{issue}"
    change_term = "merge request" if forge == "gitlab" else "pull request"
    return (
        f"Address issue `{target}` and deliver its {change_term} according to the run policy "
        "(merge by default). Then close out."
    )


def _submit(
    file: str | None, issue: int | None, policy: list[str] | None, selector: str | None
) -> None:
    """Submit a statement of work through operator-only `hub.submit` (M2 Step 4, #241)."""

    if file is not None and issue is not None:
        raise ValueError("--issue and a file are mutually exclusive; give one statement source")
    escape_unencodable_output()
    overrides: dict[str, Any] = {}
    for spec in policy or []:
        key, value = _parse_policy_override(spec)
        # Last wins for repeated keys; dotted keys nest in the hub.
        overrides[key] = value
    endpoint, _ = _connect(selector)
    operator_token = read_token_file(operator_token_path(), "operator token")
    # For `--issue`, the statement needs the hub's forge/origin for the slug
    # and change term; read them from `hub.status` before rendering.
    if issue is not None and file is None:
        try:
            status = _rpc(endpoint.url, endpoint.token, "hub.status")
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"hub at {endpoint.url} rejected status (HTTP {exc.code})") from exc
        origin = str(status.get("origin") or "")
        forge = str(status.get("forge") or "github")
        text = _render_issue_statement(issue, origin, forge)
        source = "issue"
    else:
        text, source = _read_submit_text(file, None)
    data = text.encode("utf-8")
    if len(data) > MAX_STATEMENT_BYTES:
        raise ValueError(
            f"statement is {len(data)} bytes; maximum is {MAX_STATEMENT_BYTES} bytes "
            "so it fits in one 16 KiB message part with its envelope. Shorten the "
            "statement, or put the detail in an issue and submit that instead."
        )
    try:
        result = _rpc(
            endpoint.url,
            endpoint.token,
            "hub.submit",
            operator_token=operator_token,
            params={"statement": text, "policy": overrides or {}, "source": source},
            timeout=_SUBMIT_RPC_TIMEOUT_S,
        )
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"hub at {endpoint.url} rejected submit (HTTP {exc.code})") from exc
    sha = result.get("statement_sha256") or hashlib.sha256(data).hexdigest()
    print(
        f"Submitted {source} statement {sha} as {result.get('status', 'queued')}"
        f" run {result.get('run_id', '-')}"
    )


def _cost(as_json: bool, run_id: str | None, selector: str | None) -> None:
    endpoint, _ = _connect(selector)
    params: dict[str, Any] = {}
    if run_id:
        params["run_id"] = run_id
    summary = _rpc(endpoint.url, endpoint.token, "hub.token_summary", params=params)
    if as_json:
        print(json.dumps(summary, indent=2))
        return

    totals = summary.get("totals") or {}
    credits_val = totals.get("total_credits", 0.0)
    in_tok = totals.get("total_input_tokens", 0)
    out_tok = totals.get("total_output_tokens", 0)
    cache_read = totals.get("total_cache_read_tokens", 0)
    cache_write = totals.get("total_cache_write_tokens", 0)

    print("── CREDIT ALLOCATION & TOKEN BURN ──────────────────────────────────")
    print(f"Run ID:            {run_id or 'latest'}")
    print(f"Total Credits:     {credits_val:.4f}")
    print(f"Input Tokens:      {in_tok:,}")
    print(f"Output Tokens:     {out_tok:,}")
    print(f"Cache Read Tokens: {cache_read:,} (Prompt caching active: ~90% savings)")
    print(f"Cache Write Tokens:{cache_write:,}")
    print()
    by_actor = summary.get("by_actor") or {}
    if by_actor:
        print("BY ACTOR:")
        for actor, data in by_actor.items():
            c = data.get("credits", 0.0)
            in_t = data.get("input_tokens", 0)
            out_t = data.get("output_tokens", 0)
            cr = data.get("cache_read_tokens", 0)
            print(f"  {actor:12s} {c:8.4f} credits ({in_t:,} in, {out_t:,} out, {cr:,} cached)")

    by_model = summary.get("by_model") or {}
    if by_model:
        print("\nBY MODEL:")
        for model_name, data in by_model.items():
            c = data.get("credits", 0.0)
            in_t = data.get("input_tokens", 0)
            out_t = data.get("output_tokens", 0)
            cr = data.get("cache_read_tokens", 0)
            summary_str = f"({in_t:,} in, {out_t:,} out, {cr:,} cached)"
            print(f"  {model_name:24s} {c:8.4f} credits {summary_str}")

    anomalies = summary.get("anomalies") or []
    if anomalies or summary.get("loop_detected"):
        print("\nANOMALIES & RUNAWAY WATCHDOG:")
        for anom in anomalies:
            atype = anom.get("anomaly_type", "warning").upper()
            act = anom.get("actor", "agent")
            msg = anom.get("message", "")
            print(f"  ! [{atype}] ({act}): {msg}")
    print("────────────────────────────────────────────────────────────────────")


def _token_switch(target_pool: str | None, as_json: bool) -> None:
    from agent_hub_common.cost_accounting import TokenPoolManager

    manager = TokenPoolManager()
    if target_pool:
        prev, new_pool = manager.switch_pool(target_pool)
        if as_json:
            print(json.dumps({"previous_pool": prev, "active_pool": new_pool}))
        else:
            print(f"Switched token pool: {prev} -> {new_pool}")
    else:
        active = manager.get_active_pool()
        if as_json:
            print(json.dumps({"active_pool": active}))
        else:
            print(f"Current active token pool: {active}")


def _model_advisory(role: str, model: str | None, task_size: str, as_json: bool) -> None:
    from agent_hub_common.cost_accounting import evaluate_model_fit

    result = evaluate_model_fit(role=role, model_name=model, task_size=task_size)
    if as_json:
        print(json.dumps(result, indent=2))
        return

    print("== MODEL ROLE & EFFICIENCY ADVISORY ================================")
    print(f"Role:              {result['role'].upper()}")
    print(f"Configured Model:  {result['model']} (tier: {result['tier']})")
    print(f"Task Complexity:   {result['task_size']}")
    print(f"Estimated Credits: ~{result['estimated_credits']:.2f}")
    if result["warning"]:
        print(f"\n[WARNING] {result['warning']}")
    print(f"\n[RECOMMENDATION] {result['recommendation']}")
    print("====================================================================")


def _leaderboard(role: str | None, as_json: bool) -> None:
    from agent_hub.analytics_export import get_model_leaderboard

    entries = get_model_leaderboard(role=role)
    if as_json:
        print(json.dumps(entries, indent=2))
        return

    print("== MODEL EFFICIENCY & QUALITY LEADERBOARD (BANG-FOR-THE-BUCK) =====")
    if not entries:
        print("No benchmark runs recorded in analytics.db yet.")
        print("Run dev/rbm-bench/run_case.py and dev/rbm-bench/score.py to benchmark models.")
        print("====================================================================")
        return

    print(
        f"{'MODEL':<26s} {'ROLE':<12s} {'QUALITY':<9s} {'CREDITS':<9s} "
        f"{'EFFICIENCY':<10s} {'RUNS':<5s}"
    )
    print("-" * 75)
    for e in entries:
        print(
            f"{e['model']:<26s} {e['role']:<12s} {e['avg_quality']:<9.3f} "
            f"{e['avg_credits']:<9.3f} {e['avg_efficiency']:<10.1f} {e['sample_count']:<5d}"
        )
    print("====================================================================")


def _export_metrics(out_file: str | None, selector: str | None) -> None:
    from agent_hub.analytics_export import export_metrics_csv, upsert_run_summary

    hub = find_hub(Path.cwd(), selector=selector)
    if isinstance(hub, LocalHub):
        db_path = hub.state_dir / "hub.db"
        status = _rpc(hub.url, hub.endpoint().token, "hub.status")
        run_id = status.get("run_id") or (status.get("workflow") or {}).get("run_id")
        if run_id and db_path.exists():
            upsert_run_summary(db_path, run_id)
    csv_text = export_metrics_csv(out_path=Path(out_file) if out_file else None)
    if not out_file:
        print(csv_text, end="")
    else:
        print(f"Exported metrics to {out_file}")


def _relocate(selector: str | None) -> None:
    """Move a stopped hub's state and token beside its agent worktrees (spec §4 Migration).

    Operator-only (spec §12): it needs the operator credential. It moves state
    and token together, rewrites the hub's bindings and registry entry, and
    leaves a pointer file where the state was. The same hub_id serves from the
    new location at the next `robomate up`.
    """

    # Deferred so the non-serving commands keep pydantic out of `import robomate.cli` (#647).
    from agent_hub_common.config_layers import load_config_layers, repository_config_path

    escape_unencodable_output()
    read_token_file(operator_token_path(), "operator token")
    hub = find_hub(Path.cwd(), selector=selector)
    if not isinstance(hub, LocalHub):
        raise DiscoveryError(
            "robomate relocate moves a hub on this machine; select it with --hub, "
            "not with ROBOMATE_HUB_URL"
        )
    # A hub from before checkout scope (#147) does not record its repository.
    common_raw = hub.info.get("git_common_dir")
    common = Path(str(common_raw)) if common_raw else resolve_checkout(hub.checkout)[1]
    root = load_config_layers(git_common_dir=common).worktree_root
    assert root is not None
    name, _, _ = relocation_targets(hub, root)
    if not hub.state_dir.is_dir():
        raise DiscoveryError(f"{hub.label()}: its state {hub.state_dir} is missing")
    pid = int(hub.info.get("pid") or 0)
    if (
        pid
        and process_alive(pid)
        and check_healthz(hub.url, HEALTHZ_LIVE_PID_TIMEOUT_S).hub_id == hub.hub_id
    ):
        raise RuntimeError(
            f"{hub.label()} is running at {hub.url}; stop it with robomate down first"
        )
    operator = operator_token_path().resolve()
    if operator.is_relative_to((root / name).resolve()):
        raise RuntimeError(
            f"the operator token file must not be inside the hub's namespace ({root / name})"
        )
    try:
        with _hub_lock(hub.state_dir):
            result = relocate_hub(hub, common, root, repository_config_path(common))
    except HubLockBusy:
        raise RuntimeError(
            f"{hub.label()} is running or starting; stop it with robomate down first"
        ) from None
    # The lock was open while the state moved, so it is removed once released.
    (result.old_state_dir / "up.lock").unlink(missing_ok=True)
    print(f"Relocated hub {result.name} (hub_id {result.hub_id})")
    print(f"State: {result.state_dir}")
    print(f"Token: {result.token_file}")
    print(f"Bindings rewritten: {len(result.bindings)}")
    print(f"Start it with robomate up in {hub.checkout}.")


def _clean(selector: str | None, *, safe: bool = False) -> None:
    """Operator-only cleanup; serialize with startup and require a stopped hub."""

    from agent_hub_common.doctor_cleanup import sweep_pending

    from robomate.clean import clean_temp_areas, clean_worktrees, cleanup_target

    escape_unencodable_output()
    read_token_file(operator_token_path(), "operator token")
    repo, hub = cleanup_target(Path.cwd(), selector)
    if any(
        entry.get("hub_id") == hub.hub_id and process_alive(int(entry.get("pid") or 0))
        for entry in recorded_entries()
    ):
        raise RuntimeError(f"{hub.label()} has a live recorded process; stop it before cleanup")
    with ExitStack() as stack:
        if hub.state_dir.is_dir():
            try:
                stack.enter_context(_hub_lock(hub.state_dir))
            except HubLockBusy:
                raise RuntimeError(
                    f"{hub.label()} is running or starting; stop it with robomate down first"
                ) from None
        # Temp areas hold no unmerged work, so both modes remove them before
        # worktree cleanup, which --safe may refuse. Temp cleanup refuses any
        # registered worktree so those guards stay in charge.
        sweep_pending()
        clean_temp_areas(repo, hub)
        clean_worktrees(repo, hub, safe=safe)
    print(f"Cleaned {hub.label()}; hub state and runs were kept.")


def _concrete_flag(value: str, flag: str) -> str:
    if not value.strip() or re.search(r"[$<>{}]|%[^%]+%", value):
        raise ValueError(
            f"{flag} requires a concrete value; expand variables and replace placeholders"
        )
    return value.strip()


def _remote_workspace(agent: str, destination: str, hub_url: str, token_path: str) -> None:
    """Probe the remote hub before creating any directories or cloning its origin."""

    validate_agent_name(agent)
    destination = _concrete_flag(destination, "--clone")
    url = _concrete_flag(hub_url, "--hub-url").rstrip("/")
    token_path = _concrete_flag(token_path, "--token-file")
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "--hub-url must be an http(s) hub URL without credentials, query or fragment"
        )
    path = Path(destination)
    if not path.is_absolute() or path != path.resolve():
        raise ValueError("--clone must be an absolute canonical path")
    token = read_token_file(Path(token_path).expanduser(), "--token-file")

    def probe(route: str, *, authenticated: bool = False) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"} if authenticated else {}
        request = urllib.request.Request(url + route, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=HEALTHZ_TIMEOUT_S) as response:
                value = json.load(response)
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"--hub-url probe {route} failed; no clone was written") from exc
        if not isinstance(value, dict):
            raise RuntimeError(f"--hub-url probe {route} did not return an object")
        return value

    if probe("/healthz").get("status") != "ok":
        raise RuntimeError("--hub-url /healthz did not report status ok")
    if probe("/.well-known/agent-card.json").get("url") != url + "/a2a":
        raise RuntimeError("--hub-url agent card URL must match " + url + "/a2a")
    origin = probe("/whoami", authenticated=True).get("origin")
    if not isinstance(origin, str) or not origin.strip():
        raise RuntimeError("--hub-url hub has no origin to clone")
    print(create_clone(path, origin, agent))


def _sorted_live_hubs() -> list[dict[str, Any]]:
    """Return live hubs in a stable order for numbered `-n` selection (#809)."""

    return sorted(
        live_entries(),
        key=lambda entry: (str(entry.get("name") or "").lower(), str(entry.get("hub_id") or "")),
    )


def _format_numbered_live_hubs(entries: list[dict[str, Any]]) -> str:
    """Format one live hub per line for terminal selection with `robomate grant -n N`."""

    lines = [f"There are currently {len(entries)} live hubs:"]
    for idx, entry in enumerate(entries, start=1):
        label = entry.get("name") or entry.get("hub_id") or "(unnamed)"
        lines.append(f"  {idx}. {label}")
    lines.append("Use 'robomate ls' for more details.")
    lines.append("Select one with: robomate grant -n <number> (or --hub <name|hub_id|checkout>)")
    return "\n".join(lines)


def _select_grant_hub(
    selector: str | None, hub_number: int | None
) -> tuple[HubEndpoint, LocalHub | None]:
    """Resolve the target hub for `robomate grant` (#809).

    With an explicit `--hub`, `-n`, env pin, or bound checkout, selects that
    hub. From an unbound directory, automatically selects the sole live hub,
    or lists multiple live hubs one per line for numeric `-n` selection.
    """

    if selector is not None and hub_number is not None:
        raise ValueError("give either --hub or -n, not both")
    if hub_number is not None:
        entries = _sorted_live_hubs()
        if not entries:
            raise DiscoveryError("No live hubs found. Start one with robomate up.")
        if hub_number < 1 or hub_number > len(entries):
            raise DiscoveryError(
                f"-n {hub_number} is out of range (1..{len(entries)}).\n"
                + _format_numbered_live_hubs(entries)
            )
        chosen = entry_hub(entries[hub_number - 1])
        verify_local_hub(chosen)
        return chosen.endpoint(), chosen

    env_pinned = bool(
        (os.environ.get("ROBOMATE_HUB_URL") or "").strip()
        or (os.environ.get(HUB_ID_ENV) or "").strip()
    )
    if selector is not None or env_pinned:
        return _connect(selector)

    with suppress(DiscoveryError):
        checkout, _ = resolve_checkout(Path.cwd())
        bound = local_hub(checkout)
        if bound is not None:
            verify_local_hub(bound)
            return bound.endpoint(), bound

    entries = _sorted_live_hubs()
    if not entries:
        raise DiscoveryError("No live hubs found. Start one with robomate up.")
    if len(entries) == 1:
        chosen = entry_hub(entries[0])
        verify_local_hub(chosen)
        return chosen.endpoint(), chosen
    print(_format_numbered_live_hubs(entries), file=sys.stderr)
    raise SystemExit(1)


def _grant(args: argparse.Namespace) -> None:
    """Mint, list, or revoke operator-issued single-use join grants (#809)."""

    escape_unencodable_output()
    if args.list and args.revoke:
        raise ValueError("give either --list or --revoke, not both")
    if args.all and not args.list:
        raise ValueError("--all goes with --list")
    if (args.list or args.revoke) and (
        args.name
        or args.role
        or args.secure
        or args.adopt_workspace
        or args.start_from
        or args.takeover
    ):
        raise ValueError("--list and --revoke cannot be combined with mint options")

    endpoint, local = _select_grant_hub(args.hub, args.hub_number)
    operator_token = read_token_file(operator_token_path(), "operator token")

    if args.list:
        result = _rpc(
            endpoint.url,
            endpoint.token,
            "hub.grant_list",
            operator_token=operator_token,
            params={"include_inactive": bool(args.all)},
        )
        grants = result.get("grants")
        if not isinstance(grants, list):
            raise RuntimeError("invalid hub.grant_list response")
        if args.json:
            print(json.dumps(grants))
            return
        if not grants:
            print("No join grants." if args.all else "No active join grants.")
            return
        for item in grants:
            extras: list[str] = []
            if item.get("adopt_workspace"):
                extras.append("adopt-workspace")
            if item.get("start_from"):
                extras.append(f"start-from={_printable(str(item['start_from']))}")
            if item.get("allow_takeover"):
                extras.append("takeover")
            suffix = f"  [{', '.join(extras)}]" if extras else ""
            print(
                f"{item['grant_id']}  {item['status']}  {item['agent_name']} "
                f"({item['standing_role']})  {item['token_kind']}  "
                f"expires {item['expires_at']}{suffix}"
            )
        return

    if args.revoke:
        result = _rpc(
            endpoint.url,
            endpoint.token,
            "hub.grant_revoke",
            operator_token=operator_token,
            params={"grant": args.revoke},
        )
        if args.json:
            print(json.dumps(result))
            return
        state = "already revoked" if result.get("already_revoked") else "Revoked"
        print(
            f"{state} join grant {result['grant_id']} "
            f"({result['agent_name']}, {result['standing_role']})"
        )
        return

    if not args.name or not args.role:
        raise ValueError(
            "minting a join grant requires --name and --role "
            "(e.g. robomate grant --name bob --role implementer)"
        )
    clean_name = validate_agent_name(args.name.strip())
    ttl_s = parse_ttl_seconds(args.ttl)
    params: dict[str, Any] = {
        "name": clean_name,
        "role": args.role,
        "secure": bool(args.secure),
        "ttl_s": ttl_s,
        "adopt_workspace": bool(args.adopt_workspace),
        "allow_takeover": bool(args.takeover),
    }
    if args.start_from is not None:
        params["start_from"] = args.start_from
    result = _rpc(
        endpoint.url,
        endpoint.token,
        "hub.grant_create",
        operator_token=operator_token,
        params=params,
    )
    if args.json:
        print(json.dumps(result))
        return
    hub_label = result.get("hub_name") or (local.name if local else None) or result.get("hub_id")
    print(f"Hub: {hub_label}")
    print(
        f"Grant: {result['grant']} "
        f"(id {result['grant_id']}, expires {result['expires_at']}, single-use)"
    )
    if result.get("adopt_workspace"):
        print("Workspace: adopt live session checkout in place")
    if result.get("start_from"):
        print(f"Start from: {result['start_from']}")
    print("Join phrase:")
    print(f"  {result['join_phrase']}")


def _workspace(agent_name: str, selector: str | None) -> None:
    """Create an agent's worktree ahead of join via operator-only `hub.workspace` (M2 Step 7b).

    Operator-only (spec §12): needs the operator credential. Prints the
    worktree path for the operator to start the harness in. A later join
    reuses the same worktree with its binding and hub lock.
    """

    escape_unencodable_output()
    clean = agent_name.strip()
    validate_agent_name(clean)
    endpoint, _ = _connect(selector)
    operator_token = read_token_file(operator_token_path(), "operator token")
    try:
        result = _rpc(
            endpoint.url,
            endpoint.token,
            "hub.workspace",
            operator_token=operator_token,
            params={"agent": clean},
        )
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"hub at {endpoint.url} rejected workspace (HTTP {exc.code})") from exc
    path = result.get("path")
    if not isinstance(path, str) or not path:
        raise RuntimeError("hub.workspace did not return a worktree path")
    print(path)


def _ls(as_json: bool) -> None:
    """List every registered hub, live or stopped, with name, checkout and repository."""

    hubs = []
    for entry in hub_entries():
        checkout = hub_checkout(entry)
        assert checkout is not None  # hub_entries prunes entries without one
        common = entry.get("git_common_dir")
        url = str(entry.get("url") or "")
        agent_count, phase = None, None
        if entry["live"]:
            try:
                token = token_file(entry).read_text(encoding="utf-8").strip()
                status = _rpc(url, token, "hub.status")
                agent_count = len(status["agents"])
                phase = status["workflow"]["status"] if status["workflow"] else "none"
            except (OSError, urllib.error.URLError, RuntimeError, KeyError):
                phase = "unknown"
        hubs.append(
            {
                "hub_id": entry.get("hub_id"),
                "name": entry.get("name"),
                "live": entry["live"],
                "checkout": str(checkout),
                "repo_root": str(checkout),
                "repository": str(repository_dir(Path(common)) if common else checkout),
                "git_common_dir": common,
                "state_dir": str(state_dir(entry)),
                "token_file": str(token_file(entry)),
                "url": url,
                "agent_count": agent_count,
                "workflow_status": phase,
            }
        )
    if as_json:
        print(json.dumps(hubs))
    else:
        for hub in hubs:
            count = hub["agent_count"] if hub["agent_count"] is not None else "-"
            print(
                f"{hub['name'] or '(unnamed)'}  {'live' if hub['live'] else 'stopped'}"
                f"  {hub['url']}  checkout {hub['checkout']}  repository {hub['repository']}"
                f"  agents {count}  workflow {hub['workflow_status'] or '-'}"
            )


async def _mcp(args: argparse.Namespace, stdout: Any) -> None:
    from worker_mcp.main import run_worker_bridge

    await run_worker_bridge(
        stdout,
        harness=args.harness,
        allow_hub_selection=args.allow_hub_selection,
    )


class _ShowVersion(argparse.Action):
    """Resolve the commit only for --version, never from the caller's checkout."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        package = Path(__file__).resolve().parent
        root = next(
            (
                parent
                for parent in package.parents
                if package == parent / "packages/cli/src/robomate"
            ),
            None,
        )
        revision = source_revision(root)
        suffix = "" if revision == UNKNOWN else f" ({revision})"
        print(f"robomate {installed_version('robomate-cli')}{suffix}")
        parser.exit()


def main() -> None:
    parser = argparse.ArgumentParser(prog="robomate")
    parser.add_argument(
        "--version", action=_ShowVersion, nargs=0, help="show version and known commit"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="run this checkout's hub in the foreground")
    up.add_argument(
        "--name",
        help="the hub's name at its first up (default: from the checkout's directory name)",
    )
    up.add_argument(
        "--forge",
        choices=("github", "gitlab"),
        help="override forge detection and record the choice in hub.json",
    )
    up.add_argument("--bind", default="127.0.0.1")
    up.add_argument("--public-url")
    up.add_argument("--port", type=int)
    up.add_argument("--no-call-accounting", action="store_true")
    up.add_argument(
        "--agents",
        metavar="A,B,C",
        help=(
            "comma-separated agent names to create worktrees for ahead of join "
            "(e.g. alice,bob,charlie); each prints its path"
        ),
    )
    down = commands.add_parser("down", help="stop this checkout's hub, or the one --hub names")
    down.add_argument(
        "--all",
        action="store_true",
        help="stop every live hub in the machine registry",
    )
    down.add_argument("--json", action="store_true", help="with --all: report as JSON")
    status = commands.add_parser("status", help="show this checkout's hub, or the one --hub names")
    status.add_argument("--json", action="store_true")
    status.add_argument(
        "--brief", action="store_true", help="print only the run headline, for watch"
    )
    status.add_argument(
        "--activity", action="store_true", help="with the headline: one line per agent"
    )
    status.add_argument(
        "--inbox", action="store_true", help="print open operator questions below the headline"
    )
    status.add_argument(
        "--notes", action="store_true", help="print each agent's latest progress note in full"
    )
    status.add_argument(
        "--live",
        action="store_true",
        help=(
            "read the merge gate from the forge once, labelled live; with no recorded PR,"
            " find one open PR by the run branch; never writes"
        ),
    )
    status.add_argument(
        "--snapshot",
        action="store_true",
        help="print the operator before-snapshot a manual resume prompt asks for",
    )
    status.add_argument(
        "--stopped-at",
        metavar="UTC_TIME",
        help="with --snapshot: when the old harness process was seen to stop",
    )
    report = commands.add_parser("report", help="print the selected hub's operator run report")
    report.add_argument(
        "run_id", nargs="?", metavar="run", help="run ID (default: current or latest terminal)"
    )
    log_cmd = commands.add_parser(
        "log",
        help="show the selected hub's payload-free operator timeline",
        description=(
            "Show the selected hub's read-only, payload-free operator timeline "
            "(interleaved runs, events, tasks, decisions, messages, gate readings, "
            "operator questions and closeout reports). Bare `robomate log` uses the "
            "same safe view as `--timeline`. By default, no untrusted prose is "
            "printed. `--tail N` prints only the last N matching records (1-500) "
            "in ascending order and, with `--follow`, continues from that "
            "snapshot. Opt-in `--notes` adds only escaped, single-line, 160-column "
            "capped task_progress notes and task titles labelled `untrusted agent "
            "text`; question/answer/decision/result/withdrawal/report prose and raw "
            "payloads stay excluded even with `--notes`."
        ),
    )
    log_cmd.add_argument(
        "--timeline",
        action="store_true",
        help="show the interleaved timeline view (default for bare `robomate log`)",
    )
    log_cmd.add_argument(
        "--follow",
        action="store_true",
        help="follow new records using per-source ID watermarks (read-only bounded hold)",
    )
    log_cmd.add_argument(
        "--json",
        action="store_true",
        help="print JSON (one object per page, or one JSON record per line with --follow)",
    )
    log_cmd.add_argument(
        "--run",
        dest="run_id",
        metavar="RUN",
        help="scope timeline to one run ID and report records with no run that are excluded",
    )
    log_cmd.add_argument(
        "--notes",
        action="store_true",
        help=(
            "opt in to show escaped, single-line, 160-col capped task_progress notes "
            "and task titles labelled `untrusted agent text` (operator reading only; "
            "never feeds summaries, reports, decisions or agent context)"
        ),
    )
    log_cmd.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="maximum records per page (1-500, default 100)",
    )
    log_cmd.add_argument(
        "--tail",
        type=int,
        default=None,
        metavar="N",
        help=(
            "print the last N matching records (1-500) in ascending order; with"
            " --follow, print them and then follow from that same snapshot"
        ),
    )
    log_cmd.add_argument(
        "--cursor",
        default=None,
        metavar="CURSOR",
        help="continue paginated history after a previous next_cursor",
    )
    inbox = commands.add_parser("inbox", help="list the questions waiting for you")
    inbox.add_argument("--json", action="store_true")
    abandon = commands.add_parser("abandon", help="end the selected hub's live run")
    abandon.add_argument("--reason", metavar="TEXT", help="record the reason in the run report")
    agent = commands.add_parser("agent", help="manage a worker seat")
    replace_agent = agent.add_subparsers(dest="operation", required=True).add_parser(
        "replace", help="fence a worker and hand its task to a new profile (operator-only)"
    )
    replace_agent.add_argument("agent")
    replace_agent.add_argument("--model", required=True)
    replace_agent.add_argument("--harness", help="default to the worker's current harness")
    replace_agent.add_argument(
        "--relaunch",
        type=Path,
        metavar="PATH",
        help="after stopping the old process, start a fresh session via this agent-launcher.py",
    )
    answer = commands.add_parser("answer", help="answer a question from robomate inbox")
    answer.add_argument("question_id", type=int, metavar="id")
    answer.add_argument("text", nargs="?", help="the answer; quote it")
    answer.add_argument("--option", type=int, metavar="N", help="answer with option N")
    submit = commands.add_parser("submit", help="submit a statement of work to this checkout's hub")
    sources = submit.add_mutually_exclusive_group()
    sources.add_argument(
        "file",
        nargs="?",
        metavar="FILE",
        help="statement file (use - for stdin); omit with --issue N",
    )
    sources.add_argument(
        "--issue", type=int, metavar="N", help="render the standard one-issue statement"
    )
    submit.add_argument(
        "--policy",
        action="append",
        default=[],
        metavar="k=v",
        help=(
            "override a policy default for this run (repeatable; TOML values,"
            " e.g. max_review_rounds=5, allow_no_ci=auto, deliver=pr)"
        ),
    )
    relocate = commands.add_parser(
        "relocate",
        help="move a stopped hub's state and token out of its checkout, beside its worktrees",
    )
    workspace = commands.add_parser(
        "workspace",
        help="create an agent workspace (local worktree or remote full clone) and print its path",
    )
    workspace.add_argument("agent", metavar="NAME", help="agent name (e.g. bob)")
    workspace.add_argument("--clone", metavar="PATH", help="create a full clone on this agent host")
    workspace.add_argument(
        "--hub-url", metavar="URL", help="remote hub public URL (requires --clone)"
    )
    workspace.add_argument("--token-file", metavar="FILE", help="remote hub bearer token file")
    grant = commands.add_parser(
        "grant",
        aliases=["join-grant"],
        help="mint, list, or revoke a single-use join grant for a live harness session",
        description=(
            "Mint, list, or revoke an operator-issued, scoped, single-use, expiring join "
            "grant so a live harness session can join a hub without restarting. With one "
            "live hub, resolves it automatically from any directory; with multiple live "
            "hubs, lists them one per line for numeric selection with -n. By default "
            "mints an easy-to-type 6-character code and join phrase; pass --secure for a "
            "longer self-locating UUID-style grant."
        ),
    )
    grant.add_argument(
        "--name", metavar="AGENT", help="agent name to scope the grant to (e.g. bob)"
    )
    grant.add_argument(
        "--role",
        choices=("implementer", "reviewer", "worker", "orchestrator"),
        help="standing role to scope the grant to",
    )
    grant.add_argument(
        "--ttl",
        default="10m",
        metavar="DURATION",
        help="grant lifetime (e.g. 5m, 10m, 300s, 1h; default: 10m)",
    )
    grant.add_argument(
        "--secure",
        action="store_true",
        help="mint a longer self-locating UUID-style grant (rbm-join:<hub_id>:<uuid>)",
    )
    grant.add_argument(
        "--adopt-workspace",
        action="store_true",
        help=(
            "authorize adopting the live session's current checkout in place "
            "instead of a new worktree"
        ),
    )
    grant.add_argument(
        "--start-from",
        metavar="REF",
        help=(
            "git branch or commit SHA for the first implementer task to branch "
            "from instead of origin/<default>"
        ),
    )
    grant.add_argument(
        "--takeover",
        action="store_true",
        help="authorize the joining session to supersede a live agent seat with the same name",
    )
    grant.add_argument(
        "-n",
        "--hub-number",
        type=int,
        metavar="N",
        help="select live hub number N from the numbered list",
    )
    grant.add_argument(
        "--list",
        action="store_true",
        help="list active join grants on the selected hub",
    )
    grant.add_argument(
        "--all",
        action="store_true",
        help="with --list: include redeemed, revoked, and expired grants",
    )
    grant.add_argument(
        "--revoke",
        metavar="GRANT",
        help="revoke an unredeemed join grant by grant ID or code",
    )
    grant.add_argument("--json", action="store_true", help="print JSON output")
    clean = commands.add_parser(
        "clean",
        help=(
            "remove a stopped hub's agent worktrees, local agent branches and recorded "
            "per-agent temp areas (operator-only)"
        ),
        description=(
            "Remove a stopped hub's agent worktrees, its local robomate/<hub>/... "
            "branches, and the per-agent temp areas its finished runs recorded. By "
            "default a worktree is removed whatever its state and a branch whatever "
            "its merge state, after printing the path or branch name and head SHA of "
            "any work no remote ref reaches; --safe refuses dirty or unpushed "
            "worktrees and keeps branches without merge proof. Recorded lane tmp "
            "directories and per-agent uv caches are removed in both modes: they hold "
            "no unmerged work. First run git fetch --all --prune successfully: cleanup "
            "uses local remote-tracking refs to check for unpushed work."
        ),
    )
    clean.add_argument(
        "--safe",
        action="store_true",
        help=(
            "keep dirty or unpushed worktrees and branches without merge proof "
            "(recorded temp areas are still removed)"
        ),
    )
    for command in (
        down,
        status,
        report,
        abandon,
        log_cmd,
        inbox,
        replace_agent,
        answer,
        submit,
        relocate,
        workspace,
        grant,
        clean,
    ):
        command.add_argument(
            "--hub",
            metavar="NAME|HUB_ID|CHECKOUT",
            help="act on this hub instead of the one this checkout owns",
        )
    listing = commands.add_parser("ls", help="list the hubs on this machine")
    listing.add_argument("--json", action="store_true")
    forget = commands.add_parser(
        "forget",
        help=(
            "forget stopped hubs: remove the registry entry and "
            "release the port; keep the stored state"
        ),
    )
    forget.add_argument(
        "hubs",
        nargs="*",
        metavar="HUB",
        help="hub name, hub_id or checkout path; without --all, defaults to this checkout's hub",
    )
    forget.add_argument(
        "--all",
        action="store_true",
        help="forget every stopped hub in the machine registry",
    )
    forget.add_argument("--json", action="store_true")
    from .mcp_discovery import HARNESSES

    install = commands.add_parser("install", help="install or audit a static robomate MCP entry")
    install.add_argument("harness", nargs="?", choices=HARNESSES)
    install.add_argument(
        "--scope", choices=("user", "project"), help="config scope (default: user)"
    )
    audit = install.add_mutually_exclusive_group()
    audit.add_argument(
        "--list", action="store_true", help="audit local configuration without writing"
    )
    audit.add_argument(
        "--check-catalog",
        action="store_true",
        help="compare bridge tools and input schemas independently of client configuration",
    )
    audit.add_argument(
        "--check-all",
        action="store_true",
        help=(
            "check every detected harness: entry, bridge, catalog, timeouts and skills. "
            "Exits 0 when all are current, 1 when one needs attention, 2 when it cannot probe"
        ),
    )
    install.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="show full audit detail under each harness",
    )
    install.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="with --check-all, print nothing when every harness is current",
    )
    install.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="HARNESS[,HARNESS...]",
        help="with --check-all, fail when a named harness is missing or not detected",
    )
    install.add_argument(
        "--with-rules", action="store_true", help="add a scoped robomate join rule"
    )
    install.add_argument(
        "--project",
        type=Path,
        metavar="CHECKOUT",
        help="assert the robomate source checkout resolved by the harness PATH",
    )
    uninstall = commands.add_parser(
        "uninstall", help="remove robomate MCP entries, skills, rules, and excludes"
    )
    uninstall.add_argument("harness", nargs="?", choices=HARNESSES)
    uninstall.add_argument(
        "--all", action="store_true", help="uninstall from all supported harnesses"
    )
    uninstall.add_argument(
        "--scope", choices=("user", "project"), default="user", help="config scope (default: user)"
    )
    uninstall.add_argument(
        "--dry-run", action="store_true", help="show what would change without writing"
    )
    certify = commands.add_parser("certify", help="measure an installed harness on an isolated hub")
    certify.add_argument("harness", choices=HARNESSES)
    certify.add_argument("--mode", help="supported execution mode; Devin desktop uses Local")
    certify.add_argument("--frontend-version", help="exact Devin Desktop version")
    certify.add_argument("--model", help="model selected for the operator-started harness")
    certify.add_argument("--provider", help="provider selected for the operator-started harness")
    certify.add_argument("--effort", default="unknown", help="selected reasoning effort")
    certify.add_argument("--grant-profile", help="identifier of the exact permission configuration")
    certify.add_argument(
        "--token-probe", choices=("guide-only", "shell-deny", "file-deny"), default="guide-only"
    )
    certify.add_argument("--gitlab-host", default="gitlab.com", help="authenticated GitLab host")
    certify.add_argument("--new-batch", action="store_true", help="start a new three-attempt batch")
    from .forge import add_subparser as add_forge_subparser

    add_forge_subparser(commands)
    mcp = commands.add_parser("mcp", help="serve an agent's MCP tools over stdio")
    mcp.add_argument("--harness")
    mcp.add_argument(
        "--allow-hub-selection",
        action="store_true",
        help=(
            "let an unbound worker bridge accept an agent's join(hub=...); scope "
            "it to a single operator launch, never the shared robomate entry or "
            "any other user-level entry: the worktree binding or "
            "ROBOMATE_HUB_URL/ROBOMATE_TOKEN_FILE pin makes it unnecessary "
            "(#526, #693)"
        ),
    )
    cost_cmd = commands.add_parser("cost", help="show corporate credit and token consumption")
    cost_cmd.add_argument("--hub", help="hub selector")
    cost_cmd.add_argument("--run-id", help="filter by run id")
    cost_cmd.add_argument("--json", action="store_true", help="print as JSON")

    export_cmd = commands.add_parser("export-metrics", help="export run comparative metrics to CSV")
    export_cmd.add_argument("--out", help="destination file path (default: stdout)")
    export_cmd.add_argument("--hub", help="hub selector")

    switch_cmd = commands.add_parser(
        "token-switch", help="view or switch active token pool (us/global)"
    )
    switch_cmd.add_argument("--pool", choices=["us", "global"], help="target token pool")
    switch_cmd.add_argument("--json", action="store_true", help="print as JSON")

    advisory_cmd = commands.add_parser(
        "model-advisory", help="evaluate model fitness and cost warnings"
    )
    advisory_cmd.add_argument(
        "--role", default="bob", choices=["alice", "bob", "charlie"], help="agent role"
    )
    advisory_cmd.add_argument("--model", help="model name or pattern")
    advisory_cmd.add_argument(
        "--task-size",
        default="medium",
        choices=["small", "medium", "large"],
        help="task complexity",
    )
    advisory_cmd.add_argument("--json", action="store_true", help="print as JSON")

    leaderboard_cmd = commands.add_parser(
        "leaderboard", help="show model efficiency and quality benchmark rankings"
    )
    leaderboard_cmd.add_argument(
        "--role",
        choices=["orchestrator", "implementer", "reviewer"],
        help="filter by role",
    )
    leaderboard_cmd.add_argument("--json", action="store_true", help="print as JSON")
    args = parser.parse_args()
    try:
        if args.command == "up":
            import asyncio

            # `up` serves the hub in-process and configures logging through the
            # shared setup once its settings are resolved (#652); stdout keeps
            # its operator lines (#377).
            asyncio.run(_up(args))
        elif args.command == "down":
            if args.all:
                if args.hub:
                    raise ValueError("give either --hub or --all, not both")
                _down_all(args.json)
            else:
                if args.json:
                    raise ValueError("--json goes with --all")
                _down(args.hub)
        elif args.command == "status":
            if args.stopped_at is not None and not args.snapshot:
                raise ValueError("--stopped-at goes with --snapshot")
            if args.snapshot:
                if args.brief or args.activity or args.inbox or args.notes or args.live:
                    raise ValueError(
                        "--brief/--activity/--inbox/--notes/--live go with a plain status"
                    )
                _snapshot(args.json, args.stopped_at, args.hub)
            else:
                _status(
                    args.json,
                    args.hub,
                    brief=args.brief,
                    activity=args.activity,
                    inbox=args.inbox,
                    notes=args.notes,
                    live=args.live,
                )
        elif args.command == "report":
            _report(args.run_id, args.hub)
        elif args.command == "abandon":
            _abandon(args.reason, args.hub)
        elif args.command == "log":
            _log(
                run_id=args.run_id,
                notes=args.notes,
                as_json=args.json,
                follow=args.follow,
                tail=args.tail,
                limit=args.limit,
                cursor=args.cursor,
                selector=args.hub,
            )
        elif args.command == "inbox":
            _inbox(args.json, args.hub)
        elif args.command == "agent":
            _replace_agent(args)
        elif args.command == "answer":
            _answer(args.question_id, args.text, args.option, args.hub)
        elif args.command == "submit":
            _submit(args.file, args.issue, args.policy, args.hub)
        elif args.command == "relocate":
            _relocate(args.hub)
        elif args.command == "workspace":
            if args.clone is not None:
                if args.hub or args.hub_url is None or args.token_file is None:
                    raise ValueError("--clone requires --hub-url and --token-file, without --hub")
                _remote_workspace(args.agent, args.clone, args.hub_url, args.token_file)
            else:
                if args.hub_url is not None or args.token_file is not None:
                    raise ValueError("--hub-url and --token-file require --clone")
                _workspace(args.agent, args.hub)
        elif args.command in ("grant", "join-grant"):
            _grant(args)
        elif args.command == "clean":
            _clean(args.hub, safe=args.safe)
        elif args.command == "ls":
            _ls(args.json)
        elif args.command == "forget":
            _forget(args.hubs, args.all, args.json)
        elif args.command == "install":
            escape_unencodable_output()
            from .install import run_install
            from .mcp_probe import ProbeError

            if not (args.list or args.check_catalog or args.check_all) and args.harness is None:
                install.error("choose a harness or pass --list, --check-all or --check-catalog")
            if (args.list or args.check_catalog or args.check_all) and (
                args.scope or args.with_rules
            ):
                install.error("audit options cannot be combined with --scope or --with-rules")
            if args.check_all and args.harness is not None:
                install.error("--check-all checks every harness; omit the harness argument")
            if (args.quiet or args.require) and not args.check_all:
                install.error("--quiet and --require go with --check-all")
            required = tuple(
                name
                for item in args.require or ()
                for name in (part.strip() for part in item.split(","))
                if name
            )
            unknown = sorted(set(required) - set(HARNESSES))
            if unknown:
                install.error(f"unknown harness in --require: {', '.join(unknown)}")
            try:
                exit_code = run_install(
                    args.harness,
                    scope=args.scope or "user",
                    list_only=args.list,
                    with_rules=args.with_rules,
                    asserted=args.project,
                    catalog_only=args.check_catalog,
                    check_all=args.check_all,
                    verbose=args.verbose,
                    quiet=args.quiet,
                    required=required,
                )
            except ProbeError as exc:
                print(f"robomate: {exc}", file=sys.stderr)
                raise SystemExit(2) from exc
            if exit_code:
                raise SystemExit(exit_code)
        elif args.command == "uninstall":
            escape_unencodable_output()
            from .uninstall import run_uninstall

            if args.all and args.harness is not None:
                uninstall.error("give either a harness or --all, not both")
            if not args.all and args.harness is None:
                uninstall.error("choose a harness or pass --all")
            exit_code = run_uninstall(
                args.harness,
                all_harnesses=args.all,
                scope=args.scope,
                dry_run=args.dry_run,
            )
            if exit_code:
                raise SystemExit(exit_code)
        elif args.command == "certify":
            escape_unencodable_output()
            from .certify import run

            exit_code = run(args)
            if exit_code:
                raise SystemExit(exit_code)
        elif args.command == "cost":
            _cost(args.json, args.run_id, args.hub)
        elif args.command == "export-metrics":
            _export_metrics(args.out, args.hub)
        elif args.command == "token-switch":
            _token_switch(args.pool, args.json)
        elif args.command == "model-advisory":
            _model_advisory(args.role, args.model, args.task_size, args.json)
        elif args.command == "leaderboard":
            _leaderboard(args.role, args.json)
        elif args.command == "forge":
            escape_unencodable_output()
            from .forge import run as run_forge

            exit_code = run_forge(args)
            if exit_code:
                raise SystemExit(exit_code)
        else:
            import anyio

            logging.basicConfig(level=logging.INFO, stream=sys.stderr)
            with reserve_stdout() as protocol_stdout:
                anyio.run(_mcp, args, protocol_stdout)
    except (DiscoveryError, RuntimeError, ValueError, OSError) as exc:
        print(f"robomate: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
