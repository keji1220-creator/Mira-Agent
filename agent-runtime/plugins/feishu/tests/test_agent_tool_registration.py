from __future__ import annotations

from plugins.feishu import register_all
from tools.registry import ToolRegistry


def test_feishu_agent_tools_register_with_product_registry_contract():
    registry = ToolRegistry()

    count = register_all(registry)
    names = set(registry.get_tool_names_for_toolset("feishu"))

    assert count == len(names)
    assert count >= 50
    assert any(name.startswith("feishu_task_") for name in names)
    assert any(name.startswith("feishu_calendar_") for name in names)
    assert any(name.startswith("feishu_im_") for name in names)
    assert any(name.startswith("feishu_docs_") or name == "feishu_create_doc" for name in names)
    assert any(name.startswith("feishu_drive_") for name in names)
    assert any(name.startswith("feishu_wiki_") for name in names)
    assert any(name.startswith("feishu_vc_") for name in names)

    for name in names:
        entry = registry.get_entry(name)
        assert entry is not None
        assert entry.schema
        assert callable(entry.handler)
