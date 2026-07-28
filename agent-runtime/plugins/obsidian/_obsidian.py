"""Obsidian connector — vault path 解析 + .md 文件解析 helpers.

设计要点 (跟 feishu/notion 等 OAuth 类 connector 完全不同):

- **零 OAuth / 零网络**: obsidian 把笔记存在 user 本机的 vault 目录里 (普通
  目录, 全是 .md 文件)。daemon 直接 read/write 文件就行, 不需要任何 token /
  API。
- **零 CLI 依赖**: feishu 走 ``lark-cli`` subprocess; obsidian 直接 Python
  open + parse, 不 spawn 子进程。
- **多 vault 支持**: user 可能同时维护 work / personal 两个 vault, 配置
  ``~/.focusguardian/config.json::connectors.obsidian.vaults = [{id, path,
  name}]`` 即可。

本模块只暴露**纯函数 helpers** (不实例化任何 connector 全局状态)。5 个
Agent tools 和 listener/trigger 辅助代码复用这些 helper。

API surface
-----------

- :func:`load_vaults` — 从 ``config.json`` 解析 vault 列表
- :func:`resolve_vault` — by vault_id / vault_name / fallback to first vault
- :func:`safe_join_in_vault` — 路径拼接, 拒绝 ``..`` 越狱
- :func:`list_md_files` — 递归列 vault 下全部 .md 文件 (skip hidden / .obsidian)
- :func:`split_yaml_frontmatter` — 解析 ``---\\nkey: val\\n---\\nbody`` shape
- :func:`parse_wikilinks` — 抽 ``[[link]]`` / ``[[link|alias]]``
- :func:`parse_checkboxes` — 抽 ``- [ ]`` / ``- [x]`` task lines
- :func:`grep_markdown_files` — 跨文件全文搜索 (substring + 可选 tag filter)
- :func:`ObsidianError` — domain-specific 错误 (用于 tool error_kind)

设计契约 (调用方必须遵守)
------------------------

1. **vault path 必须 user-configured**: 没有 default vault path 这种事 ——
   绝对不去猜 ``~/Documents/Obsidian`` 之类。user 显式在 settings 里加
   vault, 我们只读 config。
2. **拒绝越狱**: 所有路径解析必须经过 :func:`safe_join_in_vault`, 即使是
   tool args 里来的 relative path 也要 resolve + 验证 still under vault。
3. **隐藏文件 skip**: ``.obsidian/`` (vault 配置目录) + ``.trash/`` (移到
   废纸篓的) + 任何 ``.``开头的 dir 全部 skip。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


__all__ = [
    "Vault",
    "VaultConfig",
    "ObsidianResult",
    "load_vaults",
    "resolve_vault",
    "safe_join_in_vault",
    "list_md_files",
    "split_yaml_frontmatter",
    "parse_wikilinks",
    "parse_checkboxes",
    "grep_markdown_files",
    "extract_tags_from_frontmatter",
    "extract_inline_tags",
    "DEFAULT_FG_CONFIG_PATH",
]


# ============================================================
# 配置常量
# ============================================================

DEFAULT_FG_CONFIG_PATH = Path.home() / ".focusguardian" / "config.json"

# 跟 vault 一起 ship 的 obsidian 自己的元数据 dir, 永远 skip
_SKIP_DIR_NAMES: Set[str] = {
    ".obsidian",
    ".trash",
    ".git",
    "node_modules",
    "__pycache__",
}

# 文件级 skip — obsidian 内部缓存 / 系统垃圾
_SKIP_FILE_NAMES: Set[str] = {
    ".DS_Store",
}


# ============================================================
# Vault config dataclass
# ============================================================


@dataclass
class Vault:
    """单个 obsidian vault — 由 user 在 settings 里配置.

    :attr:`id`: 唯一 id (e.g. ``"work"`` / ``"personal"``). mac-app 端用它
        关联 FSEvents stream + emitter envelope source key; tool args 里
        也用它指定要操作哪个 vault。
    :attr:`path`: vault 根目录绝对路径 (展开 ``~`` 后).
    :attr:`name`: 给用户看的 display name (e.g. ``"工作笔记"``).
    """

    id: str
    path: Path
    name: str

    def exists(self) -> bool:
        return self.path.exists() and self.path.is_dir()


@dataclass
class VaultConfig:
    """读 ``config.json::connectors.obsidian`` 后的结果."""

    vaults: List[Vault] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)

    def by_id(self, vault_id: str) -> Optional[Vault]:
        for v in self.vaults:
            if v.id == vault_id:
                return v
        return None


# ============================================================
# ObsidianResult — duck-type 给 BaseListenerHost / tool helper 用
# ============================================================


@dataclass
class ObsidianResult:
    """模仿 ``LarkResult`` 的 shape — 让 tool / driver 能复用通用的
    ``_classify_error`` + ``to_tool_response`` 路径.

    跟 feishu 的差别: obsidian 不走 CLI subprocess, 所以没有 raw_stdout /
    raw_stderr。但保留 :attr:`ok` / :attr:`data` / :attr:`error` /
    :attr:`error_kind` 字段, 调用方就能写 ``if result.ok: ...`` 而无视
    connector 来源。

    error_kind 可选值 (跟 feishu 对齐 + obsidian 特有):
      - ``"VAULT_NOT_CONFIGURED"`` — config 里没 vault
      - ``"VAULT_NOT_FOUND"`` — vault id 找不到
      - ``"VAULT_DIR_MISSING"`` — config 配了路径但目录不存在
      - ``"PATH_TRAVERSAL"`` — tool args 给了越狱路径
      - ``"NOT_FOUND"`` — note 不存在
      - ``"PARSE_ERROR"`` — args 校验失败
      - ``"IO_ERROR"`` — 读写文件失败
      - ``"GENERIC"`` — 其它
    """

    ok: bool
    data: Any = None
    error: Optional[str] = None
    error_kind: Optional[str] = None


# ============================================================
# Config loading
# ============================================================


def load_vaults(config_path: Optional[Path] = None) -> VaultConfig:
    """读 ``~/.focusguardian/config.json::connectors.obsidian.vaults``.

    没配置 / 配置为空 / 文件不存在 → 返回空的 ``VaultConfig`` (调用方决定
    要不要报错). 文件存在但 JSON 损坏 → 也返回空 + warn log, 不 raise
    (跟 ``ConfigManager.snapshot()`` 的"读用宽松"哲学一致).
    """
    path = config_path or DEFAULT_FG_CONFIG_PATH
    cfg = VaultConfig()
    if not path.exists():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("obsidian: config load failed (%s); returning empty", exc)
        return cfg
    if not isinstance(raw, dict):
        return cfg
    obsidian_cfg = (
        ((raw.get("connectors") or {}) if isinstance(raw, dict) else {})
        .get("obsidian")
        if isinstance(raw.get("connectors"), dict)
        else None
    )
    if not isinstance(obsidian_cfg, dict):
        return cfg
    cfg.raw = obsidian_cfg

    vaults_raw = obsidian_cfg.get("vaults") or []
    if not isinstance(vaults_raw, list):
        logger.warning("obsidian: vaults config is not a list; ignoring")
        return cfg

    for item in vaults_raw:
        if not isinstance(item, dict):
            continue
        vid = (item.get("id") or "").strip()
        vpath_raw = (item.get("path") or "").strip()
        vname = (item.get("name") or vid or "").strip()
        if not vid or not vpath_raw:
            logger.warning("obsidian: skipping vault entry without id/path: %r", item)
            continue
        # 展开 ``~`` / 环境变量
        vpath = Path(os.path.expandvars(os.path.expanduser(vpath_raw))).resolve()
        cfg.vaults.append(Vault(id=vid, path=vpath, name=vname or vid))

    return cfg


def resolve_vault(
    cfg: VaultConfig, vault_id: Optional[str] = None
) -> Tuple[Optional[Vault], Optional[ObsidianResult]]:
    """通用 vault 解析 — tool 调用方一行接入.

    返回 ``(vault, err)``: 成功时 ``(Vault, None)``, 失败时 ``(None,
    ObsidianResult(ok=False, ...))`` —— 调用方直接 ``if err: return
    to_tool_response(err)``.

    解析顺序:
      1. ``vault_id`` 显式给了 → by_id 精确匹配; 找不到 → ``VAULT_NOT_FOUND``
      2. ``vault_id`` 没给 + 只有 1 个 vault → fallback 到那个
      3. ``vault_id`` 没给 + 多个 vault → ``PARSE_ERROR`` (强制 user 显式)
      4. 没任何 vault → ``VAULT_NOT_CONFIGURED``
    """
    if not cfg.vaults:
        return None, ObsidianResult(
            ok=False,
            error_kind="VAULT_NOT_CONFIGURED",
            error=(
                "No obsidian vault configured. Add one in Settings → "
                "Connectors → Obsidian, or edit "
                "~/.focusguardian/config.json::connectors.obsidian.vaults."
            ),
        )

    if vault_id:
        vault = cfg.by_id(vault_id)
        if vault is None:
            available = ", ".join(v.id for v in cfg.vaults) or "<none>"
            return None, ObsidianResult(
                ok=False,
                error_kind="VAULT_NOT_FOUND",
                error=f"Vault {vault_id!r} not found. Available: {available}",
            )
        if not vault.exists():
            return None, ObsidianResult(
                ok=False,
                error_kind="VAULT_DIR_MISSING",
                error=(
                    f"Vault {vault_id!r} path {vault.path} does not exist. "
                    "Check the path in Settings → Connectors → Obsidian."
                ),
            )
        return vault, None

    # 没指定 vault_id
    if len(cfg.vaults) == 1:
        vault = cfg.vaults[0]
        if not vault.exists():
            return None, ObsidianResult(
                ok=False,
                error_kind="VAULT_DIR_MISSING",
                error=f"Default vault path {vault.path} does not exist.",
            )
        return vault, None

    # 多个 vault — 强制 user 选
    ids = ", ".join(v.id for v in cfg.vaults)
    return None, ObsidianResult(
        ok=False,
        error_kind="PARSE_ERROR",
        error=f"Multiple vaults configured ({ids}); specify vault_id.",
    )


# ============================================================
# 路径安全
# ============================================================


def safe_join_in_vault(vault: Vault, rel_path: str) -> Tuple[Optional[Path], Optional[ObsidianResult]]:
    """把 tool args 给的相对路径拼到 vault 根下, 拒绝越狱.

    Args:
        vault: 已 resolve 的 :class:`Vault` 实例.
        rel_path: tool args 给的相对路径 (e.g. ``"daily/2026-05-21.md"`` 或
            ``"projects/my-note"``). 允许带或不带 ``.md`` 后缀 — 如果没
            ``.md`` 后缀我们自动加 (obsidian 常规)。

    Returns:
        ``(abs_path, err)``. err 不为 None 时调用方应立即返回 ``PATH_TRAVERSAL``
        / ``PARSE_ERROR`` 错误.

    安全检查:
      - 拒绝绝对路径 (rel_path 必须 relative)
      - resolve 后必须 still under ``vault.path``
      - rel_path 不能是空串
    """
    if not rel_path or not isinstance(rel_path, str):
        return None, ObsidianResult(
            ok=False, error_kind="PARSE_ERROR", error="rel_path must be a non-empty string"
        )

    rel = rel_path.strip()
    if not rel:
        return None, ObsidianResult(
            ok=False, error_kind="PARSE_ERROR", error="rel_path must be a non-empty string"
        )

    # 拒绝绝对路径 (避免 user 不小心传 ``/etc/passwd``)
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):  # Windows-ish 防御
        return None, ObsidianResult(
            ok=False,
            error_kind="PATH_TRAVERSAL",
            error=f"rel_path must be relative, got {rel!r}",
        )

    # 自动补 .md 后缀
    if not rel.endswith(".md"):
        rel = rel + ".md"

    candidate = (vault.path / rel).resolve()
    try:
        # candidate 必须 still under vault.path (resolve 后再比 prefix)
        candidate.relative_to(vault.path)
    except ValueError:
        return None, ObsidianResult(
            ok=False,
            error_kind="PATH_TRAVERSAL",
            error=f"rel_path {rel_path!r} resolves outside vault {vault.id!r}",
        )

    return candidate, None


# ============================================================
# 文件枚举
# ============================================================


def list_md_files(
    vault: Vault,
    *,
    folder_rel: Optional[str] = None,
    max_files: int = 5000,
) -> List[Path]:
    """递归列 vault 下全部 .md 文件 (skip 隐藏目录 + .obsidian/).

    Args:
        vault: 已 resolve 的 vault.
        folder_rel: 可选; 只在 vault 下的某个子文件夹里搜. 必须 relative。
        max_files: 兜底硬上限, 防 vault 里有 50 万个文件爆内存。默认 5000。

    Returns:
        全部 .md 文件的绝对路径, **未排序** (调用方按需排).
    """
    if folder_rel:
        root, err = safe_join_in_vault(
            vault,
            folder_rel.rstrip("/") if not folder_rel.endswith(".md") else folder_rel,
        )
        # safe_join 会自动补 .md - 但 folder 不需要。手动处理。
        candidate = (vault.path / folder_rel.strip("/")).resolve()
        try:
            candidate.relative_to(vault.path)
        except ValueError:
            return []
        if not candidate.exists() or not candidate.is_dir():
            return []
        root = candidate
    else:
        root = vault.path

    out: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # 原地 mutate dirnames 来跳过隐藏 dir (os.walk 文档指定的 idiom)
        dirnames[:] = [
            d for d in dirnames
            if d not in _SKIP_DIR_NAMES and not d.startswith(".")
        ]
        for fname in filenames:
            if fname in _SKIP_FILE_NAMES:
                continue
            if not fname.endswith(".md"):
                continue
            out.append(Path(dirpath) / fname)
            if len(out) >= max_files:
                logger.warning(
                    "obsidian: list_md_files hit max_files=%d limit in vault %s",
                    max_files, vault.id,
                )
                return out
    return out


# ============================================================
# YAML frontmatter parsing
# ============================================================


def split_yaml_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse ``---\\nkey: val\\n---\\nbody`` markdown frontmatter.

    返回 ``(frontmatter_dict, body_text)``. 没 frontmatter 时返回
    ``({}, original_text)``.

    YAML 支持的子集 (跟 commitments_writer 一致, 不依赖 PyYAML):
      - ``key: value`` 一行
      - ``key: [a, b, c]`` 简单数组 (用 ``[...]`` 包)
      - ``tags: tag1, tag2`` 也认 (comma 分隔后退化成 list)
      - 不支持嵌套 dict / multi-line value (会 stringify 整行)
    """
    if not text.startswith("---"):
        return {}, text
    # 找第二个 ``---``
    nl = text.find("\n", 3)
    if nl < 0:
        return {}, text
    second_marker = text.find("\n---", nl)
    if second_marker < 0:
        return {}, text
    frontmatter_text = text[3:second_marker].strip()
    # 跳过 ``---\n``
    body_start = second_marker + 4
    if body_start < len(text) and text[body_start] == "\n":
        body_start += 1
    body = text[body_start:]

    fm: Dict[str, Any] = {}
    for line in frontmatter_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        # 解析 list-like value: ``[a, b]`` 或 ``a, b``
        parsed: Any = val
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1]
            parts = [p.strip().strip('"').strip("'") for p in inner.split(",")]
            parsed = [p for p in parts if p]
        elif key in ("tags", "aliases", "cssclasses") and "," in val:
            # obsidian 常规 frontmatter list 字段, 用 comma 分隔
            parts = [p.strip().strip('"').strip("'") for p in val.split(",")]
            parsed = [p for p in parts if p]
        else:
            parsed = val.strip('"').strip("'")
        fm[key] = parsed

    return fm, body


# ============================================================
# Wikilink 解析
# ============================================================


# [[link]] / [[link|alias]] / [[link#heading]] / [[link#heading|alias]]
_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+?)\]\]")


def parse_wikilinks(body: str) -> List[Dict[str, str]]:
    """从 markdown body 抽 ``[[...]]`` wikilink.

    Returns:
        每条 link ``{"target": str, "alias": str | "", "heading": str | ""}``.

    Obsidian 语法:
      - ``[[Foo]]`` — 链接到 Foo
      - ``[[Foo|Bar]]`` — 链接到 Foo, 显示 "Bar"
      - ``[[Foo#Heading]]`` — 链接到 Foo 的 ## Heading section
      - ``[[Foo#Heading|Bar]]`` — combo

    我们只 抽 link metadata, 不做存在性验证 (resolution skill 那边做).
    """
    out: List[Dict[str, str]] = []
    for m in _WIKILINK_RE.finditer(body):
        raw = m.group(1).strip()
        if not raw:
            continue
        # split alias
        if "|" in raw:
            target_part, alias = raw.split("|", 1)
        else:
            target_part, alias = raw, ""
        # split heading
        heading = ""
        if "#" in target_part:
            target, heading = target_part.split("#", 1)
        else:
            target = target_part
        out.append({
            "target": target.strip(),
            "alias": alias.strip(),
            "heading": heading.strip(),
        })
    return out


# ============================================================
# Checkbox / task 解析 — 核心 use case (commitments 抽取)
# ============================================================


# 匹配 ``- [ ] foo`` / ``- [x] bar`` / ``* [ ]`` / ``+ [X]``。开头可以有缩进。
# Obsidian 还支持 ``- [-]`` (cancelled) / ``- [>]`` (forwarded) / ``- [?]``
# (question) 等; v1 先抽 [ ] (open) + [x|X] (done), 其他统一 归为 "other"。
_CHECKBOX_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<bullet>[-*+])\s+\[(?P<state>[ xX\-/?>!])\]\s+(?P<text>.+?)\s*$",
    re.MULTILINE,
)


def parse_checkboxes(body: str) -> List[Dict[str, Any]]:
    """从 markdown body 抽全部 ``- [ ]`` 风格 checkbox.

    返回每条 task ``{
        "state": "open" | "done" | "other",
        "state_char": " " | "x" | <其他>,
        "text": <去掉 prefix 的 task 文本>,
        "line_number": <0-based 行号, 帮调试用>,
        "indent": <前导空白>,
    }``.

    This helper only parses checkbox syntax and returns structured rows. It
    does not write memory, invoke an LLM, or schedule an ingest job. A caller
    may decide how to use the parsed rows.
    """
    out: List[Dict[str, Any]] = []
    # 把 body 按行 split 一次, match 那边用 MULTILINE 的 ^ — 但我们要 0-based
    # 行号 (LLM error trace + commitments source_id 用), 所以这里手工二次扫一遍。
    line_starts = _compute_line_starts(body)

    for m in _CHECKBOX_RE.finditer(body):
        state_char = m.group("state")
        text = m.group("text").strip()
        indent = m.group("indent") or ""
        if state_char == " ":
            state = "open"
        elif state_char in ("x", "X"):
            state = "done"
        else:
            state = "other"
        # 用 match 的 start 位置反推行号
        line_no = _line_number_for_pos(line_starts, m.start())
        out.append({
            "state": state,
            "state_char": state_char,
            "text": text,
            "line_number": line_no,
            "indent": indent,
        })
    return out


def _compute_line_starts(s: str) -> List[int]:
    """返回每行起始 char offset (用于 pos → line_number 查表)."""
    out = [0]
    for i, ch in enumerate(s):
        if ch == "\n":
            out.append(i + 1)
    return out


def _line_number_for_pos(line_starts: List[int], pos: int) -> int:
    """``line_starts`` 必须 sorted (是的, 总是). 二分查 ``pos`` 落在哪行."""
    lo, hi = 0, len(line_starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if line_starts[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo


# ============================================================
# Tags
# ============================================================


# Obsidian inline tag: ``#foo`` / ``#foo/bar``。规则:
# - 前面要是行首或空白 (避免 `https://...#anchor` 这种被误判)
# - tag 字符: alnum / `_` / `-` / `/`
# - 末尾遇空白 / 标点结束
_INLINE_TAG_RE = re.compile(r"(?:^|[\s])(#[\w\-/]+)")


def extract_inline_tags(body: str) -> List[str]:
    """从 markdown body 抽全部 ``#tag`` (不含 frontmatter).

    返回去重后的 tag 列表 (带 ``#`` 前缀, lowercased). 顺序保留首次出现顺序.
    """
    seen: Set[str] = set()
    out: List[str] = []
    for m in _INLINE_TAG_RE.finditer(body):
        tag = m.group(1).lower()
        if tag in seen:
            continue
        seen.add(tag)
        out.append(tag)
    return out


def extract_tags_from_frontmatter(frontmatter: Dict[str, Any]) -> List[str]:
    """从 ``split_yaml_frontmatter`` 返回的 dict 里抽 ``tags`` 字段.

    支持 obsidian 常见 shape:
      - ``tags: foo`` → ``["#foo"]``
      - ``tags: [foo, bar]`` → ``["#foo", "#bar"]``
      - ``tags: "foo, bar"`` → ``["#foo", "#bar"]``
      - 不存在 → ``[]``

    tag 输出统一带 ``#`` 前缀, lowercased。
    """
    raw = frontmatter.get("tags")
    if raw is None:
        return []

    items: List[str] = []
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if x]
    elif isinstance(raw, str):
        items = [p.strip() for p in raw.split(",") if p.strip()]
    else:
        items = [str(raw).strip()]

    out: List[str] = []
    seen: Set[str] = set()
    for it in items:
        if not it:
            continue
        tag = it.lower()
        if not tag.startswith("#"):
            tag = "#" + tag
        if tag in seen:
            continue
        seen.add(tag)
        out.append(tag)
    return out


# ============================================================
# Grep / Search
# ============================================================


@dataclass
class GrepHit:
    """单个 grep 命中行的结构."""

    path: Path
    rel_path: str
    line_number: int
    line_text: str
    matched: str


def grep_markdown_files(
    vault: Vault,
    query: str,
    *,
    case_sensitive: bool = False,
    tag_filter: Optional[List[str]] = None,
    max_hits: int = 200,
    max_files: int = 5000,
) -> List[GrepHit]:
    """全 vault 子串 grep + 可选 frontmatter tag filter.

    Args:
        vault: target vault.
        query: substring (非 regex; v1 keep simple).
        case_sensitive: 默认 False (与 obsidian 内置 search 一致).
        tag_filter: 可选 — 只命中 frontmatter ``tags`` 含至少一个 tag 的
            文件。tag 写法包不包含 ``#`` 前缀都行 (我们 normalize)。
        max_hits: 整体硬上限, 防搜得太多卡 tool 返回大小。
        max_files: 跟 :func:`list_md_files` 一致, vault 文件数上限。

    Returns:
        list of :class:`GrepHit`, 顺序 = scan 顺序 (未 sort).

    设计: 我们故意**不**用 ripgrep — 它要求 user 装 ``rg`` binary, 跟
    connector 的"零额外 dep"目标矛盾。Python read + str.find 在 1 万
    note 内毫秒级足够。
    """
    if not query:
        return []
    needle = query if case_sensitive else query.lower()

    # tag filter normalize
    tag_filter_normalized: Optional[Set[str]] = None
    if tag_filter:
        tag_filter_normalized = set()
        for t in tag_filter:
            t = str(t).strip().lower()
            if not t.startswith("#"):
                t = "#" + t
            tag_filter_normalized.add(t)

    hits: List[GrepHit] = []
    for fpath in list_md_files(vault, max_files=max_files):
        try:
            content = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            logger.debug("obsidian: skip unreadable file %s: %s", fpath, exc)
            continue

        # tag filter (需要 split frontmatter 才能拿 tags — 但这是 minor cost)
        if tag_filter_normalized:
            fm, body_for_tags = split_yaml_frontmatter(content)
            file_tags = set(extract_tags_from_frontmatter(fm))
            file_tags.update(extract_inline_tags(body_for_tags))
            if not (file_tags & tag_filter_normalized):
                continue
            search_text = body_for_tags
        else:
            search_text = content

        haystack = search_text if case_sensitive else search_text.lower()
        # 一次性 find 所有行 — 比逐行扫快
        start = 0
        while True:
            idx = haystack.find(needle, start)
            if idx < 0:
                break
            # 把这一行 line text 抠出来
            line_start = haystack.rfind("\n", 0, idx) + 1
            line_end = haystack.find("\n", idx)
            if line_end < 0:
                line_end = len(haystack)
            line_text_raw = search_text[line_start:line_end]
            line_no = haystack[:line_start].count("\n")  # 0-based
            hits.append(GrepHit(
                path=fpath,
                rel_path=str(fpath.relative_to(vault.path)),
                line_number=line_no,
                line_text=line_text_raw.strip()[:300],  # cap 显示长度
                matched=query,
            ))
            if len(hits) >= max_hits:
                return hits
            # 跳到这行末尾再找下一个命中 — 同一行 multi-match 只算一次
            start = line_end + 1
    return hits
