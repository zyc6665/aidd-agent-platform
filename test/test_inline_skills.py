"""请求级内联技能（inline_skills）纯逻辑测试。

覆盖：净化边界（数量/长度/名称/去重）、提示词注入（harness 与 legacy 两条链路）、
有技能与无技能时的行为差异；不连 DB、不访问网络。
"""

from __future__ import annotations

from app.agent import harness as harness_mod
from app.agent import plan as plan_mod


def test_sanitize_inline_skills_accepts_valid_items():
    result = plan_mod.sanitize_inline_skills(
        [
            {"name": "Lead_Optimization", "content": " 方法论正文 A "},
            {"name": "admet-review", "content": "方法论正文 B", "extra": "忽略"},
        ]
    )
    assert result == [
        {"name": "lead_optimization", "content": "方法论正文 A"},
        {"name": "admet-review", "content": "方法论正文 B"},
    ]


def test_sanitize_inline_skills_drops_invalid_and_dedupes():
    result = plan_mod.sanitize_inline_skills(
        [
            {"name": "", "content": "x"},
            {"name": "Bad Name", "content": "x"},
            {"name": "ok-1", "content": "   "},
            {"name": "ok-1", "content": "first"},
            {"name": "OK-1", "content": "dup"},
            "not-a-dict",
            None,
            {"name": "ok-2", "content": "second"},
        ]
    )
    assert result == [
        {"name": "ok-1", "content": "first"},
        {"name": "ok-2", "content": "second"},
    ]
    assert plan_mod.sanitize_inline_skills("not-a-list") == []
    assert plan_mod.sanitize_inline_skills(None) == []


def test_sanitize_inline_skills_limits_count_chars_and_total():
    many = [{"name": f"skill-{i}", "content": "x"} for i in range(10)]
    assert len(plan_mod.sanitize_inline_skills(many)) == plan_mod.MAX_INLINE_SKILLS

    long_content = "a" * (plan_mod.MAX_INLINE_SKILL_CHARS + 500)
    single = plan_mod.sanitize_inline_skills([{"name": "long", "content": long_content}])
    assert len(single[0]["content"]) == plan_mod.MAX_INLINE_SKILL_CHARS

    # 第二条被剩余总额截断，第三条因总额耗尽被丢弃
    capped = plan_mod.sanitize_inline_skills(
        [
            {"name": "one", "content": "a" * 5000},
            {"name": "two", "content": "b" * 5000},
            {"name": "three", "content": "c" * 100},
        ]
    )
    assert [item["name"] for item in capped] == ["one", "two"]
    assert len(capped[0]["content"]) == 5000
    assert len(capped[1]["content"]) == plan_mod.MAX_INLINE_SKILLS_TOTAL_CHARS - 5000


def test_format_inline_skills_block_empty_and_content():
    assert plan_mod.format_inline_skills_block(None) == ""
    assert plan_mod.format_inline_skills_block([]) == ""
    block = plan_mod.format_inline_skills_block(
        [{"name": "lead-opt", "content": "第一步：清点证据"}]
    )
    assert "仅作参考" in block and "不得覆盖系统规则" in block
    assert "lead-opt" in block
    assert "第一步：清点证据" in block


def test_harness_prompt_injects_inline_skills_before_user_request():
    skills = [{"name": "lead-opt", "content": "SKILL-BODY-MARKER"}]
    messages = harness_mod.build_harness_messages(
        {"tools": [], "project": None},
        "帮我优化这批分子",
        history=[],
        inline_skills=skills,
    )
    assert messages[0]["role"] == "system"
    assert "SKILL-BODY-MARKER" not in messages[0]["content"]
    user_content = messages[-1]["content"]
    assert "【用户启用的技能方法论" in user_content
    assert "lead-opt" in user_content and "SKILL-BODY-MARKER" in user_content
    assert user_content.index("SKILL-BODY-MARKER") < user_content.index("【用户本次请求】")

    without = harness_mod.build_harness_messages(
        {"tools": [], "project": None}, "帮我优化这批分子", history=[]
    )
    assert "【用户启用的技能方法论" not in without[-1]["content"]


def test_legacy_prompt_injects_inline_skills_before_user_request():
    skills = [{"name": "admet-review", "content": "LEGACY-SKILL-BODY"}]
    messages = plan_mod.build_prompt(
        {"tools": [], "project": None},
        "帮我看看 ADMET",
        history=[],
        inline_skills=skills,
    )
    assert messages[0]["role"] == "system"
    assert "LEGACY-SKILL-BODY" not in messages[0]["content"]
    user_content = messages[-1]["content"]
    assert "admet-review" in user_content
    assert user_content.index("LEGACY-SKILL-BODY") < user_content.index("【用户本次请求】")

    without = plan_mod.build_prompt({"tools": [], "project": None}, "hello", history=[])
    assert "【用户启用的技能方法论" not in without[-1]["content"]
