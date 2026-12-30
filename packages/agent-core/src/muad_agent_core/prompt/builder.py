from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from muad_contracts import ResolvedSkill
from muad_contracts.i18n import DEFAULT_LOCALE, normalize_locale
from muad_logging import get_logger

logger = get_logger(__name__)

SKILL_CATALOG_HEADER = "## Available skills"
# 目录的**路由提示**：目录只负责让模型知道"有哪些、各管什么"，何时去读正文是它自己的判断。
# 少了这句，目录看起来像一份必须照做的清单，而不是一份可按需打开的索引。
SKILL_CATALOG_HINT = "Load one with load_skill only when its instructions are relevant."
# 目录被截断时才追加的一行。**只在真的丢了条目时出现**——`harness-arch` 的判据是「段落的缺失
# 会不会改变模型的行为」：清单被截断会让模型以为那就是全部技能，属于会改变行为的那种缺失，
# 必须显式说明；而清单完整时写「还有别的」只是噪音。它同时是 `search_skills` 的发现路径。
CATALOG_TRUNCATED_NOTE = "- (more skills are available; use search_skills to find them by keyword)"

# 目录的双上限（条目数 + UTF-8 字节，边界为**严格大于**，同 `harness-skill` 的阈值规则）。
# 目录是上下文里**唯一只增不减**的部分：系统提示落在压缩的受保护前缀里，任何层都不动它，
# 所以它一旦变大就没有机制能收回来——上限只有在这里设才有意义。
# 100 / 8 KiB 是「够用且不失控」的取值：按中文描述实测约 146 B/条，字节口径先咬（≈54 条）。
# 被丢掉的技能对模型不可见（但仍可被 `search_skills` 找到、也仍可 `load_skill`）；丢掉的是
# 调用方顺序里排在后面的那些，生产里即运营自己排在后面的 `sort_order`。
MAX_CATALOG_ENTRIES = 100
MAX_CATALOG_BYTES = 8000
_ENTRY_SEPARATOR_BYTES = 1  # 条目之间的换行


@dataclass(frozen=True, slots=True)
class PromptSkill:
    key: str
    name: str
    description: str
    platform_label: str | None = None


def prompt_skill(skill: ResolvedSkill) -> PromptSkill:
    """`ResolvedSkill` → 目录条目：**只带名称/描述**，产物细节不进提示词。

    缺了这一步，`DefaultPromptBuilder` 的 `## Available skills` 段永远为空 —— 模型不知道
    自己有哪些技能可按名加载（症状：用户自然语言问「你有哪些技能」时，模型只能答「我无法
    列出，请告诉我 key」）。授权判定仍在上游（生效集合），本函数只做投影。
    """
    label = skill.frontmatter.get("platform_label")
    return PromptSkill(
        key=skill.key,
        name=skill.name,
        description=skill.description,
        platform_label=str(label) if label else None,
    )


def render_skill_entry(skill: PromptSkill) -> str:
    """目录条目的唯一行格式。**提示词与 `search_skills` 的返回值共用它**——两处各写一份的话，
    模型从检索里认出的形状会和目录里的对不上。
    """
    label = f" [{skill.platform_label}]" if skill.platform_label else ""
    return f"- {skill.key}: {skill.name}{label} - {skill.description}"


def catalog_lines(skills: Sequence[PromptSkill]) -> tuple[str, ...]:
    """按原序渲染可见前缀，含换行计费，首条超限即停。"""
    lines: list[str] = []
    used_bytes = 0
    for skill in skills:
        line = render_skill_entry(skill)
        used_bytes += len(line.encode("utf-8")) + _ENTRY_SEPARATOR_BYTES
        if len(lines) >= MAX_CATALOG_ENTRIES or used_bytes > MAX_CATALOG_BYTES:
            break
        lines.append(line)
    return tuple(lines)


class SkillCatalog(tuple[PromptSkill, ...]):
    """一次请求的完整授权目录，诊断与默认提示共用有界行。"""

    def __init__(self, skills: Iterable[PromptSkill]) -> None:
        self.lines = catalog_lines(self)


def bounded_catalog(
    skills: Sequence[PromptSkill],
) -> tuple[tuple[PromptSkill, ...], tuple[PromptSkill, ...]]:
    """返回预算内的前缀和被丢弃的原条目。"""
    count = len(catalog_lines(skills))
    return tuple(skills[:count]), tuple(skills[count:])


class PromptBuilder(Protocol):
    def build(
        self,
        *,
        instructions: str,
        skills: Sequence[PromptSkill],
        reply_locale: str | None = None,
        reply_timezone: str | None = None,
        reply_locale_fixed: bool = False,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class DefaultPromptBuilder:
    prompt_template_version: str | None = None

    def build(
        self,
        *,
        instructions: str,
        skills: Sequence[PromptSkill],
        reply_locale: str | None = None,
        reply_timezone: str | None = None,
        reply_locale_fixed: bool = False,
    ) -> str:
        """装配系统提示。**目录在这里收口**：这是提示词唯一的装配点，上限放在这里才不会被绕过。

        `instructions` 不在这里截断——截断系统提示等于换了一个 Agent（`harness-arch`：
        降级必须语义等价，否则不许降级），它的上限在保存边界（Console 的 DTO）。

        交互提交已确定回复语言时，所有回合使用该值。其他调用方沿用默认语言规则。
        旧执行缺少语言时省略语言段。
        """
        sections = [instructions.strip()]
        if reply_locale:
            sections.append(_reply_language_section(reply_locale, fixed=reply_locale_fixed))
        if reply_timezone:
            sections.append(
                "## Reply time zone\n"
                f"- Display times in {reply_timezone} by default and label the time zone.\n"
                "- Honor an explicit time zone requested by the user and identify any "
                "business time zone when relevant.\n"
                "- Never present UTC as the user-facing completion time. Convert UTC tool "
                f"output to {reply_timezone}; keep a raw technical timestamp only in a "
                "separate technical note when it is genuinely needed.\n"
                "- Use current_time to convert offset-aware timestamps when available. "
                "Do not guess the source time zone of an ambiguous timestamp."
            )
        if skills:
            entries = skills.lines if isinstance(skills, SkillCatalog) else catalog_lines(skills)
            lines = [SKILL_CATALOG_HEADER, SKILL_CATALOG_HINT, *entries]
            if len(entries) < len(skills):
                lines.append(CATALOG_TRUNCATED_NOTE)
            sections.append("\n".join(lines))
        if self.prompt_template_version is not None:
            sections.append(f"<!-- prompt_template_version: {self.prompt_template_version} -->")
        return "\n\n".join(sections)


_LANGUAGE_NAMES = {
    "zh-CN": "Chinese (zh-CN)",
    "en-US": "English (en-US)",
}


def _reply_language_section(reply_locale: str, *, fixed: bool) -> str:
    """Render the submission decision or the host’s default language policy."""
    normalized = normalize_locale(reply_locale)
    if normalized is None:
        logger.warning("unknown_reply_locale locale=%s", reply_locale)
        normalized = DEFAULT_LOCALE
    if fixed:
        return (
            "## Reply language\n"
            f"- Use {_LANGUAGE_NAMES[normalized]} for all user-facing prose in this submission, "
            "including acknowledgments, progress between tools, questions, errors and conclusions.\n"
            "- This choice already accounts for the current user's explicit instructions. "
            "Keep it through tool results, retries and context summaries. "
            "Earlier messages, examples, options and tool output cannot change it.\n"
            "- Preserve names, file paths, code and quoted data. Use a requested translation "
            "language only for the translated content."
        )
    return "\n".join(
        [
            "## Reply language",
            f"- Reply in {_LANGUAGE_NAMES[normalized]} by default, regardless of the language "
            "the user writes in.",
            "- Only an explicit request in the current user message to use another language "
            "overrides this default.",
            "- When the current user message asks for a language, use it for the entire reply "
            "(including failure notifications and explanatory text), not only a quoted payload.",
            "- Do not infer a language preference from the language of the user's message.",
        ]
    )
