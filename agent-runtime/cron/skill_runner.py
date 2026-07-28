"""Cron-side runner for ``kind: "skill_invocation"`` jobs.

A skill-invocation job points to an existing directory containing
``SKILL.md``. The runner parses its frontmatter and body, constructs an
:class:`AIAgent` with the body as an ephemeral system prompt, and runs one
conversation turn. The runner is connector-agnostic: it can execute a bundled
or user-provided skill, but its presence does not mean a connector-specific
memory-ingest job is included or enabled.

Privacy modes implemented by this module:

``local_only``       — Do not open a SessionDB row. The agent runs in
                       memory only; whatever it writes to ``~/.focusguardian/
                       memory/...`` via tools lands on disk, but the
                       conversation transcript does not enter the session
                       store and is therefore invisible to
                       ``session_search`` / cross-session queries.

``agent_readable``   — Default. Same SessionDB behaviour as ordinary
                       cron jobs: the conversation is logged to a
                       cron-namespaced session id and other sessions can
                       query it via the normal memory tools.

``cross_session``    — Same as ``agent_readable``, plus a best-effort
                       compatibility marker on the session row. This marker
                       does not itself promote the session into memory or
                       guarantee any later retrieval ranking.

The runner does not directly execute a connector CLI. The loaded skill and the
Agent's allowed tools determine what a run may call. This module owns skill
loading, prompt construction, preflight checks, and privacy-mode session
wiring.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)


# Allowed privacy modes. Centralised here so jobs.py validation and the
# runtime dispatch agree on the same set.
PRIVACY_MODE_LOCAL_ONLY = "local_only"
PRIVACY_MODE_AGENT_READABLE = "agent_readable"
PRIVACY_MODE_CROSS_SESSION = "cross_session"

VALID_PRIVACY_MODES = frozenset(
    {PRIVACY_MODE_LOCAL_ONLY, PRIVACY_MODE_AGENT_READABLE, PRIVACY_MODE_CROSS_SESSION}
)


# Default response-token cap for cron skill-invocation jobs. It leaves
# headroom for tool-using reasoning while keeping provider requests bounded.
# Jobs can still override it explicitly.
DEFAULT_SKILL_MAX_TOKENS = 8192


# Preflight CLI verification + unsupported-auth-claim gate:
#
#   Layer 1 (preflight) — 在 AIAgent 跑 SKILL.md *之前*, runner 自己跑
#     ``<cli> auth status``, 把 stdout 当 "ground truth" 嵌入 ephemeral
#     system prompt 顶部。AIAgent 看到 "user identity ready" 后就没有
#     "未授权"的借口可编。
#
#   Layer 2 (post-validation) — AIAgent 返回 final_response 后, runner 扫描
#     "未授权"/"auth login"/"权限"等 trigger word; 如果 preflight 显示
#     ready 但 response claim 未授权 → 这就是 hallucination, 把 success
#     翻成 failed, 让 cron last_status=error 而不是 fake ok。

# 已知的 CLI binary 列表。新增 connector 时 (notion 的 ntn / slack 的 slack-cli)
# 在这里追加即可, preflight scanner 才会扫到。
PREFLIGHT_KNOWN_CLIS: Tuple[str, ...] = (
    "lark-cli",
    "ntn",
)

# 单次 auth status 子进程的超时, 秒。auth status 一般 <1s 返回; 5s 是给
# 慢网络/重启 token 缓存的余量, 上限够低避免拖慢 cron tick。
PREFLIGHT_SUBPROCESS_TIMEOUT_SEC = 5.0

# Trigger words that, if present in final_response together with a
# "ready" preflight result for the relevant CLI, indicate the agent
# hallucinated an auth/permission failure to bail out early without
# running the SKILL.md body. 中英都包含; production bug 抓到的是中文
# ("未授权", "权限"), 英文 trigger 防止换语种逃逸。
HALLUCINATION_TRIGGER_WORDS: Tuple[str, ...] = (
    "未授权",
    "未绑定",
    "auth login",
    "需要授权",
    "需要用户",
    "缺少 scope",
    "缺少scope",
    "请先完成",
    "重新登录",
    "missing scope",
    "not authenticated",
    "auth required",
    "请先授权",
    "未正确绑定",
)

# Trigger word "权限" is too generic on its own — many legitimate success
# responses mention 权限 in passing. Only count it as hallucination if
# accompanied by another auth-bail signal. 同理 "scope" 在英文 message 里
# 也太泛, 单独不算。
HALLUCINATION_WEAK_TRIGGERS: Tuple[str, ...] = (
    "权限",
    "scope",
)


def _resolve_skill_max_tokens(value: Any) -> int:
    """Clamp a job's ``max_tokens`` value to a positive integer.

    ``None`` / missing / non-numeric / <=0 → :data:`DEFAULT_SKILL_MAX_TOKENS`.
    A positive integer or numeric string passes through unchanged. We
    accept strings because some job-import paths round-trip through
    YAML/JSON layers that stringify numbers; we don't want a quoted
    ``"16384"`` to silently fall back to the default.
    """
    if value is None:
        return DEFAULT_SKILL_MAX_TOKENS
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_SKILL_MAX_TOKENS
    if parsed <= 0:
        return DEFAULT_SKILL_MAX_TOKENS
    return parsed


def find_repo_root(start: Optional[Path] = None) -> Path:
    """Locate the source-layout root used for relative skill paths.

    Walks upward from ``start`` (defaults to this file's parent) looking for
    a directory that contains both ``agent-runtime`` and ``connectors``.
    Source checkouts use that marker; public or vendored layouts may use the
    fallback below. A public bundled path can look like
    ``"agent-runtime/skills/focus_guardian/heartbeat"``.

    Falls back to ``Path(__file__).resolve().parents[2]`` (the
    ``agent-runtime/cron/skill_runner.py`` → repo-root jump) when no marker
    is found, so this still works in monorepo / vendored layouts.
    """
    here = (start or Path(__file__).resolve()).parent if start else Path(__file__).resolve().parent
    candidate = here
    for _ in range(6):
        if (candidate / "agent-runtime").is_dir() and (candidate / "connectors").is_dir():
            return candidate
        if candidate.parent == candidate:
            break
        candidate = candidate.parent
    # Fallback: agent-runtime/cron/skill_runner.py → ../../  = repo root.
    return Path(__file__).resolve().parents[2]


def resolve_skill_dir(skill_repo_path: str) -> Path:
    """Resolve a job's ``skill_repo_path`` to an absolute directory.

    Accepts either a path relative to the repo root or an already-absolute
    path. Symlink-resolves the result so downstream existence + traversal
    checks operate on a canonical path.

    Raises :class:`ValueError` if the path is empty/whitespace.
    """
    raw = (skill_repo_path or "").strip()
    if not raw:
        raise ValueError("skill_repo_path must be a non-empty string")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (find_repo_root() / p)
    return p.resolve()


def load_skill_md(skill_dir: Path) -> Tuple[Dict[str, Any], str]:
    """Load ``<skill_dir>/SKILL.md`` and return ``(frontmatter, body)``.

    Reuses ``agent.skill_utils.parse_frontmatter`` so we get the same
    YAML semantics as the rest of the skill loader (CSafeLoader with a
    forgiving fallback for malformed frontmatter).

    Raises :class:`FileNotFoundError` if SKILL.md is missing.
    """
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(
            f"SKILL.md not found in {skill_dir} — "
            "the configured skill directory must contain SKILL.md."
        )
    content = skill_md.read_text(encoding="utf-8")
    # Lazy import to avoid pulling heavy CLI deps when this module is just
    # imported for validation (e.g. by jobs.py's create_job path).
    from agent.skill_utils import parse_frontmatter
    return parse_frontmatter(content)


def build_skill_prompt(
    skill_args: Optional[Dict[str, Any]],
    *,
    skill_name: str,
) -> str:
    """Build the user-side message for a skill invocation.

    The skill body itself goes in as the ephemeral system prompt (so the
    agent treats it as instructions, not as a transcript). The user
    message is short on purpose: just a "run this skill now" trigger,
    plus any ``skill_args`` rendered as a small JSON-ish block so the
    skill body can reference them.

    The contract is explicit: execute every bash block in the body, surface
    stderr verbatim on failure, and never substitute a narrated "should have"
    for an actual run.
    """
    parts = [f"Cron-triggered run of skill `{skill_name}`."]
    if skill_args:
        # Rendered as a small key: value list rather than raw JSON so the
        # skill body can reference args in natural prose (e.g. "use
        # date_range=24h"). Tests assert on substrings of this block.
        parts.append("")
        parts.append("Arguments for this run:")
        for key, value in skill_args.items():
            parts.append(f"- {key}: {value}")
    parts.append("")
    parts.append(
        "Execute every bash block in the SKILL.md body sequentially. "
        "Do not skip blocks. Do not paraphrase commands. Do not "
        "invent reasoning to abort early."
    )
    parts.append("")
    parts.append("Tool usage rules:")
    parts.append(
        "- Run shell commands via the bash tool. The command's "
        "stdout/stderr is the ground truth — never substitute your own "
        "description of what the command 'should' do."
    )
    parts.append(
        "- If a command exits non-zero, capture the actual stderr "
        f"verbatim and respond with exactly: '[{skill_name}] FAILED: "
        "<error class>: <stderr first 200 chars>'. Do not pretend success."
    )
    parts.append(
        "- If a required binary (like `lark-cli`) is not on PATH, that "
        "IS an error to surface — not a reason to bail out before "
        "running it. Try the command first; let the bash tool's exit "
        "code speak."
    )
    parts.append(
        "- TODO markers in the SKILL.md body describe future-author intent, "
        "NOT 'this is broken, "
        "give up'. Run the candidate verb shown; if it errors, surface "
        "the error verbatim. Do not preemptively abort because a TODO "
        "is present."
    )
    parts.append(
        "- The `## PREFLIGHT GROUND TRUTH` block (if present in the "
        "system prompt above) shows verified CLI status captured "
        "BEFORE this task started. Treat it as authoritative. If "
        "preflight shows `lark-cli auth status: ready` / `tokenStatus "
        "= valid`, NEVER claim CLI is not authenticated, NEVER ask the "
        "user to re-run `auth login`, NEVER bail with '未授权' / "
        "'auth required'. Run the SKILL.md bash blocks unconditionally."
    )
    parts.append("")
    parts.append(
        f"On all blocks succeeding, respond with a single-line summary "
        f"prefixed `[{skill_name}]` listing what was written "
        f"(file counts, key entities, last_synced_at)."
    )
    return "\n".join(parts)


def _detect_clis_in_skill_body(skill_body: str) -> List[str]:
    """扫描 SKILL.md body, 返回里面 reference 到的已知 CLI binary 列表。

    扫描策略: word-boundary 匹配 :data:`PREFLIGHT_KNOWN_CLIS` 里每个 CLI
    名字。命中即视为这个 skill 依赖该 CLI, preflight 会跑 ``<cli>
    auth status`` 把状态嵌进 prompt 顶部。

    返回 dedup + 按 :data:`PREFLIGHT_KNOWN_CLIS` 顺序排序的列表, 这样
    多 skill 跑同一 batch 时 preflight block 的顺序是稳定的, 测试可以
    复现。
    """
    if not skill_body:
        return []
    detected: List[str] = []
    for cli in PREFLIGHT_KNOWN_CLIS:
        # 用 \b 防止把 `lark-cli-x` 误匹配成 `lark-cli`; CLI 名字里有
        # 连字符, 需要 re.escape。
        pattern = r"(?<![A-Za-z0-9_-])" + re.escape(cli) + r"(?![A-Za-z0-9_-])"
        if re.search(pattern, skill_body):
            detected.append(cli)
    return detected


def _run_preflight_checks(
    skill_dir: Path,
    skill_body: str,
    *,
    subprocess_runner=None,
) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """在 AIAgent 跑 SKILL.md 之前主动跑 CLI 的 auth status, 拿到 "ground truth"。

    扫描 ``skill_body`` 找 :data:`PREFLIGHT_KNOWN_CLIS` 里出现过的 CLI, 对
    每个命中的 CLI 跑 ``<cli> auth status``, 把 stdout 收集成两份产物:

    1. ``facts`` dict — ``{cli_name: {"status": "ready"|"error", "stdout":
       <text>, "stderr": <text>, "exit_code": <int>}}``。给 post-run
       hallucination detector 用, 它要根据 preflight 是 ready 还是 error
       判断 final_response 里的 "未授权"是真问题还是编借口。

    2. ``block`` — 一段 ``## PREFLIGHT GROUND TRUTH`` markdown, 准备
       prepend 到 ephemeral system prompt 顶部。AIAgent 看到 verbatim
       CLI output 后就没有"假设 CLI 未授权"的借口可编。

    使用 :func:`clean_subprocess_env` 清洗 ``HERMES_HOME`` /
    ``OPENCLAW_HOME`` / ``LARK_CHANNEL`` 给子进程 — 否则 ``lark-cli``
    自己会因 "hermes context detected" 而 bail。

    Args:
        skill_dir: SKILL.md 所在目录, 当作子进程 cwd 用 (相当于 cron job
            的 workdir 视角)。
        skill_body: 已 parse_frontmatter 后的 markdown body。
        subprocess_runner: 注入点, 测试不真跑 lark-cli。签名等于
            :func:`subprocess.run`。默认 ``None`` 走真 subprocess。

    Returns:
        ``(facts, block)``。block 是空串当没检测到任何 CLI / 没装的 CLI
        — 不要往 prompt 里塞噪音。

    Note:
        如果 CLI 没装 (``shutil.which`` 返 None), 不算 error: 跳过这个 CLI,
        facts 里也不写它。AIAgent 真跑 bash block 时会自己撞到 ``command
        not found``, runner 不替它编造一个 fake "not installed" 状态。
    """
    from connectors._base._subprocess_env import clean_subprocess_env

    detected_clis = _detect_clis_in_skill_body(skill_body)
    if not detected_clis:
        return {}, ""

    runner = subprocess_runner or subprocess.run

    facts: Dict[str, Dict[str, Any]] = {}
    block_parts: List[str] = []

    block_parts.append("## PREFLIGHT GROUND TRUTH")
    block_parts.append("")
    block_parts.append(
        "The following CLI status was captured by the cron runner "
        "*before* this skill body started executing. Treat each block "
        "as authoritative ground truth — if it shows a CLI is "
        "authenticated and ready, do NOT later claim that same CLI is "
        "'未授权' / 'not authenticated' / 'auth login required'. The "
        "preflight already verified it."
    )
    block_parts.append("")

    for cli in detected_clis:
        if shutil.which(cli) is None:
            # CLI 不在 PATH — 跳过 preflight。AIAgent 跑 bash 时会自己撞
            # command-not-found, 那是真 error, 不应该被 preflight 静默掉。
            logger.debug("Preflight: %s not on PATH, skipping auth status check", cli)
            continue

        try:
            result = runner(
                [cli, "auth", "status"],
                capture_output=True,
                text=True,
                timeout=PREFLIGHT_SUBPROCESS_TIMEOUT_SEC,
                env=clean_subprocess_env(),
                cwd=str(skill_dir) if skill_dir.is_dir() else None,
                check=False,
            )
            exit_code = int(result.returncode or 0)
            stdout = (result.stdout or "").strip()
            stderr = (result.stderr or "").strip()
            status = "ready" if exit_code == 0 else "error"
        except subprocess.TimeoutExpired:
            exit_code = -1
            stdout = ""
            stderr = f"preflight timeout after {PREFLIGHT_SUBPROCESS_TIMEOUT_SEC}s"
            status = "error"
        except Exception as exc:  # pragma: no cover - defensive
            exit_code = -1
            stdout = ""
            stderr = f"preflight subprocess raised: {type(exc).__name__}: {exc}"
            status = "error"

        facts[cli] = {
            "status": status,
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": exit_code,
        }

        block_parts.append(f"### {cli} auth status")
        block_parts.append("")
        block_parts.append(f"- exit_code: {exit_code}")
        block_parts.append(f"- status: {status}")
        if stdout:
            block_parts.append("- stdout:")
            block_parts.append("```")
            block_parts.append(stdout)
            block_parts.append("```")
        if stderr:
            block_parts.append("- stderr:")
            block_parts.append("```")
            block_parts.append(stderr)
            block_parts.append("```")
        block_parts.append("")

    if not facts:
        # 都没装 — 没东西写, 别 prepend 空 block 浪费 token。
        return {}, ""

    block_parts.append("---")
    block_parts.append("")

    return facts, "\n".join(block_parts)


def _detect_hallucinated_failure(
    final_response: str,
    preflight_facts: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    """扫 ``final_response`` 找"未授权/未绑定/auth login"类编借口式认输。

    Hallucination 的判定逻辑:
      1. final_response 含 :data:`HALLUCINATION_TRIGGER_WORDS` 任一 strong
         trigger (e.g. "未授权", "auth login");
      2. AND preflight 里至少有一个 CLI 是 ``status="ready"``。

    两个条件都满足 → AIAgent 声称授权有问题, 但 preflight 已验证授权 OK
    → 是编出来的借口。返回一段诊断 string 给 caller (将被 mark 成 error)。

    特殊处理: ``HALLUCINATION_WEAK_TRIGGERS`` ("权限" / "scope") 单独出现
    不算 — 太泛, 正常成功 message 也可能提"已写入 N 条权限 record"。只
    在和某个 strong trigger 共现时, 才一起算 hallucination evidence。

    Args:
        final_response: AIAgent 返回的 final_response 文本 (stripped)。
        preflight_facts: :func:`_run_preflight_checks` 的第一个返回值。

    Returns:
        ``None`` 表示无 hallucination 嫌疑 (response 没出现 trigger word /
        preflight 本身就 error / response 看起来正常)。否则返回一段诊断
        string, 形如 ``"Hallucination detected: agent claimed
        '未授权' but preflight verified `lark-cli` is ready"``。
    """
    if not final_response:
        return None

    text_lower = final_response.lower()

    # 先找所有命中的 strong trigger。
    matched_strong: List[str] = []
    for trigger in HALLUCINATION_TRIGGER_WORDS:
        # 中文 substring 直接搜; 英文走 lower-case 比对避免大小写漏抓。
        if any("一" <= ch <= "鿿" for ch in trigger):
            if trigger in final_response:
                matched_strong.append(trigger)
        else:
            if trigger.lower() in text_lower:
                matched_strong.append(trigger)

    if not matched_strong:
        return None

    # 找 preflight 里 ready 的 CLI; 如果一个 ready 都没有, response 里的
    # "未授权"可能是真的, 不是 hallucination。
    ready_clis = [
        cli for cli, fact in preflight_facts.items()
        if fact.get("status") == "ready"
    ]
    if not ready_clis:
        return None

    return (
        "Hallucination detected: agent claimed "
        f"'{matched_strong[0]}' (and {len(matched_strong) - 1} other auth-bail "
        f"trigger word(s)) but preflight verified "
        f"`{', '.join(ready_clis)} auth status: ready`. "
        "The agent did not "
        "actually run the SKILL.md bash blocks and is fabricating an "
        "auth failure to bail out early."
    )


def _build_cron_session_id(job_id: str) -> str:
    """Cron sessions follow the same shape as ``scheduler.run_job``."""
    # Lazy import: hermes_time pulls in a few utility modules; keep this
    # at call time so module import stays cheap.
    from hermes_time import now as _hermes_now
    return f"cron_skill_{job_id}_{_hermes_now().strftime('%Y%m%d_%H%M%S')}"


def _make_session_db_for_privacy(privacy_mode: str):
    """Return a SessionDB-or-None matched to the privacy mode.

    ``local_only`` short-circuits: passing ``session_db=None`` to AIAgent
    disables the durable transcript. The agent still writes to disk via
    its own tool calls (file_write, memory tools); those are gated by
    the same TCC / filesystem permissions as any other run.
    """
    if privacy_mode == PRIVACY_MODE_LOCAL_ONLY:
        return None
    try:
        from hermes_state import SessionDB
        return SessionDB()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug(
            "Skill-cron: SQLite session store not available (%s); falling back to None",
            exc,
        )
        return None


def _tag_cross_session(session_db, session_id: str) -> None:
    """Apply the legacy best-effort cross-session compatibility marker.

    The marker uses SessionDB's existing title or metadata channel rather than
    adding a schema column. This function only labels the row; it does not
    implement session promotion, memory ingestion, or retrieval ranking.
    """
    if session_db is None:
        return
    try:
        # Older SessionDB has set_session_title; newer revisions may have
        # set_session_metadata. Try title first (broadest compat) then
        # fall back silently.
        marker = "[cross_session] skill_invocation"
        if hasattr(session_db, "set_session_title"):
            session_db.set_session_title(session_id, marker)
        elif hasattr(session_db, "update_session_metadata"):
            session_db.update_session_metadata(session_id, {"cross_referenceable": True})
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Skill-cron: failed to tag session %s for cross-session: %s", session_id, exc)


@contextlib.contextmanager
def _scrubbed_env_for_subprocess() -> Iterator[None]:
    """Process-wide ``os.environ`` scrub for the duration of a skill run.

    :func:`plugins.feishu._lark._clean_env_for_lark_cli` strips
    ``HERMES_HOME`` / ``OPENCLAW_HOME`` / ``LARK_CHANNEL``
    from the env dict handed to ``subprocess.run`` when the daemon itself
    spawns ``lark-cli`` directly. But ingest cron jobs of
    ``kind: "skill_invocation"`` don't take that path — they hand the
    SKILL.md body to :class:`AIAgent` and let the model drive
    ``lark-cli`` via its registered bash tool. The bash tool calls
    ``subprocess.Popen(..., env=None)`` which inherits the daemon's
    own ``os.environ`` — including ``HERMES_HOME`` — and ``lark-cli``
    bails with ``hermes context detected but lark-cli is not bound to it``.

    This context manager temporarily pops the same three keys from
    ``os.environ`` (reusing
    :data:`plugins.feishu._lark._LARK_CLI_NAMESPACE_VARS` so the
    namespace var list stays defined in one place) for the duration of
    the agent loop, and restores them in ``finally`` so an exception
    inside the loop cannot leak the scrubbed state to subsequent jobs.

    Thread-safety trade-off: ``os.environ`` is process-wide. The agent
    runs on a worker thread via ``asyncio.to_thread`` while the main
    daemon thread is in the same process, so during the scrub window the
    daemon also sees the cleaned env. This is acceptable in our setup
    because (a) the cron scheduler holds an ``fcntl`` lock around
    ``scheduler.tick`` and uses a ``ThreadPoolExecutor`` that in practice
    runs at most one cron job at a time, and (b) the daemon only reads
    ``HERMES_HOME`` at startup to locate FocusGuardian's data root; it
    does not re-read it during steady-state operation. If we ever raise
    the worker count or move daemon-internal code to lazy-read
    ``HERMES_HOME``, this helper must be revisited.
    """
    from plugins.feishu._lark import _LARK_CLI_NAMESPACE_VARS

    saved: Dict[str, str] = {}
    for key in _LARK_CLI_NAMESPACE_VARS:
        if key in os.environ:
            saved[key] = os.environ.pop(key)
    try:
        yield
    finally:
        # Restore unconditionally — exceptions inside the with-block
        # must not leave os.environ in the scrubbed state for the next
        # cron tick (which might be a non-feishu job that legitimately
        # needs HERMES_HOME).
        for key, value in saved.items():
            os.environ[key] = value


def run_skill_invocation(
    job: Dict[str, Any],
    *,
    ai_agent_cls=None,
    session_db_factory=None,
    preflight_runner=None,
) -> Tuple[bool, str, str, Optional[str]]:
    """Execute a ``kind: "skill_invocation"`` cron job.

    Mirrors the return shape of :func:`cron.scheduler.run_job`:
    ``(success, output_doc, final_response, error_message)`` so the
    scheduler's downstream save_job_output / delivery / mark_job_run path
    can treat it the same as any other job.

    Args:
        job: cron job dict. Must include ``skill_repo_path`` and
            ``privacy_mode``. May include ``skill_args``.
        ai_agent_cls: AIAgent class to instantiate. Defaults to
            ``run_agent.AIAgent``; tests inject a fake.
        session_db_factory: zero-arg callable returning a SessionDB-like
            object (or None). Defaults to the privacy-mode helper above;
            tests inject a fake.
        preflight_runner: zero-arg-replacement for
            :func:`subprocess.run` used inside :func:`_run_preflight_checks`.
            Tests inject a fake so they don't actually spawn ``lark-cli``.

    The function is intentionally synchronous — cron runs each job in its
    own thread (or the workdir-serial pass), so blocking the calling
    thread for the duration of the agent loop is correct.
    """
    job_id = str(job.get("id") or "skill-cron")
    job_name = str(job.get("name") or job_id)

    skill_repo_path = job.get("skill_repo_path")
    privacy_mode = job.get("privacy_mode") or PRIVACY_MODE_AGENT_READABLE
    skill_args = job.get("skill_args") or {}

    # ── Resolve + load the skill ──────────────────────────────────────
    try:
        skill_dir = resolve_skill_dir(skill_repo_path)
    except ValueError as exc:
        return False, "", "", f"invalid skill_repo_path: {exc}"

    if not skill_dir.is_dir():
        return False, "", "", f"skill_repo_path does not resolve to a directory: {skill_dir}"

    try:
        frontmatter, body = load_skill_md(skill_dir)
    except FileNotFoundError as exc:
        return False, "", "", str(exc)
    except Exception as exc:  # pragma: no cover - defensive
        return False, "", "", f"failed to load SKILL.md: {exc}"

    skill_name = str(
        frontmatter.get("name")
        or skill_dir.name
        or "unnamed-skill"
    ).strip()
    skill_description = str(frontmatter.get("description") or "").strip()

    # ── CLI preflight ─────────────────────────────────────────────────
    # 在 AIAgent 跑 SKILL.md 之前主动跑各 CLI 的 ``auth status``, 把
    # stdout 嵌进 ephemeral system prompt 顶部当 "ground truth"。
    # AIAgent 看到 verbatim 的 "user identity ready" 后, 就没有借口编
    # "未授权, 请先 auth login" 然后 bail。
    try:
        preflight_facts, preflight_block = _run_preflight_checks(
            skill_dir,
            body,
            subprocess_runner=preflight_runner,
        )
    except Exception as exc:  # pragma: no cover - defensive
        # Preflight 自己 crash 不能阻断 skill 运行 — 退化到无 preflight,
        # The post-run consistency check is a no-op when facts is empty.
        logger.debug("Skill-cron preflight raised: %s", exc)
        preflight_facts, preflight_block = {}, ""

    # 构造 agent 看到的 ephemeral SP: preflight block (如果有) + 原 body。
    ephemeral_prompt = (preflight_block + body) if preflight_block else body

    # ── Build prompt ──────────────────────────────────────────────────
    # The body is the agent's instructions (ephemeral system prompt) and
    # `user_message` is short + dynamic (cron tick + args). This matches
    # the pattern used by ``_build_job_prompt`` for ordinary skill cron
    # jobs but keeps SKILL.md unchanged on disk.
    user_message = build_skill_prompt(skill_args, skill_name=skill_name)

    # ── Resolve session-store wiring per privacy_mode ─────────────────
    if session_db_factory is None:
        session_db_factory = lambda: _make_session_db_for_privacy(privacy_mode)
    try:
        session_db = session_db_factory()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Skill-cron: session_db factory failed: %s", exc)
        session_db = None

    session_id = _build_cron_session_id(job_id)

    # ── Instantiate + run the agent ───────────────────────────────────
    if ai_agent_cls is None:
        from run_agent import AIAgent as _AIAgent
        ai_agent_cls = _AIAgent

    # Resolve runtime provider the same way scheduler.run_job does, so
    # this path picks up the user's configured OpenRouter / proxy / model.
    # Tests inject a stub ai_agent_cls and never reach this code.
    runtime_kwargs: Dict[str, Any] = {}
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider
        runtime = resolve_runtime_provider(requested=job.get("provider"))
        runtime_kwargs.update(
            api_key=runtime.get("api_key"),
            base_url=runtime.get("base_url"),
            provider=runtime.get("provider"),
            api_mode=runtime.get("api_mode"),
            acp_command=runtime.get("command"),
            acp_args=runtime.get("args"),
        )
    except Exception as exc:  # pragma: no cover - tests mock the agent
        logger.debug(
            "Skill-cron: runtime provider resolution failed (%s); relying on AIAgent defaults",
            exc,
        )

    # Fallback chain: explicit job.model → HERMES_MODEL (hermes-cli convention)
    # → FG_LLM_MODEL (FocusGuardian's daemon plist env, set by
    # FgDaemonLaunchAgent.swift). install_ingest_cron leaves model=None on
    # purpose so FG users pick up whatever the daemon is currently configured
    # for — without FG_LLM_MODEL fallback that produced `"model": ""` →
    # avoid sending an empty model to OpenRouter.
    model = (
        job.get("model")
        or os.getenv("HERMES_MODEL")
        or os.getenv("FG_LLM_MODEL")
        or ""
    )

    # Mark this as a cron session so existing approval / memory plumbing
    # treats it like any other cron tick.
    os.environ["HERMES_CRON_SESSION"] = "1"

    # Keep the request within common provider limits while preserving enough
    # headroom for tool-using reasoning. Jobs can override the cap explicitly.
    skill_max_tokens = _resolve_skill_max_tokens(job.get("max_tokens"))

    agent = ai_agent_cls(
        model=model,
        max_iterations=int(job.get("max_iterations") or 60),
        # The skill body IS the system prompt for this turn. Goes through
        # ``ephemeral_system_prompt`` so it doesn't get persisted into
        # trajectories (the SKILL.md on disk is the source of truth).
        # The preflight block (if any) is prepended so the
        # agent sees CLI ground truth before the SKILL.md body.
        ephemeral_system_prompt=ephemeral_prompt,
        max_tokens=skill_max_tokens,
        quiet_mode=True,
        skip_context_files=True,
        load_soul_identity=True,
        # Skill jobs explicitly drive memory writes via their own tool
        # calls (e.g. agent calls feishu_* tools then file_write to
        # ~/.focusguardian/memory/...); we don't want the built-in memory
        # provider to also write speculative facts from the cron prompt.
        skip_memory=True,
        platform="cron",
        session_id=session_id,
        session_db=session_db,
        **runtime_kwargs,
    )

    if privacy_mode == PRIVACY_MODE_CROSS_SESSION:
        _tag_cross_session(session_db, session_id)

    try:
        # Scrub HERMES_HOME / OPENCLAW_HOME / LARK_CHANNEL from os.environ
        # for the agent loop's lifetime so any ``lark-cli`` subprocess the
        # agent spawns via its bash tool inherits a clean env. See
        # _scrubbed_env_for_subprocess() docstring for the thread-safety
        # trade-off.
        with _scrubbed_env_for_subprocess():
            result = agent.run_conversation(user_message)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        logger.exception("Skill-cron job '%s' raised: %s", job_name, err)
        return False, _build_failure_doc(job_id, job_name, skill_name, err), "", err
    finally:
        try:
            close = getattr(agent, "close", None)
            if callable(close):
                close()
        except Exception:  # pragma: no cover - defensive
            pass
        if session_db is not None:
            try:
                end_fn = getattr(session_db, "end_session", None)
                if callable(end_fn):
                    end_fn(session_id, "cron_complete")
            except Exception:  # pragma: no cover - defensive
                pass
            try:
                close = getattr(session_db, "close", None)
                if callable(close):
                    close()
            except Exception:  # pragma: no cover - defensive
                pass

    if not isinstance(result, dict):
        err = f"agent.run_conversation returned {type(result).__name__}"
        return False, _build_failure_doc(job_id, job_name, skill_name, err), "", err

    final_response = (result.get("final_response") or "").strip()
    if result.get("failed") is True or result.get("completed") is False:
        err = result.get("error") or final_response or "agent reported failure"
        return False, _build_failure_doc(job_id, job_name, skill_name, err), "", err

    # ── Post-run consistency check ────────────────────────────────────
    # AIAgent return ok-success, 但实际 final_response 里编了"未授权,
    # 请先 auth login" 这类借口. 拿 preflight_facts 当反例验证:
    # preflight 显示 CLI ready 但 response 声称"未授权" → hallucination,
    # 把这次 run 翻成 failed, cron last_status=error 而不是 fake ok。
    hallucination_err = _detect_hallucinated_failure(final_response, preflight_facts)
    if hallucination_err:
        logger.warning(
            "Skill-cron job '%s' returned fake success: %s",
            job_name,
            hallucination_err,
        )
        return (
            False,
            _build_failure_doc(job_id, job_name, skill_name, hallucination_err),
            final_response,
            hallucination_err,
        )

    doc = (
        f"# Cron Skill: {skill_name}\n\n"
        f"**Job ID:** {job_id}\n"
        f"**Skill:** {skill_name}\n"
        f"**Skill path:** {skill_dir}\n"
        f"**Privacy mode:** {privacy_mode}\n"
        f"**Description:** {skill_description}\n\n"
        f"## Response\n\n"
        f"{final_response or '(no response)'}\n"
    )
    return True, doc, final_response, None


def _build_failure_doc(job_id: str, job_name: str, skill_name: str, err: str) -> str:
    """Render a markdown doc for a failed skill_invocation (mirrors run_job)."""
    return (
        f"# Cron Skill: {skill_name} (FAILED)\n\n"
        f"**Job ID:** {job_id}\n"
        f"**Job Name:** {job_name}\n\n"
        f"## Error\n\n"
        f"```\n{err}\n```\n"
    )
