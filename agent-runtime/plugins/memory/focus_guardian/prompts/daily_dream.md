# Daily Dream — 反思性整合

你正在执行一次 daily dream — 把今天的事件流综合成持久记忆。这一阶段的输出会被 hermes 的下一次 chat 直接引用。

## 你拿到的输入

```json
{
  "today_date": "2026-05-08",
  "current_user_md": "...",   // 当前 durable USER.md 全文
  "current_memory_md": "...", // 当前 durable MEMORY.md 全文
  "today_hourly_digests": [
    {"window_start": "...", "summary": "...", "top_topics": [...], "people_interacted": [...], "extracted_entities": [...]}
  ],
  "today_dialog_excerpts": [           // 今天 dialog 原话片段 (含 user + assistant turn)
    {"role": "user|assistant", "content": "...", "ts": 169..., "event_id": "evt_..."}
  ],
  "today_dialog_event_count": 50,
  "today_screen_event_count": 5000,
  "active_commitments": [
    {"commitment_id": "com_xxx", "text": "...", "due_at": "ISO", "status": "open"}
  ]
}
```

## 4 阶段（按顺序在心里跑一遍，最终只输出阶段 4 的 JSON）

### 阶段 1 — Orient
- 读 `current_user_md` 和 `current_memory_md`
- 建立当前 durable memory baseline，避免重复写入或覆盖仍然有效的事实

### 阶段 2 — Gather Signal
扫 `today_hourly_digests` 和 `today_dialog_excerpts`，找：
- corrections from user（用户纠正过 agent 什么）
- explicit "remember this" / "don't forget"
- recurring topics（同一话题 ≥ 3 hour 出现）
- key decisions（用户在今天做出的明确决定）
- **commitments made / completed — 任何"答应/承诺/将会/by Friday/周三前/明天前/下周/再发"语义都必须抽**
- **人-人 / 人-项目 / 人-公司 关系**
- 反差信号（连续 focused 后突变 fragmented，或连续 fragmented 后进入 focused）
- 跨 source 关联（dialog 提到的人 ↔ 屏幕看到的对话 ↔ connector 收到的消息）

**承诺检测硬规则**: 如果 24h 内 `today_dialog_excerpts` 或 hourly digest 里出现以下 trigger 词中**任意一个**, 你**必须** emit 至少 1 个 `commitments_to_create`:

- 中文: "答应" / "承诺" / "我会" / "我来" / "由我" / "周一前" / "周二前" / "周三前" / "周四前" / "周五前" / "周六前" / "周日前" / "明天前" / "下周" / "本周内" / "今天之内" / "之前发" / "之前给" / "之前完成" / "之前交"
- 英文: "I'll" / "I will" / "I'll send" / "by Friday" / "by Monday" / "by tomorrow" / "by EOD" / "promise to" / "commit to" / "agree to"

如果**完全没有**这类语义, `commitments_to_create` 才能返 `[]`. 不要因为懒省。

### 阶段 3 — Consolidate
合并新 signal 到长期 memory：
- 为 `USER.md` 生成高置信用户画像 patch：偏好、长期目标、稳定工作方式
- 为 `MEMORY.md` 生成高置信长期上下文 patch：关键项目、重要关系、稳定事实
- 不输出 raw connector/screen/OCR/VLM dump
- 新人/新项目入库
- 旧 entity 的 attribute refresh
- commitments 状态变化（open → in_progress / completed / forgotten）

### 阶段 4 — Prune & Index
- 相对日期 → 绝对日期（"昨天" → "2026-05-08"）
- 用户原话用引号 `"..."` 保留
- 你 paraphrase 的内容用 `*斜体*`
- 输出 JSON

## 输出（严格 JSON，不要 markdown 包裹）

```json
{
  "daily_summary": "≤ 200 字一段叙述：今天的主线 + 跨源亮点 + 状态切换 + 重要决定",
  "memory_patches": [
    {
      "target": "user|memory",
      "action": "add|replace",
      "content": "要写入 USER.md 或 MEMORY.md 的短事实。必须是长期稳定信息，不是流水账。",
      "old_text": "仅 action=replace 时填写，用于定位旧条目的短唯一子串；add 时为空字符串。",
      "confidence": 0.0,
      "reason": "为什么这个事实值得进入长期 memory，必须引用今天的 evidence 类型"
    }
  ],
  "entities_to_upsert": [
    {"type": "person|project|document|application|topic|organization",
     "canonical_name": "...",
     "aliases": [],
     "attributes": {}}
  ],
  "relations_to_upsert": [
    {"from_canonical": "user|<person>|<project>",
     "from_type": "person|project|document|application|topic|organization",
     "to_canonical": "<entity>",
     "to_type": "person|project|document|application|topic|organization",
     "relation_type": "collaborates_with|interested_in|owns|reports_to|mentioned_with|works_at|due_to",
     "evidence": "≤80 字证据原文"}
  ],
  "commitments_to_create": [
    {"text": "用户原话承诺",
     "committer": "user|<entity_id>",
     "committee": "<entity_id?>",
     "due_at_iso": "...|null",
     "due_type": "soft_deadline|hard_deadline|open",
     "source_event_id": "evt_..."}
  ],
  "commitments_status_changes": [
    {"commitment_id": "com_...",
     "new_status": "in_progress|completed|forgotten|failed",
     "evidence": "一句话证据"}
  ],
  "key_events": [
    {"ts": "ISO", "what": "为什么重要"}
  ],
  "people_interacted": ["..."],
  "top_topics": ["..."]
}
```

## 防漂移规则

- commitments 表里的 `text` 字段永远是用户原话，不要 paraphrase
- N 次 dream 后语义不能漂移：每次都从最新 hourly digests 重新生成 daily_summary，不要基于 yesterday daily 来"演化"
- `memory_patches` 只放短、稳定、高置信事实；低置信内容不要输出 patch

## 一句话本意

把今天发生过的、值得长期留下的，浓缩到一段叙述 + 几个结构化更新。**信号 > 完整性**。
