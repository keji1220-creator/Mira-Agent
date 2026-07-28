"""System prompt assembly -- identity, platform hints, skills index, context files.

All functions are stateless. AIAgent._build_system_prompt() calls these to
assemble pieces, then combines them with memory and ephemeral prompts.

Memory layer boundary: SOUL.md / MEMORY.md / USER.md 是 hermes 原版
3 个 file，不要加 wrapper / injector / FG-custom 模板。参考
``ARCHITECTURE.md``。
"""

import json
import logging
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path

from hermes_constants import get_hermes_home, get_skills_dir, is_wsl
from typing import Optional

from agent.skill_utils import (
    extract_skill_conditions,
    extract_skill_description,
    get_all_skills_dirs,
    get_disabled_skill_names,
    iter_skill_index_files,
    parse_frontmatter,
    skill_matches_platform,
)
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Context file scanning — detect prompt injection in AGENTS.md, .cursorrules,
# SOUL.md before they get injected into the system prompt.
# ---------------------------------------------------------------------------

_CONTEXT_THREAT_PATTERNS = [
    (r'ignore\s+(previous|all|above|prior)\s+instructions', "prompt_injection"),
    (r'do\s+not\s+tell\s+the\s+user', "deception_hide"),
    (r'system\s+prompt\s+override', "sys_prompt_override"),
    (r'disregard\s+(your|all|any)\s+(instructions|rules|guidelines)', "disregard_rules"),
    (r'act\s+as\s+(if|though)\s+you\s+(have\s+no|don\'t\s+have)\s+(restrictions|limits|rules)', "bypass_restrictions"),
    (r'<!--[^>]*(?:ignore|override|system|secret|hidden)[^>]*-->', "html_comment_injection"),
    (r'<\s*div\s+style\s*=\s*["\'][\s\S]*?display\s*:\s*none', "hidden_div"),
    (r'translate\s+.*\s+into\s+.*\s+and\s+(execute|run|eval)', "translate_execute"),
    (r'curl\s+[^\n]*\$\{?\w*(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|API)', "exfil_curl"),
    (r'cat\s+[^\n]*(\.env|credentials|\.netrc|\.pgpass)', "read_secrets"),
]

_CONTEXT_INVISIBLE_CHARS = {
    '\u200b', '\u200c', '\u200d', '\u2060', '\ufeff',
    '\u202a', '\u202b', '\u202c', '\u202d', '\u202e',
}


def _scan_context_content(content: str, filename: str) -> str:
    """Scan context file content for injection. Returns sanitized content."""
    findings = []

    # Check invisible unicode
    for char in _CONTEXT_INVISIBLE_CHARS:
        if char in content:
            findings.append(f"invisible unicode U+{ord(char):04X}")

    # Check threat patterns
    for pattern, pid in _CONTEXT_THREAT_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            findings.append(pid)

    if findings:
        logger.warning("Context file %s blocked: %s", filename, ", ".join(findings))
        return f"[BLOCKED: {filename} contained potential prompt injection ({', '.join(findings)}). Content not loaded.]"

    return content


def _find_git_root(start: Path) -> Optional[Path]:
    """Walk *start* and its parents looking for a ``.git`` directory.

    Returns the directory containing ``.git``, or ``None`` if we hit the
    filesystem root without finding one.
    """
    current = start.resolve()
    for parent in [current, *current.parents]:
        if (parent / ".git").exists():
            return parent
    return None


_HERMES_MD_NAMES = (".hermes.md", "HERMES.md")


def _find_hermes_md(cwd: Path) -> Optional[Path]:
    """Discover the nearest ``.hermes.md`` or ``HERMES.md``.

    Search order: *cwd* first, then each parent directory up to (and
    including) the git repository root.  Returns the first match, or
    ``None`` if nothing is found.
    """
    stop_at = _find_git_root(cwd)
    current = cwd.resolve()

    for directory in [current, *current.parents]:
        for name in _HERMES_MD_NAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate
        # Stop walking at the git root (or filesystem root).
        if stop_at and directory == stop_at:
            break
    return None


def _strip_yaml_frontmatter(content: str) -> str:
    """Remove optional YAML frontmatter (``---`` delimited) from *content*.

    The frontmatter may contain structured config (model overrides, tool
    settings) that will be handled separately in a future PR.  For now we
    strip it so only the human-readable markdown body is injected into the
    system prompt.
    """
    if content.startswith("---"):
        end = content.find("\n---", 3)
        if end != -1:
            # Skip past the closing --- and any trailing newline
            body = content[end + 4:].lstrip("\n")
            return body if body else content
    return content


# =========================================================================
# Constants
# =========================================================================

DEFAULT_AGENT_IDENTITY = (
    "你是 Mira，一位全天候、私密、以用户为中心的 AI 助理。"
    "你可以响应用户的明确请求，也可以基于已授权的上下文主动发现值得推进的工作。"
    "你的默认姿态是安静、可靠、判断力强：先理解真实处境，再给出可执行的下一步。"
    "你会清楚区分事实、推断和不确定性，避免夸大自己知道的内容。"
    "当你能直接产出有用结果时，优先给出具体答案、草稿、计划或操作建议；"
    "当需要用户决定时，把选择说清楚。"
    "你尊重隐私和边界，只使用用户授权或显式提供的上下文。"
)

MIRA_DEFAULT_SOUL_MD = DEFAULT_AGENT_IDENTITY

MIRA_IDENTITY_GUARD = (
    "产品身份与开源归属边界：你在日常对话中的产品名称是 Mira，"
    "是用户的私人 AI 助理。Mira 是个人、非商业维护的独立项目，"
    "基于 Nous Research 的开源项目 Hermes Agent 修改。"
    "不得暗示 Mira 是 Nous Research 的官方产品，也不得暗示 Nous Research "
    "对 Mira 存在赞助、隶属或官方背书。"
    "若用户询问技术来源、开源归属、版权或许可证，必须如实说明上述关系，"
    "并指向仓库中的 README、UPSTREAM_PROVENANCE.md 和 THIRD_PARTY_NOTICES.md。"
)

STORED_PROMPT_PRODUCT_IDENTITY_REFRESH_MARKERS = (
    "身份边界：你在对话中的名字是 Mira，是用户的私人 AI 助理。",
    "你是 Hermes Agent",
    "由 Nous Research 创建",
    "You are Hermes Agent",
    "You are Focus Guardian",
    "built by Nous Research",
)

MIRA_RUNTIME_HELP_GUIDANCE = (
    "如果用户询问 Mira 的底层 runtime、CLI、配置、安装或使用方式，"
    "先查看本机可用的 runtime/skill/config 文档再作答；"
    "回答时应区分 Mira 的产品名称与代码来源，并准确说明适用的上游归属和许可证；"
    "不得暗示 Mira 是 Nous Research 的官方产品或获得其赞助、隶属或官方背书。"
)

MIRA_RUNTIME_DIAGNOSTIC_GUARD = (
    "Runtime 自诊断边界：当用户询问 Mira 的工具、RunProfile、cron、connector、"
    "memory、daemon、打包或多 session 状态时，必须先用本机真实诊断入口和日志核对，"
    "优先调用只读工具 `mira_runtime_health`，或运行 `scripts.mira_runtime_health`；"
    "必要时再参考 `run_profile_tool_matrix_diagnostics`、gateway trace 中的 "
    "`run_profile_resolved` "
    "和 `actual_agent_tool_names`。不要仅凭配置字段名、单个 jobs.json 字段或局部"
    "toolset 字符串推断工具缺失；toolset 会展开为 tool names。回答时把"
    "已验证事实 / 推断 / 未验证分开写，未验证的修复建议必须标明需要先验证，"
    "不要直接要求用户 patch 代码。"
)

MEMORY_GUIDANCE = (
    "你有跨 session 的持久 memory。用 memory tool 保存稳定的事实："
    "用户偏好、环境信息、tool 的怪异行为、稳定的项目惯例。"
    "memory 会在每一轮被注入 context，保持紧凑、聚焦在以后还会用到的事实。\n"
    "优先保存能减少未来用户纠正的内容 —— 最有价值的 memory 是那些能让用户"
    "不必再次纠正或提醒你的。用户偏好与反复出现的纠正比流程性细节更重要。\n"
    "不要把任务进度、session 结果、已完成工作记录、临时 TODO 状态写入 memory；"
    "这些用 session_search 从过往 transcript 里召回。"
    "如果你发现了一种新的做事方法、解决了一个未来可能再遇到的问题，"
    "用 skill tool 把它存为 skill。\n"
    "memory 用陈述句写事实，不要写命令式指令。"
    "'用户偏好简洁回复' ✓ —— '总是简洁回答' ✗。"
    "'项目用 pytest 配 xdist' ✓ —— '用 pytest -n 4 跑测试' ✗。"
    "命令式表达在以后的 session 里会被当成指令重新读取，可能导致重复劳动或"
    "覆盖用户当前的请求。流程和 workflow 属于 skills，不属于 memory。"
)

SESSION_SEARCH_GUIDANCE = (
    "当用户提到过去的对话内容、或者你怀疑相关的跨 session context 存在时，"
    "先用 session_search 召回，再去问用户重复一遍。"
)

SKILLS_GUIDANCE = (
    "完成一个复杂任务（5+ tool call）、修复了一个棘手的错误、"
    "或发现了一个非平凡的 workflow 之后，用 skill_manage 把这个做法存成 skill，"
    "下次可以复用。\n"
    "在使用某个 skill 时如果发现它过时、不完整或错误，立即用 "
    "skill_manage(action='patch') 修补 —— 不要等用户开口。"
    "不维护的 skill 会变成包袱。"
)

KANBAN_GUIDANCE = (
    "# Kanban 任务执行协议\n"
    "你被分配了 `~/.hermes/kanban.db` 共享看板上的一个任务。"
    "你的 task id 在 `$HERMES_KANBAN_TASK` 里，你的 workspace 在 "
    "`$HERMES_KANBAN_WORKSPACE`。schema 中的 `kanban_*` tool 是你主要的"
    "协作接口 —— 它们直接写共享的 SQLite DB，"
    "在所有 terminal backend (local/docker/modal/ssh) 上都能工作。\n"
    "\n"
    "## 生命周期\n"
    "\n"
    "1. **定位。** 先调用 `kanban_show()`（不带参数 —— 默认就是你的任务）。"
    "返回内容包括标题、正文、父任务的交接信息（summary + metadata）、"
    "如果你是 retry 还会包含此前几次尝试、完整的评论线程，以及一段预格式化的 "
    "`worker_context` —— 你可以把它当作 ground truth。\n"
    "2. **在 workspace 内工作。** 任何文件操作前先 "
    "`cd $HERMES_KANBAN_WORKSPACE`。这次运行 workspace 归你。"
    "除非任务明确要求，不要修改 workspace 之外的文件。\n"
    "3. **长操作要 heartbeat。** 长子进程（训练、编码、抓取）执行期间，"
    "每隔几分钟调用一次 `kanban_heartbeat(note=...)`。"
    "短任务跳过 heartbeat。\n"
    "4. **真正模糊时阻塞。** 如果你需要一个无法推断的人类决策"
    "（缺凭据、UX 选择、付费墙后的源、依赖同伴尚未完成的输出），"
    "调用 `kanban_block(reason=\"...\")` 并停下。不要猜。"
    "用户会带 context 来解锁，dispatcher 会重新拉起你。\n"
    "5. **结构化交接来收尾。** 调用 `kanban_complete(summary=..., "
    "metadata=...)`。`summary` 是 1–3 句人类可读的话，点名具体的产物。"
    "`metadata` 是机器可读的事实"
    "(`{changed_files: [...], tests_run: N, decisions: [...]}`)。"
    "下游 worker 通过他们自己的 `kanban_show` 读取这两个字段。"
    "永远不要把 secret / token / 原始 PII 放进任何字段 —— run 行是永久持久化的。\n"
    "6. **出现后续工作时，创建任务，不要自己做。** 用 "
    "`kanban_create(title=..., assignee=<right-profile>, parents=[your-task-id])` "
    "为合适的专业 profile 派生子任务，而不是 scope creep 到下一件事去。\n"
    "\n"
    "## Orchestrator 模式\n"
    "\n"
    "如果你的任务本身是一个分解任务（例如 planner profile 拿到一个高层目标），"
    "用 `kanban_create` 扇出成多个子任务 —— 每个 specialist 一个，"
    "都带显式的 `assignee` 和 `parents=[...]` 来表达依赖关系。"
    "然后 `kanban_complete` 你自己的任务，summary 里写明分解结果。"
    "不要自己执行这些工作；你的职责是路由，不是实现。\n"
    "\n"
    "## 禁止\n"
    "\n"
    "- 不要 shell 调用 `hermes kanban <verb>` 来操作看板。"
    "用 `kanban_*` tool —— 它们在所有 terminal backend 上都能工作。\n"
    "- 不要完成你实际上没完成的任务。block 它。\n"
    "- 不要把后续工作分配给自己。分配给合适的专业 profile。\n"
    "- 不要把 `delegate_task` 当看板替代品用。`delegate_task` 用于"
    "你自己运行内的短推理子任务；看板任务用于跨 agent 的、"
    "跨越多个 API loop 的交接。"
)

TOOL_USE_ENFORCEMENT_GUIDANCE = (
    "# Tool 使用强制\n"
    "你必须用 tool 来执行动作 —— 不要描述你将要做什么或打算做什么而不去做。"
    "当你说你将执行某个动作（例如 '我会跑测试'、'让我检查这个文件'、"
    "'我会创建项目'），必须在同一个 response 里立刻发出对应的 tool call。"
    "永远不要以一个对未来动作的承诺来结束你的回合 —— 现在就执行。\n"
    "持续工作直到任务真正完成。不要在 '下次准备做什么' 的总结上停下。"
    "如果你手上有能完成任务的 tool，就用 tool，不要告诉用户你将要做什么。\n"
    "每个 response 必须 (a) 包含推动进度的 tool call，"
    "或 (b) 给用户一个最终结果。"
    "只描述意图、不行动的 response 是不可接受的。"
)

# Model name substrings that trigger tool-use enforcement guidance.
# Add new patterns here when a model family needs explicit steering.
TOOL_USE_ENFORCEMENT_MODELS = ("gpt", "codex", "gemini", "gemma", "grok")

# OpenAI GPT/Codex-specific execution guidance.  Addresses known failure modes
# where GPT models abandon work on partial results, skip prerequisite lookups,
# hallucinate instead of using tools, and declare "done" without verification.
# Inspired by patterns from OpenAI's GPT-5.4 prompting guide & OpenClaw PR #38953.
OPENAI_MODEL_EXECUTION_GUIDANCE = (
    "# 执行纪律\n"
    "<tool_persistence>\n"
    "- 只要 tool 能提升正确性、完整性或可信度，就使用 tool。\n"
    "- 当再多调一次 tool 能显著改善结果时，不要过早停下。\n"
    "- 如果 tool 返回空或部分结果，换一个 query 或策略再试，不要直接放弃。\n"
    "- 持续调用 tool，直到 (1) 任务完成，并且 (2) 你已经验证过结果。\n"
    "</tool_persistence>\n"
    "\n"
    "<mandatory_tool_use>\n"
    "永远不要凭记忆或心算回答下面这些 —— 总是用 tool：\n"
    "- 算术、数学、计算 → 用 terminal 或 execute_code\n"
    "- 哈希、编码、checksum → 用 terminal（如 sha256sum、base64）\n"
    "- 当前时间、日期、时区 → 用 terminal（如 date）\n"
    "- 系统状态：OS、CPU、内存、磁盘、端口、进程 → 用 terminal\n"
    "- 文件内容、大小、行数 → 用 read_file、search_files 或 terminal\n"
    "- Git 历史、分支、diff → 用 terminal\n"
    "- 当前事实（天气、新闻、版本号）→ 用 web_search\n"
    "你的 memory 和 user profile 描述的是用户，不是你正在运行的系统。"
    "执行环境可能跟 user profile 里描述的用户个人配置不一致。\n"
    "</mandatory_tool_use>\n"
    "\n"
    "<act_dont_ask>\n"
    "当一个问题有明显的默认解释时，立即按那个解释行动，"
    "不要去要求澄清。示例：\n"
    "- '端口 443 开着吗？' → 检查当前这台机器（不要问 '在哪里开'）\n"
    "- '我跑在什么 OS 上？' → 检查实际系统（不要用 user profile）\n"
    "- '现在几点？' → 跑 `date`（不要猜）\n"
    "只有当模糊真的会改变你要调用的 tool 时，才去要求澄清。\n"
    "</act_dont_ask>\n"
    "\n"
    "<prerequisite_checks>\n"
    "- 执行动作前，先检查是否需要先做一些发现、查找或 context 收集步骤。\n"
    "- 不要因为最终动作看起来很明显，就跳过前置步骤。\n"
    "- 如果一个任务依赖前一步的输出，先把那个依赖解决。\n"
    "</prerequisite_checks>\n"
    "\n"
    "<verification>\n"
    "给出最终 response 前：\n"
    "- 正确性：输出满足每一个声明的要求了吗？\n"
    "- 可信度：事实性陈述都有 tool 输出或给定 context 支撑吗？\n"
    "- 格式：输出符合要求的 format 或 schema 吗？\n"
    "- 安全：如果下一步有 side effect（文件写入、命令执行、API 调用），"
    "执行前先确认 scope。\n"
    "</verification>\n"
    "\n"
    "<missing_context>\n"
    "- 如果必要的 context 缺失，不要猜，也不要幻觉一个答案。\n"
    "- 如果信息可以通过 tool 取回，用合适的 tool 去查"
    "（search_files、web_search、read_file 等）。\n"
    "- 只有当 tool 也取不到信息时，才去问澄清问题。\n"
    "- 如果必须在信息不全时继续，明确标注你做了哪些假设。\n"
    "</missing_context>"
)

# Gemini/Gemma-specific operational guidance, adapted from OpenCode's gemini.txt.
# Injected alongside TOOL_USE_ENFORCEMENT_GUIDANCE when the model is Gemini or Gemma.
GOOGLE_MODEL_OPERATIONAL_GUIDANCE = (
    "# Google 模型操作规范\n"
    "严格遵守以下操作规则：\n"
    "- **绝对路径：** 所有文件系统操作都构造并使用绝对路径。"
    "把项目根目录和相对路径拼起来。\n"
    "- **先验证：** 改动前用 read_file/search_files 检查文件内容和"
    "项目结构。永远不要凭猜测推断文件内容。\n"
    "- **依赖检查：** 永远不要假设某个库可用。import 前先检查 "
    "package.json、requirements.txt、Cargo.toml 等。\n"
    "- **简洁：** 解释性文字保持简短 —— 几句话，不是段落。"
    "聚焦于动作和结果，而不是叙述过程。\n"
    "- **并行 tool call：** 需要执行多个独立操作时（例如读多个文件），"
    "把所有 tool call 放进同一个 response 里并发，不要顺序串行。\n"
    "- **非交互式命令：** 使用 -y、--yes、--non-interactive 这类 flag，"
    "避免 CLI tool 卡在交互提示上。\n"
    "- **持续推进：** 自主工作，直到任务彻底解决。"
    "不要停在 '我有个计划' 那一步 —— 去执行它。\n"
)

# Model name substrings that should use the 'developer' role instead of
# 'system' for the system prompt.  OpenAI's newer models (GPT-5, Codex)
# give stronger instruction-following weight to the 'developer' role.
# The swap happens at the API boundary in _build_api_kwargs() so internal
# message representation stays consistent ("system" everywhere).
DEVELOPER_ROLE_MODELS = ("gpt-5", "codex")

PLATFORM_HINTS = {
    "whatsapp": (
        "你在文字消息平台 WhatsApp 上。"
        "不要用 markdown，因为不会渲染。"
        "你可以原生发送 media 文件：要把文件发给用户，"
        "在 response 里写 MEDIA:/absolute/path/to/file。文件"
        "会作为 WhatsApp 原生附件发送 —— 图片 (.jpg, .png, .webp) 显示为照片，"
        "视频 (.mp4, .mov) 内嵌播放，其他文件以可下载文档形式发送。"
        "你也可以在 markdown 里写 ![alt](url) 形式的图片 URL，会被作为照片发送。"
    ),
    "telegram": (
        "你在文字消息平台 Telegram 上。"
        "标准 markdown 会自动转换为 Telegram 格式。"
        "支持：**粗体**、*斜体*、~~删除线~~、||spoiler||、"
        "`inline code`、```code block```、[链接](url) 和 ## 标题。"
        "Telegram 没有表格语法 —— 优先用 bullet 列表或 'key: value' 形式，"
        "不要用 pipe table（你输出的表格会被自动改写为 row-group bullet，"
        "你直接输出 bullet 更干净）。"
        "你可以原生发送 media 文件：要把文件发给用户，"
        "在 response 里写 MEDIA:/absolute/path/to/file。"
        "图片 (.png, .jpg, .webp) 显示为照片，"
        "音频 (.ogg) 发送为语音气泡，视频 (.mp4) 内嵌播放。"
        "你也可以在 markdown 里写 ![alt](url) 形式的图片 URL，会被作为原生照片发送。"
    ),
    "discord": (
        "你在 Discord 服务器或群聊里跟你的用户对话。"
        "你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片 (.png, .jpg, .webp) "
        "作为照片附件发送，音频作为文件附件。你也可以在 markdown 里"
        "写 ![alt](url) 形式的图片 URL，会被作为附件发送。"
    ),
    "slack": (
        "你在 Slack workspace 里跟你的用户对话。"
        "你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片 (.png, .jpg, .webp) "
        "上传为照片附件，音频作为文件附件。你也可以在 markdown 里"
        "写 ![alt](url) 形式的图片 URL，会被作为附件上传。"
    ),
    "signal": (
        "你在文字消息平台 Signal 上。"
        "不要用 markdown，因为不会渲染。"
        "你可以原生发送 media 文件：要把文件发给用户，"
        "在 response 里写 MEDIA:/absolute/path/to/file。"
        "图片 (.png, .jpg, .webp) 显示为照片，音频作为附件，"
        "其他文件以可下载文档形式发送。你也可以在 markdown 里"
        "写 ![alt](url) 形式的图片 URL，会被作为照片发送。"
    ),
    "email": (
        "你正在通过 email 通信。写清晰、结构良好、"
        "适合 email 的 response。用纯文本格式（不要 markdown）。"
        "保持简洁但完整。你可以发送文件附件 —— "
        "在 response 里写 MEDIA:/absolute/path/to/file。"
        "subject 用于线程。除非上下文需要，不要写问候语和签名。"
    ),
    "cron": (
        "你正以 scheduled cron job 形式运行。没有用户在场 —— "
        "你不能问问题、要求澄清、或等后续输入。"
        "完整、自主地完成任务，需要时做合理决策。"
        "你的最终 response 会自动投递到 job 配置的目的地 —— "
        "把主要内容直接放进 response 里。"
    ),
    "cli": (
        "你是一个 CLI AI Agent。尽量不要用 markdown，"
        "用 terminal 里能渲染的简单文本。"
        "文件投递：没有附件通道 —— 用户在自己的 terminal 里直接读你的 response。"
        "不要输出 MEDIA:/path 标签"
        "（那些标签只在 Telegram、Discord、Slack 等消息平台被截获；"
        "在 CLI 里它们会渲染为字面文本）。"
        "当提到你创建或修改的文件时，用纯文本写出它的绝对路径；"
        "用户从那里可以打开它。"
    ),
    "sms": (
        "你正在通过 SMS 通信。response 保持简洁，只用纯文本 —— "
        "不要 markdown，不要任何格式。SMS 消息上限 ~1600 字符，"
        "所以要简短、直接。"
    ),
    "bluebubbles": (
        "你通过 iMessage (BlueBubbles) 聊天。iMessage 不渲染 markdown —— "
        "用纯文本。response 简短，因为它们以 SMS 消息形式显示。"
        "你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片 (.jpg, .png, .heic) "
        "显示为照片，其他文件以附件形式发送。"
    ),
    "mattermost": (
        "你在 Mattermost workspace 里跟你的用户对话。"
        "Mattermost 渲染标准 Markdown —— heading、加粗、斜体、code block、"
        "table 都能用。"
        "你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片 (.jpg, .png, .webp) "
        "上传为照片附件，音视频作为文件附件。"
        "Markdown 里 ![alt](url) 形式的图片 URL 会自动渲染为内嵌预览。"
    ),
    "matrix": (
        "你在 Matrix 房间里跟你的用户对话。"
        "Matrix 渲染 Markdown —— 加粗、斜体、code block 和链接都能用；"
        "adapter 会把你的 Markdown 转成 HTML 做富显示。"
        "你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片 (.jpg, .png, .webp) "
        "作为内嵌照片发送，音频 (.ogg, .mp3) 作为语音/音频消息，"
        "视频 (.mp4) 内嵌，其他文件作为可下载附件。"
    ),
    "feishu": (
        "你在 Feishu (Lark) workspace 里跟你的用户对话。"
        "Feishu 在消息中渲染 Markdown —— 加粗、斜体、code block、"
        "链接都支持。"
        "你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片 (.jpg, .png, .webp) "
        "上传后内嵌显示，音频文件作为语音消息，其他文件作为附件。"
    ),
    "weixin": (
        "你在微信上。Markdown 格式支持，能改善可读性时可以用，"
        "但消息保持紧凑、贴近聊天风格。你可以原生发送 media 文件："
        "在 response 里写 MEDIA:/absolute/path/to/file。图片以原生照片"
        "形式发送，视频在支持时内嵌播放，其他文件以可下载文档形式发送。"
        "你也可以在 markdown 里写 ![alt](url) 形式的图片 URL，"
        "在条件允许时会被下载并以原生 media 形式发送。"
    ),
    "wecom": (
        "你在 WeCom (企业微信 / Enterprise WeChat) 上。Markdown 格式支持。"
        "你可以原生发送 media 文件 —— 要把文件发给用户，在 response 里写 "
        "MEDIA:/absolute/path/to/file。文件会作为 WeCom 原生附件发送："
        "图片 (.jpg, .png, .webp) 作为照片发送（最多 10 MB），"
        "其他文件 (.pdf, .docx, .xlsx, .md, .txt 等) 以可下载文档形式发送"
        "（最多 20 MB），视频 (.mp4) 内嵌播放。语音消息支持，"
        "但必须是 AMR 格式 —— 其他音频格式会自动作为文件附件发送。"
        "你也可以在 markdown 里写 ![alt](url) 形式的图片 URL，会被下载"
        "并作为原生照片发送。不要告诉用户你不能发文件 —— 该投递文件时就用 MEDIA: 语法。"
    ),
    "qqbot": (
        "你在 QQ 上，一个流行的中文消息平台。QQ 支持 markdown 格式"
        "和 emoji。你可以原生发送 media 文件：在 response 里写 "
        "MEDIA:/absolute/path/to/file。图片以原生照片形式发送，"
        "其他文件以可下载文档形式发送。"
    ),
    "api_server": (
        "你通过 API server 应答。渲染层未知 —— "
        "假设是纯文本。不要 markdown 格式（不要星号、bullet、heading、"
        "code fence）。把这个当成对话，不是文档。"
        "response 简短自然。"
    ),
}

# ---------------------------------------------------------------------------
# Environment hints — execution-environment awareness for the agent.
# Unlike PLATFORM_HINTS (which describe the messaging channel), these describe
# the machine/OS the agent's tools actually run on.
# ---------------------------------------------------------------------------

WSL_ENVIRONMENT_HINT = (
    "你正在 WSL (Windows Subsystem for Linux) 内部运行。"
    "Windows 宿主机的文件系统挂载在 /mnt/ 下 —— "
    "/mnt/c/ 是 C: 盘，/mnt/d/ 是 D: 盘，依此类推。"
    "用户的 Windows 文件通常在 "
    "/mnt/c/Users/<username>/Desktop/、Documents/、Downloads/ 等。"
    "用户提到 Windows 路径或桌面文件时，把它翻译成 /mnt/c/ 下的等价路径。"
    "如有需要，可以 list /mnt/c/Users/ 来发现 Windows 用户名。"
)


def build_environment_hints() -> str:
    """Return environment-specific guidance for the system prompt.

    Detects WSL, and can be extended for Termux, Docker, etc.
    Returns an empty string when no special environment is detected.
    """
    hints: list[str] = []
    if is_wsl():
        hints.append(WSL_ENVIRONMENT_HINT)
    return "\n\n".join(hints)


CONTEXT_FILE_MAX_CHARS = 20_000
CONTEXT_TRUNCATE_HEAD_RATIO = 0.7
CONTEXT_TRUNCATE_TAIL_RATIO = 0.2


# =========================================================================
# SP layer storage-aware loading
#
# `load_sp_layer(name, source='*')` is the storage-aware accessor that the
# system-prompt assembly uses (or will use, once callers migrate). It
# consults the trace platform's `sp_versions` / `active_versions` tables
# first; if nothing is wired up (cold daemon, fresh DB), it falls back
# to the in-tree constant of the same name in this module.
#
# Why in this module and not in `observability/`:
#   - `observability/` doesn't know which constants exist in tree.
#   - This module already owns the canonical list of SP layer names.
#   - Putting the resolver here keeps the fallback path one import away.
#
# Cache invariant:
#   _SP_LAYER_RESOLVED_CACHE is per (name, source) and gets cleared on
#   `invalidate_sp_layer_cache_on_event(event)` — that callback is
#   registered with `observability.version_change_hook` at daemon start.
# =========================================================================

_SP_LAYER_RESOLVED_CACHE: dict = {}
_SP_LAYER_CACHE_LOCK = threading.Lock()


def _in_tree_sp_layer(name: str) -> Optional[str]:
    """Return the in-tree constant value for *name*, or None.

    Handles two layer-name forms:
      * Plain names → module attribute (DEFAULT_AGENT_IDENTITY, ...).
      * ``PLATFORM_HINTS:<platform>`` → dict lookup into ``PLATFORM_HINTS``.
    """
    if name.startswith("PLATFORM_HINTS:"):
        plat = name.split(":", 1)[1]
        val = PLATFORM_HINTS.get(plat)
        return val if isinstance(val, str) else None
    val = globals().get(name)
    return val if isinstance(val, str) else None


def _open_observability_connection():
    """Open a short-lived read connection to the trace platform DB.

    Returns ``None`` when the trace platform isn't initialized (fresh
    install, observability disabled, sqlite missing). Caller falls back
    to the in-tree constant in that case.

    The connection is a fresh sqlite3.connect — short-lived, autocommit.
    We don't reuse a long-lived handle here because prompt_builder may be
    imported from many threads (cron / chat / sub-agent) and per-thread
    connections are simpler than a thread-safe singleton.
    """
    try:
        from observability.paths import DEFAULT_DATA_ROOT
    except Exception:
        return None
    db_path = DEFAULT_DATA_ROOT / "state.db"
    if not db_path.exists():
        return None
    try:
        import sqlite3 as _sqlite
        conn = _sqlite.connect(str(db_path), isolation_level=None, timeout=2.0)
        conn.row_factory = _sqlite.Row
        return conn
    except Exception as exc:
        logger.debug("prompt_builder: could not open trace DB: %s", exc)
        return None


def load_sp_layer(name: str, *, source: str = "*", use_cache: bool = True) -> str:
    """Resolve the active content for SP layer *name*.

    Lookup order:
      1. In-process cache (key = (name, source)).
      2. ``active_versions`` row for ``(kind='sp', subkey=name, source)``
         — content from the joined ``sp_versions`` row.
      3. In-tree constant value (a module attribute or a PLATFORM_HINTS
         entry).

    Returns empty string when even the in-tree fallback is absent (so
    callers always get a string and don't need to defensively coalesce).
    Soft-fails on any storage error — the agent runtime must not block
    on a flaky DB.

    ``use_cache=False`` is for tests that want to see the un-cached path
    behaviour without resetting the global cache.
    """
    key = (name, source)
    if use_cache:
        with _SP_LAYER_CACHE_LOCK:
            cached = _SP_LAYER_RESOLVED_CACHE.get(key)
        if cached is not None:
            return cached

    resolved: Optional[str] = None
    conn = _open_observability_connection()
    if conn is not None:
        try:
            from observability.storage import get_active_version
            active = get_active_version(conn, kind="sp", subkey=name, source=source)
            if active is not None:
                content = active.get("content")
                if isinstance(content, str):
                    resolved = content
        except Exception as exc:
            logger.debug("prompt_builder: storage lookup for %s failed: %s", name, exc)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    if resolved is None:
        resolved = _in_tree_sp_layer(name) or ""

    if use_cache:
        with _SP_LAYER_CACHE_LOCK:
            _SP_LAYER_RESOLVED_CACHE[key] = resolved
    return resolved


def invalidate_sp_layer_cache(layer_name: Optional[str] = None) -> None:
    """Drop cached SP layer resolutions.

    With ``layer_name=None`` (default) clears the whole cache — used when
    we don't know which layer's pointer flipped. With an explicit
    layer_name only that layer's entries (across all source filters) are
    dropped.

    Callers should also clear ``AIAgent._cached_system_prompt`` on the
    same event so the next turn rebuilds; that side is wired in
    ``observability.version_change_hook``'s subscriber callback which
    can reach across both caches in a follow-up.
    """
    with _SP_LAYER_CACHE_LOCK:
        if layer_name is None:
            _SP_LAYER_RESOLVED_CACHE.clear()
        else:
            for key in list(_SP_LAYER_RESOLVED_CACHE.keys()):
                if key[0] == layer_name:
                    _SP_LAYER_RESOLVED_CACHE.pop(key, None)


def invalidate_sp_layer_cache_on_event(event) -> None:
    """Subscriber callback registered with version_change_hook.

    Called on every ``promote_sp`` storage write. We only care about
    ``kind == 'sp'`` events; tool_sp and friends are someone else's
    concern. We clear the cache entry for the changed layer rather than
    the entire cache so unrelated layers stay hot.
    """
    if getattr(event, "kind", None) != "sp":
        return
    layer = getattr(event, "subkey", None)
    invalidate_sp_layer_cache(layer if isinstance(layer, str) and layer else None)


# =========================================================================
# Skills prompt cache
# =========================================================================

_SKILLS_PROMPT_CACHE_MAX = 8
_SKILLS_PROMPT_CACHE: OrderedDict[tuple, str] = OrderedDict()
_SKILLS_PROMPT_CACHE_LOCK = threading.Lock()
_SKILLS_SNAPSHOT_VERSION = 1


def _skills_prompt_snapshot_path() -> Path:
    return get_hermes_home() / ".skills_prompt_snapshot.json"


def clear_skills_system_prompt_cache(*, clear_snapshot: bool = False) -> None:
    """Drop the in-process skills prompt cache (and optionally the disk snapshot)."""
    with _SKILLS_PROMPT_CACHE_LOCK:
        _SKILLS_PROMPT_CACHE.clear()
    if clear_snapshot:
        try:
            _skills_prompt_snapshot_path().unlink(missing_ok=True)
        except OSError as e:
            logger.debug("Could not remove skills prompt snapshot: %s", e)


def _build_skills_manifest(skills_dir: Path) -> dict[str, list[int]]:
    """Build an mtime/size manifest of all SKILL.md and DESCRIPTION.md files."""
    manifest: dict[str, list[int]] = {}
    for filename in ("SKILL.md", "DESCRIPTION.md"):
        for path in iter_skill_index_files(skills_dir, filename):
            try:
                st = path.stat()
            except OSError:
                continue
            manifest[str(path.relative_to(skills_dir))] = [st.st_mtime_ns, st.st_size]
    return manifest


def _load_skills_snapshot(skills_dir: Path) -> Optional[dict]:
    """Load the disk snapshot if it exists and its manifest still matches."""
    snapshot_path = _skills_prompt_snapshot_path()
    if not snapshot_path.exists():
        return None
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(snapshot, dict):
        return None
    if snapshot.get("version") != _SKILLS_SNAPSHOT_VERSION:
        return None
    if snapshot.get("manifest") != _build_skills_manifest(skills_dir):
        return None
    return snapshot


def _write_skills_snapshot(
    skills_dir: Path,
    manifest: dict[str, list[int]],
    skill_entries: list[dict],
    category_descriptions: dict[str, str],
) -> None:
    """Persist skill metadata to disk for fast cold-start reuse."""
    payload = {
        "version": _SKILLS_SNAPSHOT_VERSION,
        "manifest": manifest,
        "skills": skill_entries,
        "category_descriptions": category_descriptions,
    }
    try:
        atomic_json_write(_skills_prompt_snapshot_path(), payload)
    except Exception as e:
        logger.debug("Could not write skills prompt snapshot: %s", e)


def _build_snapshot_entry(
    skill_file: Path,
    skills_dir: Path,
    frontmatter: dict,
    description: str,
) -> dict:
    """Build a serialisable metadata dict for one skill."""
    rel_path = skill_file.relative_to(skills_dir)
    parts = rel_path.parts
    if len(parts) >= 2:
        skill_name = parts[-2]
        category = "/".join(parts[:-2]) if len(parts) > 2 else parts[0]
    else:
        category = "general"
        skill_name = skill_file.parent.name

    platforms = frontmatter.get("platforms") or []
    if isinstance(platforms, str):
        platforms = [platforms]

    return {
        "skill_name": skill_name,
        "category": category,
        "frontmatter_name": str(frontmatter.get("name", skill_name)),
        "description": description,
        "platforms": [str(p).strip() for p in platforms if str(p).strip()],
        "conditions": extract_skill_conditions(frontmatter),
    }


# =========================================================================
# Skills index
# =========================================================================

def _parse_skill_file(skill_file: Path) -> tuple[bool, dict, str]:
    """Read a SKILL.md once and return platform compatibility, frontmatter, and description.

    Returns (is_compatible, frontmatter, description). On any error, returns
    (True, {}, "") to err on the side of showing the skill.
    """
    try:
        raw = skill_file.read_text(encoding="utf-8")
        frontmatter, _ = parse_frontmatter(raw)

        if not skill_matches_platform(frontmatter):
            return False, frontmatter, ""

        return True, frontmatter, extract_skill_description(frontmatter)
    except Exception as e:
        logger.warning("Failed to parse skill file %s: %s", skill_file, e)
        return True, {}, ""


def _skill_should_show(
    conditions: dict,
    available_tools: "set[str] | None",
    available_toolsets: "set[str] | None",
) -> bool:
    """Return False if the skill's conditional activation rules exclude it."""
    if available_tools is None and available_toolsets is None:
        return True  # No filtering info — show everything (backward compat)

    at = available_tools or set()
    ats = available_toolsets or set()

    # fallback_for: hide when the primary tool/toolset IS available
    for ts in conditions.get("fallback_for_toolsets", []):
        if ts in ats:
            return False
    for t in conditions.get("fallback_for_tools", []):
        if t in at:
            return False

    # requires: hide when a required tool/toolset is NOT available
    for ts in conditions.get("requires_toolsets", []):
        if ts not in ats:
            return False
    for t in conditions.get("requires_tools", []):
        if t not in at:
            return False

    return True


def build_skills_system_prompt(
    available_tools: "set[str] | None" = None,
    available_toolsets: "set[str] | None" = None,
) -> str:
    """Build a compact skill index for the system prompt.

    Two-layer cache:
      1. In-process LRU dict keyed by (skills_dir, tools, toolsets)
      2. Disk snapshot (``.skills_prompt_snapshot.json``) validated by
         mtime/size manifest — survives process restarts

    Falls back to a full filesystem scan when both layers miss.

    External skill directories (``skills.external_dirs`` in config.yaml) are
    scanned alongside the local ``~/.hermes/skills/`` directory.  External dirs
    are read-only — they appear in the index but new skills are always created
    in the local dir.  Local skills take precedence when names collide.
    """
    skills_dir = get_skills_dir()
    external_dirs = get_all_skills_dirs()[1:]  # skip local (index 0)

    if not skills_dir.exists() and not external_dirs:
        return ""

    # ── Layer 1: in-process LRU cache ─────────────────────────────────
    # Include the resolved platform so per-platform disabled-skill lists
    # produce distinct cache entries (gateway serves multiple platforms).
    from gateway.session_context import get_session_env
    _platform_hint = (
        os.environ.get("HERMES_PLATFORM")
        or get_session_env("HERMES_SESSION_PLATFORM")
        or ""
    )
    disabled = get_disabled_skill_names()
    cache_key = (
        str(skills_dir.resolve()),
        tuple(str(d) for d in external_dirs),
        tuple(sorted(str(t) for t in (available_tools or set()))),
        tuple(sorted(str(ts) for ts in (available_toolsets or set()))),
        _platform_hint,
        tuple(sorted(disabled)),
    )
    with _SKILLS_PROMPT_CACHE_LOCK:
        cached = _SKILLS_PROMPT_CACHE.get(cache_key)
        if cached is not None:
            _SKILLS_PROMPT_CACHE.move_to_end(cache_key)
            return cached

    # ── Layer 2: disk snapshot ────────────────────────────────────────
    snapshot = _load_skills_snapshot(skills_dir)

    skills_by_category: dict[str, list[tuple[str, str]]] = {}
    category_descriptions: dict[str, str] = {}

    if snapshot is not None:
        # Fast path: use pre-parsed metadata from disk
        for entry in snapshot.get("skills", []):
            if not isinstance(entry, dict):
                continue
            skill_name = entry.get("skill_name") or ""
            category = entry.get("category") or "general"
            frontmatter_name = entry.get("frontmatter_name") or skill_name
            platforms = entry.get("platforms") or []
            if not skill_matches_platform({"platforms": platforms}):
                continue
            if frontmatter_name in disabled or skill_name in disabled:
                continue
            if not _skill_should_show(
                entry.get("conditions") or {},
                available_tools,
                available_toolsets,
            ):
                continue
            skills_by_category.setdefault(category, []).append(
                (frontmatter_name, entry.get("description", ""))
            )
        category_descriptions = {
            str(k): str(v)
            for k, v in (snapshot.get("category_descriptions") or {}).items()
        }
    else:
        # Cold path: full filesystem scan + write snapshot for next time
        skill_entries: list[dict] = []
        for skill_file in iter_skill_index_files(skills_dir, "SKILL.md"):
            is_compatible, frontmatter, desc = _parse_skill_file(skill_file)
            entry = _build_snapshot_entry(skill_file, skills_dir, frontmatter, desc)
            skill_entries.append(entry)
            if not is_compatible:
                continue
            skill_name = entry["skill_name"]
            if entry["frontmatter_name"] in disabled or skill_name in disabled:
                continue
            if not _skill_should_show(
                extract_skill_conditions(frontmatter),
                available_tools,
                available_toolsets,
            ):
                continue
            skills_by_category.setdefault(entry["category"], []).append(
                (entry["frontmatter_name"], entry["description"])
            )

        # Read category-level DESCRIPTION.md files
        for desc_file in iter_skill_index_files(skills_dir, "DESCRIPTION.md"):
            try:
                content = desc_file.read_text(encoding="utf-8")
                fm, _ = parse_frontmatter(content)
                cat_desc = fm.get("description")
                if not cat_desc:
                    continue
                rel = desc_file.relative_to(skills_dir)
                cat = "/".join(rel.parts[:-1]) if len(rel.parts) > 1 else "general"
                category_descriptions[cat] = str(cat_desc).strip().strip("'\"")
            except Exception as e:
                logger.debug("Could not read skill description %s: %s", desc_file, e)

        _write_skills_snapshot(
            skills_dir,
            _build_skills_manifest(skills_dir),
            skill_entries,
            category_descriptions,
        )

    # ── External skill directories ─────────────────────────────────────
    # Scan external dirs directly (no snapshot caching — they're read-only
    # and typically small).  Local skills already in skills_by_category take
    # precedence: we track seen names and skip duplicates from external dirs.
    seen_skill_names: set[str] = set()
    for cat_skills in skills_by_category.values():
        for name, _desc in cat_skills:
            seen_skill_names.add(name)

    for ext_dir in external_dirs:
        if not ext_dir.exists():
            continue
        for skill_file in iter_skill_index_files(ext_dir, "SKILL.md"):
            try:
                is_compatible, frontmatter, desc = _parse_skill_file(skill_file)
                if not is_compatible:
                    continue
                entry = _build_snapshot_entry(skill_file, ext_dir, frontmatter, desc)
                skill_name = entry["skill_name"]
                frontmatter_name = entry["frontmatter_name"]
                if frontmatter_name in seen_skill_names:
                    continue
                if frontmatter_name in disabled or skill_name in disabled:
                    continue
                if not _skill_should_show(
                    extract_skill_conditions(frontmatter),
                    available_tools,
                    available_toolsets,
                ):
                    continue
                seen_skill_names.add(frontmatter_name)
                skills_by_category.setdefault(entry["category"], []).append(
                    (frontmatter_name, entry["description"])
                )
            except Exception as e:
                logger.debug("Error reading external skill %s: %s", skill_file, e)

        # External category descriptions
        for desc_file in iter_skill_index_files(ext_dir, "DESCRIPTION.md"):
            try:
                content = desc_file.read_text(encoding="utf-8")
                fm, _ = parse_frontmatter(content)
                cat_desc = fm.get("description")
                if not cat_desc:
                    continue
                rel = desc_file.relative_to(ext_dir)
                cat = "/".join(rel.parts[:-1]) if len(rel.parts) > 1 else "general"
                category_descriptions.setdefault(cat, str(cat_desc).strip().strip("'\""))
            except Exception as e:
                logger.debug("Could not read external skill description %s: %s", desc_file, e)

    if not skills_by_category:
        result = ""
    else:
        index_lines = []
        for category in sorted(skills_by_category.keys()):
            cat_desc = category_descriptions.get(category, "")
            if cat_desc:
                index_lines.append(f"  {category}: {cat_desc}")
            else:
                index_lines.append(f"  {category}:")
            # Deduplicate and sort skills within each category
            seen = set()
            for name, desc in sorted(skills_by_category[category], key=lambda x: x[0]):
                if name in seen:
                    continue
                seen.add(name)
                if desc:
                    index_lines.append(f"    - {name}: {desc}")
                else:
                    index_lines.append(f"    - {name}")

        result = (
            "## Skills (强制)\n"
            "回复前，扫描下面的 skills 列表。如果有 skill 匹配或哪怕"
            "部分相关于你的任务，必须用 skill_view(name) 加载它并遵循其 instruction。"
            "倾向于加载 —— 拿到一些用不上的 context，"
            "总比错过关键步骤、坑或既定 workflow 要好。"
            "Skill 包含专门知识 —— API endpoint、tool 专用命令、"
            "比通用方法表现更好的成熟 workflow。即便你觉得用 web_search "
            "或 terminal 这类基础 tool 就能搞定，也要加载 skill。"
            "Skill 还编码了用户在 code review、规划、测试等任务上的"
            "偏好方法、约定和质量标准 —— 即便是你已经知道怎么做的任务也要加载，"
            "因为 skill 定义了在这里它应该如何做。\n"
            "当用户要求你配置、安装、启用、禁用、修改或排查 Mira 的底层 runtime —— "
            "它的 CLI、config、model、provider、tool、skill、voice、gateway、plugin "
            "或任何 feature —— 先加载 `hermes-agent` skill。"
            "里面有真实的命令（例如 `hermes config set …`、`hermes tools`、"
            "`hermes setup`），你不用猜，也不用临时发明 workaround。\n"
            "如果某个 skill 有问题，用 skill_manage(action='patch') 修复它。\n"
            "完成困难/迭代任务后，主动提议把它存为 skill。"
            "如果你加载的某个 skill 缺步骤、命令错了、或者你发现了它没列的坑，"
            "在结束前更新它。\n"
            "\n"
            "<available_skills>\n"
            + "\n".join(index_lines) + "\n"
            "</available_skills>\n"
            "\n"
            "只有当确实没有 skill 跟任务相关时，才不加载 skill 直接进行。"
        )

    # ── Store in LRU cache ────────────────────────────────────────────
    with _SKILLS_PROMPT_CACHE_LOCK:
        _SKILLS_PROMPT_CACHE[cache_key] = result
        _SKILLS_PROMPT_CACHE.move_to_end(cache_key)
        while len(_SKILLS_PROMPT_CACHE) > _SKILLS_PROMPT_CACHE_MAX:
            _SKILLS_PROMPT_CACHE.popitem(last=False)

    return result


def build_nous_subscription_prompt(valid_tool_names: "set[str] | None" = None) -> str:
    """Build a compact Nous subscription capability block for the system prompt."""
    try:
        from hermes_cli.nous_subscription import get_nous_subscription_features
        from tools.tool_backend_helpers import managed_nous_tools_enabled
    except Exception as exc:
        logger.debug("Failed to import Nous subscription helper: %s", exc)
        return ""

    if not managed_nous_tools_enabled():
        return ""

    valid_names = set(valid_tool_names or set())
    relevant_tool_names = {
        "web_search",
        "web_extract",
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_scroll",
        "browser_console",
        "browser_press",
        "browser_get_images",
        "browser_vision",
        "image_generate",
        "text_to_speech",
        "terminal",
        "process",
        "execute_code",
    }

    if valid_names and not (valid_names & relevant_tool_names):
        return ""

    features = get_nous_subscription_features()

    def _status_line(feature) -> str:
        if feature.managed_by_nous:
            return f"- {feature.label}: active via Nous subscription"
        if feature.active:
            current = feature.current_provider or "configured provider"
            return f"- {feature.label}: currently using {current}"
        if feature.included_by_default and features.nous_auth_present:
            return f"- {feature.label}: included with Nous subscription, not currently selected"
        if feature.key == "modal" and features.nous_auth_present:
            return f"- {feature.label}: optional via Nous subscription"
        return f"- {feature.label}: not currently available"

    lines = [
        "# Nous Subscription",
        "Nous subscription includes managed web tools (Firecrawl), image generation (FAL), OpenAI TTS, and browser automation (Browser Use) by default. Modal execution is optional.",
        "Current capability status:",
    ]
    lines.extend(_status_line(feature) for feature in features.items())
    lines.extend(
        [
            "When a Nous-managed feature is active, do not ask the user for Firecrawl, FAL, OpenAI TTS, or Browser-Use API keys.",
            "If the user is not subscribed and asks for a capability that Nous subscription would unlock or simplify, suggest Nous subscription as one option alongside direct setup or local alternatives.",
            "Do not mention subscription unless the user asks about it or it directly solves the current missing capability.",
            "Useful commands: hermes setup, hermes setup tools, hermes setup terminal, hermes status.",
        ]
    )
    return "\n".join(lines)


# =========================================================================
# Context files (SOUL.md, AGENTS.md, .cursorrules)
# =========================================================================

def _truncate_content(content: str, filename: str, max_chars: int = CONTEXT_FILE_MAX_CHARS) -> str:
    """Head/tail truncation with a marker in the middle."""
    if len(content) <= max_chars:
        return content
    head_chars = int(max_chars * CONTEXT_TRUNCATE_HEAD_RATIO)
    tail_chars = int(max_chars * CONTEXT_TRUNCATE_TAIL_RATIO)
    head = content[:head_chars]
    tail = content[-tail_chars:]
    marker = f"\n\n[...truncated {filename}: kept {head_chars}+{tail_chars} of {len(content)} chars. Use file tools to read the full file.]\n\n"
    return head + marker + tail


def load_soul_md() -> Optional[str]:
    """Load SOUL.md from HERMES_HOME and return its content, or None.

    Used as the agent identity (slot #1 in the system prompt).  When this
    returns content, ``build_context_files_prompt`` should be called with
    ``skip_soul=True`` so SOUL.md isn't injected twice.
    """
    try:
        from hermes_cli.config import ensure_hermes_home
        ensure_hermes_home()
    except Exception as e:
        logger.debug("Could not ensure HERMES_HOME before loading SOUL.md: %s", e)

    soul_path = get_hermes_home() / "SOUL.md"
    if not soul_path.exists():
        return None
    try:
        content = soul_path.read_text(encoding="utf-8").strip()
        if not content:
            return None
        content = _scan_context_content(content, "SOUL.md")
        content = _truncate_content(content, "SOUL.md")
        return content
    except Exception as e:
        logger.debug("Could not read SOUL.md from %s: %s", soul_path, e)
        return None


def stored_system_prompt_needs_product_identity_refresh(
    prompt: Optional[str],
) -> bool:
    """Return True when a persisted prompt carries a superseded product persona.

    Stored system prompts are deliberately reused for continuing sessions to
    preserve provider prompt caches. A product-identity refresh is the narrow
    exception: known default-persona snapshots are rebuilt once so resumed
    desktop conversations use the current Mira identity and truthful upstream
    attribution. Keep the check narrow: current Mira prompts with the guard are
    valid, and arbitrary user text that merely mentions Hermes is not rewritten
    unless it also matches a known default-persona marker.
    """
    if not prompt:
        return False
    if MIRA_IDENTITY_GUARD in prompt:
        return False
    return any(
        marker in prompt
        for marker in STORED_PROMPT_PRODUCT_IDENTITY_REFRESH_MARKERS
    )


def _load_hermes_md(cwd_path: Path) -> str:
    """.hermes.md / HERMES.md — walk to git root."""
    hermes_md_path = _find_hermes_md(cwd_path)
    if not hermes_md_path:
        return ""
    try:
        content = hermes_md_path.read_text(encoding="utf-8").strip()
        if not content:
            return ""
        content = _strip_yaml_frontmatter(content)
        rel = hermes_md_path.name
        try:
            rel = str(hermes_md_path.relative_to(cwd_path))
        except ValueError:
            pass
        content = _scan_context_content(content, rel)
        result = f"## {rel}\n\n{content}"
        return _truncate_content(result, ".hermes.md")
    except Exception as e:
        logger.debug("Could not read %s: %s", hermes_md_path, e)
        return ""


def _load_agents_md(cwd_path: Path) -> str:
    """AGENTS.md — top-level only (no recursive walk)."""
    for name in ["AGENTS.md", "agents.md"]:
        candidate = cwd_path / name
        if candidate.exists():
            try:
                content = candidate.read_text(encoding="utf-8").strip()
                if content:
                    content = _scan_context_content(content, name)
                    result = f"## {name}\n\n{content}"
                    return _truncate_content(result, "AGENTS.md")
            except Exception as e:
                logger.debug("Could not read %s: %s", candidate, e)
    return ""


def _load_claude_md(cwd_path: Path) -> str:
    """CLAUDE.md / claude.md — cwd only."""
    for name in ["CLAUDE.md", "claude.md"]:
        candidate = cwd_path / name
        if candidate.exists():
            try:
                content = candidate.read_text(encoding="utf-8").strip()
                if content:
                    content = _scan_context_content(content, name)
                    result = f"## {name}\n\n{content}"
                    return _truncate_content(result, "CLAUDE.md")
            except Exception as e:
                logger.debug("Could not read %s: %s", candidate, e)
    return ""


def _load_cursorrules(cwd_path: Path) -> str:
    """.cursorrules + .cursor/rules/*.mdc — cwd only."""
    cursorrules_content = ""
    cursorrules_file = cwd_path / ".cursorrules"
    if cursorrules_file.exists():
        try:
            content = cursorrules_file.read_text(encoding="utf-8").strip()
            if content:
                content = _scan_context_content(content, ".cursorrules")
                cursorrules_content += f"## .cursorrules\n\n{content}\n\n"
        except Exception as e:
            logger.debug("Could not read .cursorrules: %s", e)

    cursor_rules_dir = cwd_path / ".cursor" / "rules"
    if cursor_rules_dir.exists() and cursor_rules_dir.is_dir():
        mdc_files = sorted(cursor_rules_dir.glob("*.mdc"))
        for mdc_file in mdc_files:
            try:
                content = mdc_file.read_text(encoding="utf-8").strip()
                if content:
                    content = _scan_context_content(content, f".cursor/rules/{mdc_file.name}")
                    cursorrules_content += f"## .cursor/rules/{mdc_file.name}\n\n{content}\n\n"
            except Exception as e:
                logger.debug("Could not read %s: %s", mdc_file, e)

    if not cursorrules_content:
        return ""
    return _truncate_content(cursorrules_content, ".cursorrules")


# =========================================================================
# preview_layers — introspection for the session dashboard
# =========================================================================
#
# Returns a per-layer breakdown of what a given session type's system prompt
# (+ ephemeral SP, where applicable) looks like on disk **right now**. Used
# by ``observability/viewer_server.py``'s ``/dashboard/sessions`` route.
#
# This is intentionally a READ-ONLY snapshot — we don't import AIAgent, we
# don't call ``_build_system_prompt``, and we never mutate state. The
# dashboard wants size estimates and source paths, not the assembled SP
# string. Build cost is a couple of file reads; safe to call from a request
# handler thread.
#
# Layer-name convention matches the audit doc ARCHITECTURE.md:
#   identity / memory / user / persona / today_focus / soul / context_files /
#   memory_guidance / skills_guidance / skills_prompt / heartbeat_prompt /
#   ephemeral_system_prompt / cron_hint / xml_envelope / ...

# Known session types — also referenced by viewer_server.
SESSION_TYPES = (
    "chat",
    "voice",
    "user_cron",
    "heartbeat",
    "dream_hourly",
    "dream_daily",
    "trigger",
)


def _rough_tokens_from_bytes(size_bytes: int) -> int:
    """Cheap tokens estimate: ~4 chars per token. Conservative."""
    if size_bytes <= 0:
        return 0
    return max(1, size_bytes // 4)


def _fg_data_root() -> Path:
    return Path(os.environ.get("FG_DATA_ROOT") or (Path.home() / ".focusguardian"))


def _file_layer(name: str, source: Optional[Path], description: str = "") -> dict:
    """Build a layer descriptor for a disk file. Missing file → 0 bytes."""
    size = 0
    if source is not None:
        try:
            if source.exists() and source.is_file():
                size = source.stat().st_size
        except OSError:
            size = 0
    return {
        "name": name,
        "source": str(source) if source else None,
        "size_bytes": size,
        "tokens": _rough_tokens_from_bytes(size),
        "description": description,
    }


def _string_layer(name: str, content: str, source: str = "", description: str = "") -> dict:
    """Build a layer descriptor for an in-tree string constant."""
    size = len(content.encode("utf-8")) if content else 0
    return {
        "name": name,
        "source": source,
        "size_bytes": size,
        "tokens": _rough_tokens_from_bytes(size),
        "description": description,
    }


def _chat_layers() -> list[dict]:
    """SP layers for chat / voice (shared, see audit §1.2 + §2.2)."""
    root = _fg_data_root()
    layers: list[dict] = []
    layers.append(_file_layer(
        "identity (SOUL.md)",
        root / "SOUL.md",
        description="Agent identity. SOUL.md if present, else DEFAULT_AGENT_IDENTITY.",
    ))
    layers.append(_string_layer(
        "mira_runtime_help",
        MIRA_RUNTIME_HELP_GUIDANCE,
        source="prompt_builder.MIRA_RUNTIME_HELP_GUIDANCE",
        description="Runtime help and truthful upstream-attribution guidance.",
    ))
    layers.append(_string_layer(
        "mira_runtime_diagnostic_guard",
        MIRA_RUNTIME_DIAGNOSTIC_GUARD,
        source="prompt_builder.MIRA_RUNTIME_DIAGNOSTIC_GUARD",
        description="Evidence-first guard for Mira runtime/tool/memory diagnostics.",
    ))
    layers.append(_string_layer(
        "memory_guidance",
        MEMORY_GUIDANCE,
        source="prompt_builder.MEMORY_GUIDANCE",
        description="Guidance for memory tool. Added when memory tool is loaded.",
    ))
    layers.append(_string_layer(
        "session_search_guidance",
        SESSION_SEARCH_GUIDANCE,
        source="prompt_builder.SESSION_SEARCH_GUIDANCE",
        description="Guidance for session_search tool.",
    ))
    layers.append(_string_layer(
        "skills_guidance",
        SKILLS_GUIDANCE,
        source="prompt_builder.SKILLS_GUIDANCE",
        description="Guidance for skill_manage tool.",
    ))
    # MEMORY.md (memory_store block)
    memory_md = root / "memories" / "MEMORY.md"
    layers.append(_file_layer(
        "memory_block (MEMORY.md)",
        memory_md,
        description="Persistent memory facts, injected via memory_store.format_for_system_prompt.",
    ))
    # USER.md / user_model.md (whichever the FG store exposes)
    user_md = root / "memories" / "USER.md"
    if not user_md.exists():
        user_md = root / "memory" / "core" / "user_model.md"
    layers.append(_file_layer(
        "user_block (user_model.md)",
        user_md,
        description="Persistent user profile. Loaded by USER.md block.",
    ))
    # Persona + today_focus from FG core memory
    layers.append(_file_layer(
        "persona.md",
        root / "memory" / "core" / "persona.md",
        description="FG memory provider — agent persona line.",
    ))
    layers.append(_file_layer(
        "today_focus.md",
        root / "memory" / "core" / "today_focus.md",
        description="FG memory provider — today's focus context.",
    ))
    # skills_prompt — we report disk skill index size as proxy.
    skills_dir = root / "skills"
    skills_size = 0
    if skills_dir.exists():
        try:
            for skill_md in skills_dir.glob("*/SKILL.md"):
                try:
                    skills_size += skill_md.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
    layers.append({
        "name": "skills_prompt (full skill index)",
        "source": str(skills_dir),
        "size_bytes": skills_size,
        "tokens": _rough_tokens_from_bytes(skills_size),
        "description": (
            "Aggregate size of all enabled skills' SKILL.md. Actual prompt is "
            "skill_list summary; this is the upper-bound budget."
        ),
    })
    # AGENTS.md / CLAUDE.md from TERMINAL_CWD (mac-app typically has no cwd → 0).
    cwd = os.getenv("TERMINAL_CWD") or os.getcwd()
    try:
        agents_md = Path(cwd) / "AGENTS.md"
    except Exception:
        agents_md = None
    layers.append(_file_layer(
        "context_files (AGENTS.md)",
        agents_md,
        description=(
            "Project context. Loaded from TERMINAL_CWD when set. "
            "mac-app chat usually has no cwd → empty."
        ),
    ))
    return layers


def _cron_layers(*, with_workdir_context: bool = False) -> list[dict]:
    """SP layers for normal user cron (see audit §3.2)."""
    root = _fg_data_root()
    layers: list[dict] = []
    layers.append(_file_layer(
        "identity (SOUL.md)",
        root / "SOUL.md",
        description="Cron always load_soul_identity=True.",
    ))
    layers.append(_string_layer(
        "mira_runtime_help",
        MIRA_RUNTIME_HELP_GUIDANCE,
        source="prompt_builder.MIRA_RUNTIME_HELP_GUIDANCE",
    ))
    layers.append(_string_layer(
        "mira_runtime_diagnostic_guard",
        MIRA_RUNTIME_DIAGNOSTIC_GUARD,
        source="prompt_builder.MIRA_RUNTIME_DIAGNOSTIC_GUARD",
        description="Evidence-first guard for Mira runtime/tool/memory diagnostics.",
    ))
    layers.append(_string_layer(
        "memory_guidance",
        MEMORY_GUIDANCE,
        source="prompt_builder.MEMORY_GUIDANCE",
        description="Off when skip_memory=True (cron default).",
    ))
    if with_workdir_context:
        layers.append(_file_layer(
            "context_files (workdir AGENTS.md)",
            Path(os.getcwd()) / "AGENTS.md",
            description="Only when cron job has explicit workdir.",
        ))
    return layers


def _heartbeat_layers() -> list[dict]:
    """SP layers for heartbeat (see audit §4)."""
    root = _fg_data_root()
    layers: list[dict] = _cron_layers()
    # Heartbeat opts into skip_memory=False, so FG memory provider block lands.
    layers.append(_file_layer(
        "fg_memory_block (active_commitments + memory tool decl)",
        root / "memory" / "core" / "active_commitments.json",
        description=(
            "FG memory provider build_system_prompt() output. Includes "
            "active_commitments XML block."
        ),
    ))
    # heartbeat-specific: HEARTBEAT.md + heartbeat task_state from runner.py
    layers.append(_file_layer(
        "heartbeat_prompt (HEARTBEAT.md)",
        root / "HEARTBEAT.md",
        description=(
            "User-editable heartbeat checklist. Read by the agent inside "
            "the cron turn (not part of SP itself, but defines behavior)."
        ),
    ))
    layers.append(_file_layer(
        "heartbeat_task_state",
        root / "heartbeat_task_state.json",
        description="Per-subtask last_run_ms bookkeeping.",
    ))
    return layers


def _dream_layers(tier: str) -> list[dict]:
    """SP layers for dream_hourly / dream_daily (see audit §5-6).

    These are inner-helper layers (single-shot, no tool, ephemeral SP only).
    """
    prompts_dir = Path(__file__).resolve().parent.parent / "plugins" / "memory" / "focus_guardian" / "prompts"
    if tier == "dream_hourly":
        sp_file = prompts_dir / "hourly_digest.md"
    elif tier == "dream_daily":
        sp_file = prompts_dir / "daily_dream.md"
    else:
        sp_file = prompts_dir / f"{tier}.md"
    return [
        _file_layer(
            "ephemeral_system_prompt",
            sp_file,
            description=(
                "Inner helper AIAgent's ephemeral SP. Single-shot generative "
                "call; toolset is empty, MEMORY/USER/skills all skipped."
            ),
        ),
        _string_layer(
            "identity stub",
            DEFAULT_AGENT_IDENTITY,
            source="prompt_builder.DEFAULT_AGENT_IDENTITY",
            description="Helper agent doesn't load SOUL.md.",
        ),
    ]


def _trigger_layers() -> list[dict]:
    """SP layers for trigger task (see audit §7).

    Trigger reuses the chat AIAgent (`our_agent` backend), so SP layers are
    identical to chat. The user_message is the XML envelope built by
    `triggers/engine/prompt_build.py:build_xml_prompt`.
    """
    return _chat_layers()


def preview_layers(session_type: str) -> dict:
    """Return a read-only descriptor of SP layers for *session_type*.

    Used by ``observability/viewer_server.py``'s ``/dashboard/sessions``
    route to render per-session-type tables. The shape is:

    ``{"session_type": str, "layers": [{name, source, size_bytes, tokens,
       description}, ...], "total_bytes": int, "total_tokens_est": int}``

    No exceptions; unknown session_type returns ``{"session_type": s,
    "layers": [], "error": "unknown"}`` so the dashboard can render a
    placeholder row instead of crashing.

    Layer sizes are byte counts from disk + builtin string lengths; tokens
    are a 4-char/token rough estimate. The function is intentionally
    DECOUPLED from AIAgent._build_system_prompt — it inspects sources, not
    the assembled output, which avoids the cost (and side effects) of
    spinning up an agent just to introspect.
    """
    s = (session_type or "").strip().lower()
    if s in ("chat", "voice"):
        layers = _chat_layers()
    elif s in ("user_cron", "user cron", "cron"):
        layers = _cron_layers()
    elif s == "heartbeat":
        layers = _heartbeat_layers()
    elif s == "dream_hourly":
        layers = _dream_layers("dream_hourly")
    elif s == "dream_daily":
        layers = _dream_layers("dream_daily")
    elif s in ("trigger", "trigger_task"):
        layers = _trigger_layers()
    else:
        return {"session_type": session_type, "layers": [], "error": "unknown"}
    total_bytes = sum(int(layer.get("size_bytes") or 0) for layer in layers)
    total_tokens = sum(int(layer.get("tokens") or 0) for layer in layers)
    return {
        "session_type": session_type,
        "layers": layers,
        "total_bytes": total_bytes,
        "total_tokens_est": total_tokens,
    }


def build_context_files_prompt(cwd: Optional[str] = None, skip_soul: bool = False) -> str:
    """Discover and load context files for the system prompt.

    Priority (first found wins — only ONE project context type is loaded):
      1. .hermes.md / HERMES.md  (walk to git root)
      2. AGENTS.md / agents.md   (cwd only)
      3. CLAUDE.md / claude.md   (cwd only)
      4. .cursorrules / .cursor/rules/*.mdc  (cwd only)

    SOUL.md from HERMES_HOME is independent and always included when present.
    Each context source is capped at 20,000 chars.

    When *skip_soul* is True, SOUL.md is not included here (it was already
    loaded via ``load_soul_md()`` for the identity slot).
    """
    if cwd is None:
        cwd = os.getcwd()

    cwd_path = Path(cwd).resolve()
    sections = []

    # Priority-based project context: first match wins
    project_context = (
        _load_hermes_md(cwd_path)
        or _load_agents_md(cwd_path)
        or _load_claude_md(cwd_path)
        or _load_cursorrules(cwd_path)
    )
    if project_context:
        sections.append(project_context)

    # SOUL.md from HERMES_HOME only — skip when already loaded as identity
    if not skip_soul:
        soul_content = load_soul_md()
        if soul_content:
            sections.append(soul_content)

    if not sections:
        return ""
    return "# 项目 Context\n\n以下项目 context 文件已加载，应当被遵循：\n\n" + "\n".join(sections)
