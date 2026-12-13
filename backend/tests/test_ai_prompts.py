"""提示词与工具白名单的一致性检查。

改造后「提示词」拆成了路由 + 四条分支，一致性也按分支来守：

- 分支提示词必须点名它白名单里的每个工具（否则模型知道要查、不知道叫啥）；
- 不能点名不属于这条分支的工具（否则它会尝试调用一个不存在的函数）；
- 预约分支必须保留「生成卡片 → 用户点确认」这条产品约束。
"""

from app.ai.branches import BRANCH_SPECS
from app.ai.prompts import BRANCH_PROMPTS, ROUTER_PROMPT, render_prompt
from app.ai.state import INTENT_BOOKING, INTENTS


def test_every_intent_has_a_branch_spec_and_prompt():
    assert set(BRANCH_SPECS) == set(INTENTS)
    assert set(BRANCH_PROMPTS) == set(INTENTS)
    for intent, spec in BRANCH_SPECS.items():
        assert spec.intent == intent
        assert spec.prompt == BRANCH_PROMPTS[intent]


def test_branch_prompt_mentions_its_own_tools():
    for intent, spec in BRANCH_SPECS.items():
        missing = [tool.name for tool in spec.tools if tool.name not in spec.prompt]
        assert missing == [], f"{intent} 分支提示词没提到这些工具：{missing}"


def test_branch_prompt_does_not_mention_foreign_tools():
    all_names = {tool.name for spec in BRANCH_SPECS.values() for tool in spec.tools}
    for intent, spec in BRANCH_SPECS.items():
        own = {tool.name for tool in spec.tools}
        leaked = [name for name in all_names - own if name in spec.prompt]
        assert leaked == [], f"{intent} 分支提示词提到了不该有的工具：{leaked}"


def test_booking_branch_keeps_card_confirmation_rule():
    """预约走「生成卡片 → 用户点确认」两步——这个产品约束必须留在提示词里。"""
    prompt = BRANCH_PROMPTS[INTENT_BOOKING]

    assert "propose_booking" in prompt
    assert "确认预约" in prompt
    # 旧版「AI 不能创建预约」的表述已被卡片流程取代，防止它偷偷回来
    assert "不能直接创建" not in prompt


def test_router_prompt_describes_all_intents():
    for intent in INTENTS:
        assert intent in ROUTER_PROMPT, f"路由提示词没写 {intent} 类"


def test_render_prompt_without_context_returns_base():
    base = BRANCH_PROMPTS[INTENT_BOOKING]

    assert render_prompt(base) == base
    assert render_prompt(base, None) == base


def test_render_prompt_appends_context_block():
    base = BRANCH_PROMPTS[INTENT_BOOKING]
    text = render_prompt(base, "当前时间：2026-12-13 23:30（周日）")

    assert text.startswith(base)
    assert "## 当前上下文" in text
    assert "2026-12-13 23:30" in text
