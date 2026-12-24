from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import secrets
import time
from typing import Any

from wecom_agent_bridge.config import BridgeConfig, atomic_write_json

CONFIRM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CONFIRM_CODE_LEN = 6

_SAFE_MODEL_RE = re.compile(r"^[a-zA-Z0-9 ._()/:-]{1,80}$")

WRITE_INTENT_KEYWORDS: tuple[str, ...] = (
    "write file",
    "edit file",
    "delete",
    "create file",
    "run tests",
    "commit",
    "git push",
    "deploy",
    "install",
    "refactor",
    "修改文件",
    "写入",
    "创建文件",
    "删除文件",
    "提交",
    "推送",
    "安装",
    "部署",
    "重构",
    "执行命令",
)


def detect_write_intent(text: str) -> bool:
    """Return True if text contains English or Chinese write/mutation intent keywords."""
    if not text:
        return False
    lowered = text.lower()
    return any(keyword in lowered for keyword in WRITE_INTENT_KEYWORDS)


@dataclass(slots=True)
class BackendSessionState:
    """Per-backend isolated session state for a user."""

    session_id: str = ""
    model: str = ""
    agent: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "session_id": self.session_id,
            "model": self.model,
            "agent": self.agent,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackendSessionState:
        if not isinstance(data, dict):
            return cls()
        return cls(
            session_id=str(data.get("session_id", "")),
            model=str(data.get("model", "")),
            agent=str(data.get("agent", "")),
        )


@dataclass(slots=True)
class UserSessionState:
    """Persisted bridge state for a single WeCom user."""

    active_backend: str = ""
    active_workspace: str = ""
    backends: dict[str, BackendSessionState] = field(default_factory=dict)
    pending_confirm: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_backend": self.active_backend,
            "active_workspace": self.active_workspace,
            "backends": {
                name: st.to_dict() for name, st in self.backends.items()
            },
            "pending_confirm": dict(self.pending_confirm)
            if isinstance(self.pending_confirm, dict)
            else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UserSessionState:
        if not isinstance(data, dict):
            return cls()
        raw_backends = data.get("backends", {})
        backends: dict[str, BackendSessionState] = {}
        if isinstance(raw_backends, dict):
            for name, raw_state in raw_backends.items():
                if isinstance(name, str):
                    backends[name] = BackendSessionState.from_dict(raw_state)
        raw_pending = data.get("pending_confirm")
        pending = dict(raw_pending) if isinstance(raw_pending, dict) else None
        return cls(
            active_backend=str(data.get("active_backend", "")),
            active_workspace=str(data.get("active_workspace", "")),
            backends=backends,
            pending_confirm=pending,
        )


@dataclass(slots=True)
class GateDecision:
    """Result of evaluating an inbound message through PolicyGate."""

    kind: str  # "reply" | "run_agent" | "cancel" | "ignore"
    reply_text: str = ""
    prompt: str = ""
    backend: str = ""
    mode: str = "readonly"
    model: str = ""
    agent: str = ""
    workspace_alias: str = ""
    workspace_path: str = ""
    session_id: str = ""
    write_intent_hint: bool = False
    is_bypass_busy: bool = False


class PolicyGate:
    """Authorization, slash-command routing, session persistence, and /exec -> /confirm gate."""

    def __init__(
        self,
        config: BridgeConfig,
        state_path: Path,
        model_resolver: Callable[[str, str], str | None] | None = None,
        clock: Callable[[], float] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.state_path = Path(state_path)
        self.model_resolver = model_resolver
        self._clock: Callable[[], float] = clock or time.time
        self._logger = logger or logging.getLogger(__name__)
        self._users: dict[str, UserSessionState] = {}
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            with self.state_path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:
            self._logger.warning("Failed to load state file %s: %s", self.state_path, exc)
            return
        if not isinstance(raw, dict):
            return
        raw_users = raw.get("users", {})
        if not isinstance(raw_users, dict):
            return
        for userid, raw_user in raw_users.items():
            if isinstance(userid, str):
                self._users[userid] = UserSessionState.from_dict(raw_user)

    def _save_state(self) -> None:
        payload = {
            "version": 1,
            "users": {
                userid: state.to_dict() for userid, state in self._users.items()
            },
        }
        atomic_write_json(self.state_path, payload, mode=0o600)

    def get_user_state(self, userid: str) -> UserSessionState:
        state = self._users.get(userid)
        if state is None:
            state = UserSessionState()
            self._users[userid] = state
        return state

    def set_session_id(self, userid: str, backend: str, session_id: str) -> None:
        """Persist per-(userid, backend) session_id after a turn finishes."""
        user_state = self.get_user_state(userid)
        backend_state = user_state.backends.setdefault(backend, BackendSessionState())
        backend_state.session_id = session_id
        self._save_state()

    def authorize(
        self,
        userid: str,
        chattype: str = "single",
        is_mentioned: bool = False,
    ) -> str:
        """Return 'allow', 'deny', or 'ignore' based on group policy and user allowlist."""
        if chattype == "group":
            if not self.config.allow_group_chat:
                return "ignore"
            if self.config.require_mention_in_group and not is_mentioned:
                return "ignore"

        if not userid or userid not in self.config.allowed_userids:
            return "deny"
        return "allow"

    def _resolve_active_backend(self, user_state: UserSessionState) -> str:
        allowed = self.config.effective_allowed_backends()
        if user_state.active_backend in allowed:
            return user_state.active_backend
        return self.config.default_backend

    def _resolve_active_workspace(self, user_state: UserSessionState) -> str:
        if user_state.active_workspace in self.config.workspaces:
            return user_state.active_workspace
        return self.config.default_workspace

    def _effective_model(self, backend: str, backend_state: BackendSessionState) -> str:
        if backend_state.model:
            return backend_state.model
        return self.config.get_backend_config(backend).default_model

    def _apply_scope_prompt(self, prompt: str) -> str:
        scope = self.config.scope_prompt.strip()
        if not scope:
            return prompt
        return f"{scope}\n\n{prompt}"

    @staticmethod
    def _generate_confirm_code() -> str:
        return "".join(
            secrets.choice(CONFIRM_CODE_ALPHABET) for _ in range(CONFIRM_CODE_LEN)
        )

    def _build_help_text(self) -> str:
        return (
            "Available commands:\n"
            "- `/help` — Show this help message\n"
            "- `/status` — Show active backend, session, workspace, mode, and pending confirmation\n"
            "- `/cancel` — Cancel active task and clear any pending confirmation\n"
            "- `/new [all]` — Start a fresh session for current backend (or all backends)\n"
            "- `/backend [name]` — List allowed backends or switch active backend\n"
            "- `/model [name|default]` — Show, set, or reset per-backend model override\n"
            "- `/workspace [alias]` — List allowed workspace aliases or switch workspace\n"
            "- `/exec <instruction>` (alias `/run`) — Prepare a confirmed write-mode task\n"
            "- `/confirm <CODE>` — Execute the pending `/exec` task using its 6-char code"
        )

    def _build_status_text(
        self,
        user_state: UserSessionState,
        active_backend: str,
        active_workspace: str,
        is_busy: bool,
    ) -> str:
        backend_state = user_state.backends.get(active_backend) or BackendSessionState()
        effective_model = self._effective_model(active_backend, backend_state) or "(default)"
        agent_label = backend_state.agent or "(default)"
        session_label = backend_state.session_id or "(none)"
        workspace_path = str(self.config.resolved_workspace_path(active_workspace))

        pending_line = "none"
        pending = user_state.pending_confirm
        if isinstance(pending, dict):
            now = self._clock()
            expires_at = float(pending.get("expires_at", 0.0))
            remaining = int(expires_at - now)
            if remaining > 0:
                pending_line = (
                    f"active ({remaining}s remaining, "
                    f"backend={pending.get('backend', '')}, "
                    f"workspace={pending.get('workspace_alias', '')})"
                )
            else:
                user_state.pending_confirm = None
                self._save_state()

        running_label = "running" if is_busy else "idle"
        return (
            f"Status: {running_label}\n"
            f"Backend: {active_backend}\n"
            f"Session ID: {session_label}\n"
            f"Model: {effective_model}\n"
            f"Agent: {agent_label}\n"
            f"Workspace: {active_workspace} ({workspace_path})\n"
            f"Modes: default={self.config.default_mode}, confirmed={self.config.confirmed_mode}\n"
            f"Pending confirm: {pending_line}"
        )

    def evaluate(
        self,
        userid: str,
        text: str,
        chattype: str = "single",
        is_mentioned: bool = False,
        is_busy: bool = False,
    ) -> GateDecision:
        """Evaluate an inbound message and return the GateDecision."""
        auth = self.authorize(userid, chattype=chattype, is_mentioned=is_mentioned)
        if auth == "ignore":
            return GateDecision(kind="ignore")
        if auth == "deny":
            return GateDecision(
                kind="reply",
                reply_text="Access denied: your user ID is not authorized to use this bridge.",
            )

        cleaned = text.strip()
        if not cleaned:
            return GateDecision(
                kind="reply",
                reply_text="Empty message. Send a prompt or `/help` for available commands.",
            )

        user_state = self.get_user_state(userid)
        active_backend = self._resolve_active_backend(user_state)
        active_workspace = self._resolve_active_workspace(user_state)

        if cleaned.startswith("/"):
            parts = cleaned.split(maxsplit=1)
            cmd = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""

            if cmd == "/help":
                return GateDecision(
                    kind="reply",
                    reply_text=self._build_help_text(),
                    is_bypass_busy=True,
                )

            if cmd == "/status":
                return GateDecision(
                    kind="reply",
                    reply_text=self._build_status_text(
                        user_state, active_backend, active_workspace, is_busy
                    ),
                    is_bypass_busy=True,
                )

            if cmd == "/cancel":
                if user_state.pending_confirm is not None:
                    user_state.pending_confirm = None
                    self._save_state()
                return GateDecision(
                    kind="cancel",
                    reply_text="Cancellation requested and any pending confirmation cleared.",
                    is_bypass_busy=True,
                )

            if cmd == "/new":
                if not arg:
                    backend_state = user_state.backends.setdefault(
                        active_backend, BackendSessionState()
                    )
                    backend_state.session_id = ""
                    self._save_state()
                    return GateDecision(
                        kind="reply",
                        reply_text=f"Started a new session for backend `{active_backend}`.",
                    )
                if arg.lower() == "all":
                    for bstate in user_state.backends.values():
                        bstate.session_id = ""
                    self._save_state()
                    return GateDecision(
                        kind="reply",
                        reply_text="Cleared saved sessions for all backends.",
                    )
                return GateDecision(
                    kind="reply",
                    reply_text="Usage: `/new` or `/new all`.",
                )

            if cmd == "/backend":
                allowed = self.config.effective_allowed_backends()
                if not arg:
                    lines = ["Allowed backends:"]
                    for name in allowed:
                        marker = " (active)" if name == active_backend else ""
                        lines.append(f"- `{name}`{marker}")
                    return GateDecision(kind="reply", reply_text="\n".join(lines))

                target = arg.lower()
                if target not in allowed:
                    return GateDecision(
                        kind="reply",
                        reply_text=(
                            f"Backend `{arg}` is not allowed. "
                            f"Allowed backends: {', '.join(allowed)}"
                        ),
                    )
                user_state.active_backend = target
                bstate = user_state.backends.setdefault(target, BackendSessionState())
                self._save_state()
                session_note = (
                    f" (resuming session `{bstate.session_id}`)"
                    if bstate.session_id
                    else " (fresh session)"
                )
                return GateDecision(
                    kind="reply",
                    reply_text=f"Switched active backend to `{target}`{session_note}.",
                )

            if cmd == "/model":
                bstate = user_state.backends.setdefault(
                    active_backend, BackendSessionState()
                )
                if not arg:
                    current = self._effective_model(active_backend, bstate) or "(default)"
                    return GateDecision(
                        kind="reply",
                        reply_text=f"Current model for `{active_backend}`: `{current}`",
                    )
                if arg.lower() in {"default", "reset", "clear"}:
                    bstate.model = ""
                    self._save_state()
                    return GateDecision(
                        kind="reply",
                        reply_text=f"Reset model override for `{active_backend}` to default.",
                    )

                if self.model_resolver is not None:
                    resolved = self.model_resolver(active_backend, arg)
                    if not resolved:
                        return GateDecision(
                            kind="reply",
                            reply_text=f"Invalid model `{arg}` for backend `{active_backend}`.",
                        )
                    bstate.model = resolved
                else:
                    if not _SAFE_MODEL_RE.match(arg):
                        return GateDecision(
                            kind="reply",
                            reply_text=(
                                f"Invalid model name `{arg}`. Allowed characters: "
                                "letters, digits, spaces, and ._()/:- (max 80 chars)."
                            ),
                        )
                    bstate.model = arg

                self._save_state()
                return GateDecision(
                    kind="reply",
                    reply_text=f"Set model for `{active_backend}` to `{bstate.model}`.",
                )

            if cmd == "/workspace":
                if not arg:
                    lines = ["Registered workspaces:"]
                    for alias in self.config.workspaces:
                        marker = " (active)" if alias == active_workspace else ""
                        resolved_path = self.config.resolved_workspace_path(alias)
                        lines.append(f"- `{alias}`{marker}: `{resolved_path}`")
                    return GateDecision(kind="reply", reply_text="\n".join(lines))

                if arg not in self.config.workspaces:
                    allowed_aliases = ", ".join(self.config.workspaces.keys())
                    return GateDecision(
                        kind="reply",
                        reply_text=(
                            f"Workspace `{arg}` is not registered. "
                            f"Allowed workspace aliases: {allowed_aliases}"
                        ),
                    )
                user_state.active_workspace = arg
                self._save_state()
                resolved_path = self.config.resolved_workspace_path(arg)
                return GateDecision(
                    kind="reply",
                    reply_text=f"Switched workspace to `{arg}` (`{resolved_path}`).",
                )

            if cmd in {"/exec", "/run"}:
                if not arg:
                    return GateDecision(
                        kind="reply",
                        reply_text="Usage: `/exec <instruction>` (or `/run <instruction>`).",
                    )
                code = self._generate_confirm_code()
                now = self._clock()
                expires_at = now + self.config.confirm_ttl_sec
                user_state.pending_confirm = {
                    "code": code,
                    "prompt": arg,
                    "backend": active_backend,
                    "workspace_alias": active_workspace,
                    "created_at": now,
                    "expires_at": expires_at,
                }
                self._save_state()
                preview = arg if len(arg) <= 200 else f"{arg[:197]}..."
                return GateDecision(
                    kind="reply",
                    reply_text=(
                        f"Confirmation required for `{self.config.confirmed_mode}` mode:\n"
                        f"- Backend: `{active_backend}`\n"
                        f"- Workspace: `{active_workspace}`\n"
                        f"- Instruction: {preview}\n"
                        f"- TTL: {self.config.confirm_ttl_sec}s\n\n"
                        f"Send `/confirm {code}` to execute, or `/cancel` to abort."
                    ),
                )

            if cmd == "/confirm":
                if not arg:
                    return GateDecision(
                        kind="reply",
                        reply_text="Usage: `/confirm <CODE>`.",
                    )
                pending = user_state.pending_confirm
                if not isinstance(pending, dict):
                    return GateDecision(
                        kind="reply",
                        reply_text="No pending `/exec` confirmation found.",
                    )

                now = self._clock()
                expires_at = float(pending.get("expires_at", 0.0))
                if now >= expires_at:
                    user_state.pending_confirm = None
                    self._save_state()
                    return GateDecision(
                        kind="reply",
                        reply_text="Pending confirmation code has expired. Please run `/exec` again.",
                    )

                expected_code = str(pending.get("code", "")).upper()
                supplied_code = arg.strip().upper()
                if not secrets.compare_digest(supplied_code, expected_code):
                    return GateDecision(
                        kind="reply",
                        reply_text="Invalid confirmation code. Please check the 6-character code or run `/cancel`.",
                    )

                bound_prompt = str(pending.get("prompt", ""))
                bound_backend = str(pending.get("backend", ""))
                bound_workspace = str(pending.get("workspace_alias", ""))

                # Consume single-use confirmation BEFORE returning run_agent.
                user_state.pending_confirm = None
                self._save_state()

                if bound_backend not in self.config.effective_allowed_backends():
                    return GateDecision(
                        kind="reply",
                        reply_text=f"Bound backend `{bound_backend}` is no longer allowed.",
                    )
                if bound_workspace not in self.config.workspaces:
                    return GateDecision(
                        kind="reply",
                        reply_text=f"Bound workspace `{bound_workspace}` is no longer registered.",
                    )

                bound_bstate = user_state.backends.get(bound_backend) or BackendSessionState()
                return GateDecision(
                    kind="run_agent",
                    prompt=self._apply_scope_prompt(bound_prompt),
                    backend=bound_backend,
                    mode=self.config.confirmed_mode,
                    model=self._effective_model(bound_backend, bound_bstate),
                    agent=bound_bstate.agent,
                    workspace_alias=bound_workspace,
                    workspace_path=str(self.config.resolved_workspace_path(bound_workspace)),
                    session_id=bound_bstate.session_id,
                    write_intent_hint=False,
                    is_bypass_busy=False,
                )

        # Normal prompt
        bstate = user_state.backends.get(active_backend) or BackendSessionState()
        return GateDecision(
            kind="run_agent",
            prompt=self._apply_scope_prompt(cleaned),
            backend=active_backend,
            mode=self.config.default_mode,
            model=self._effective_model(active_backend, bstate),
            agent=bstate.agent,
            workspace_alias=active_workspace,
            workspace_path=str(self.config.resolved_workspace_path(active_workspace)),
            session_id=bstate.session_id,
            write_intent_hint=detect_write_intent(cleaned),
            is_bypass_busy=False,
        )
