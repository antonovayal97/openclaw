"""Per-user OpenClaw agent provisioning.

OpenClaw isolates user data at the agent level: each agent has its own
workspace, state directory (``agentDir``) and session store. ClawSaaS
therefore provisions one agent per user (``u<uuid>``) and routes that user's
requests to it via ``model: "openclaw/<agentId>"``.

The provisioner edits ``openclaw.json`` (the Gateway hot-reloads ``agents``
live) under an exclusive file lock and writes atomically. If the config is
not accessible (for example the state dir is not mounted into the backend
container or its UID does not match the container user), it returns ``None``
and the caller fails closed instead of using the shared default agent.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.config import Settings
from app.models.user import User

logger = logging.getLogger(__name__)

try:  # OpenClaw config is JSON5; use json5 when it is installed.
    import json5 as _json5
except ImportError:  # pragma: no cover - optional dependency
    _json5 = None


def _loads(text: str):
    if _json5 is not None:
        return _json5.loads(text)
    return json.loads(text)


def _dumps(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


class AgentProvisioner:
    """Creates and removes the per-user OpenClaw agent configuration."""

    # Workspace seed files shipped by ClawSaaS (install.sh copies them into the
    # default workspace). Per-user agents get their own empty workspace, so the
    # same seed must be copied there or the agent never sees the delivery and
    # data-safety contract.
    SEED_FILES = ("AGENTS.md",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @staticmethod
    def agent_id(user: User) -> str:
        """Stable, server-derived agent id. Never uses user input."""
        return f"u{user.id.hex}"

    def workspace_dir(self, user: User) -> Path:
        """The user's private workspace directory."""
        return Path(self._settings.openclaw_workspace_dir) / "users" / str(user.id)

    def agent_dir(self, user: User) -> Path:
        """The user's private OpenClaw state directory (sessions, accounts)."""
        return (
            Path(self._settings.openclaw_state_dir)
            / "agents"
            / self.agent_id(user)
            / "agent"
        )

    def _config_path(self) -> Path:
        return Path(self._settings.openclaw_config_file)

    def _lock_path(self) -> Path:
        return Path(self._settings.openclaw_state_dir) / ".clawsaas-agents.lock"

    @staticmethod
    def _managed_sandbox() -> dict:
        """The sandbox block ClawSaaS writes when the flag is enabled."""
        return {"mode": "all", "scope": "agent", "workspaceAccess": "rw"}

    def ensure_agent(self, user: User) -> str | None:
        """Ensure the user's agent exists in openclaw.json.

        Returns the agent id, or ``None`` when per-user agents are disabled
        or the config cannot be updated. When per-user agents are enabled the
        caller fails closed on ``None`` (the default agent's workspace is
        shared). Idempotent.
        """
        if not self._settings.openclaw_per_user_agents:
            return None
        agent_id = self.agent_id(user)
        config_path = self._config_path()
        if not config_path.is_file():
            logger.warning(
                "OpenClaw config %s not found; cannot provision per-user agent "
                "for user %s",
                config_path,
                user.id,
            )
            return None
        try:
            self.workspace_dir(user).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Cannot create workspace for user %s: %s", user.id, exc)
            return None
        self._seed_workspace(user)
        try:
            with self._locked():
                config = self._read(config_path)
                agents = config.setdefault("agents", {})
                if not isinstance(agents, dict):
                    raise TypeError("agents is not an object")
                entries = agents.setdefault("entries", {})
                if not isinstance(entries, dict):
                    raise TypeError("agents.entries is not an object")

                # Adding a second agent turns the config into a multi-agent
                # roster. OpenClaw rejects the hot-reload unless
                # agents.ownership is "explicit" ("config reload skipped
                # (invalid config): agents.ownership: multi-agent rosters
                # require agents.ownership=\"explicit\" ..."), which leaves the
                # new agent unknown to the Gateway. Give ambient/system work an
                # owner too (the default agent), matching `openclaw doctor`.
                changed = False
                if agents.get("ownership") != "explicit":
                    agents["ownership"] = "explicit"
                    changed = True
                defaults = agents.setdefault("defaults", {})
                if not isinstance(defaults, dict):
                    raise TypeError("agents.defaults is not an object")
                system_agent = defaults.setdefault("systemAgent", {})
                if not isinstance(system_agent, dict):
                    raise TypeError("agents.defaults.systemAgent is not an object")
                if not system_agent.get("agentId"):
                    system_agent["agentId"] = "main"
                    changed = True
                if system_agent.get("agentId") == "main" and "main" not in entries:
                    entries["main"] = {}
                    changed = True

                desired: dict = {
                    "workspace": str(self.workspace_dir(user)),
                    "agentDir": str(self.agent_dir(user)),
                }
                managed_sandbox = self._managed_sandbox()
                if self._settings.openclaw_agent_sandbox:
                    desired["sandbox"] = managed_sandbox
                existing = entries.get(agent_id)
                if isinstance(existing, dict):
                    # Reconcile managed keys so toggling OPENCLAW_AGENT_SANDBOX
                    # applies to agents provisioned earlier. Other per-agent
                    # settings are preserved.
                    for key, value in desired.items():
                        if existing.get(key) != value:
                            existing[key] = value
                            changed = True
                    if (
                        not self._settings.openclaw_agent_sandbox
                        and existing.get("sandbox") == managed_sandbox
                    ):
                        del existing["sandbox"]
                        changed = True
                    if changed:
                        self._write(config_path, config)
                    return agent_id
                entries[agent_id] = desired
                self._write(config_path, config)
            logger.info("Provisioned OpenClaw agent %s for user %s", agent_id, user.id)
            return agent_id
        except Exception as exc:  # noqa: BLE001 - provisioning is best-effort
            logger.warning(
                "Failed to provision OpenClaw agent %s for user %s: %s",
                agent_id,
                user.id,
                exc,
            )
            return None

    def _seed_workspace(self, user: User) -> None:
        """Copy ClawSaaS seed files into the user's private workspace.

        The seed is read from the default workspace (install.sh puts
        ``AGENTS.md`` there). Existing per-user workspaces are reconciled too,
        so a repo update reaches users provisioned earlier. Best-effort: a
        missing seed is not fatal.
        """
        source_dir = Path(self._settings.openclaw_workspace_dir)
        target_dir = self.workspace_dir(user)
        for name in self.SEED_FILES:
            source = source_dir / name
            target = target_dir / name
            if not source.is_file():
                continue
            try:
                content = source.read_bytes()
                if target.is_file() and target.read_bytes() == content:
                    continue
                target.write_bytes(content)
                os.chmod(target, 0o644)
            except OSError as exc:
                logger.warning(
                    "Failed to seed %s into workspace for user %s: %s",
                    name,
                    user.id,
                    exc,
                )

    def delete_agent(self, user: User) -> bool:
        """Remove the user's agent entry and its workspace/state (GDPR)."""
        agent_id = self.agent_id(user)
        removed = False
        config_path = self._config_path()
        if config_path.is_file():
            try:
                with self._locked():
                    config = self._read(config_path)
                    agents = config.get("agents")
                    entries = agents.get("entries") if isinstance(agents, dict) else None
                    if isinstance(entries, dict) and agent_id in entries:
                        del entries[agent_id]
                        self._write(config_path, config)
                        removed = True
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Failed to remove agent %s from config: %s", agent_id, exc
                )
        for path in (
            self.workspace_dir(user),
            Path(self._settings.openclaw_state_dir) / "agents" / agent_id,
        ):
            try:
                if path.exists():
                    shutil.rmtree(path)
                    removed = True
            except OSError as exc:
                logger.warning("Failed to remove %s: %s", path, exc)
        return removed

    # ------------------------------------------------------------------
    # Config I/O
    # ------------------------------------------------------------------

    def _read(self, path: Path) -> dict:
        text = path.read_text(encoding="utf-8")
        data = _loads(text) if text.strip() else {}
        if not isinstance(data, dict):
            raise TypeError("OpenClaw config root is not an object")
        return data

    def _write(self, path: Path, data: dict) -> None:
        text = _dumps(data)
        directory = path.parent
        fd, tmp_name = tempfile.mkstemp(
            prefix=".openclaw-", suffix=".json", dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @contextmanager
    def _locked(self):
        lock_path = self._lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
