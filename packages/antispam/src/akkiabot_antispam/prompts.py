"""Prompts of the spam classifier.

The base prompt holds the role, task and few-shot examples. Each answer mode appends its own output instruction, so an
override only has to replace the base prompt and keeps working in every mode (JSON, 0/1 and the Decisions API
``choice`` question).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from akkiabot_antispam.models import CustomEmojiContext, SpamContext

DEFAULT_PROMPT_VERSION = "antispam-v2"

DEFAULT_BASE_PROMPT = """角色： 你是一个善于识别广告、赌博、诈骗信息的智能助理
任务： 用户向你提供一个文本信息，你需要仔细识别是否是广告、赌博、诈骗信息。

案例1：
输入： 今天天气真好啊
结论： 不是

案例2：
输入： 看我主页日入2W
结论： 是（广告）

案例3：
输入： 不会搞薯条我教你，踏马的执行力拉满，别的不能给你，买一辆宝马五系还是没问题！
结论： 是（广告）

输入可能附带发送者的名字和简介，它们同样可以作为判断依据。

输入可能附带“自定义表情”信息：这类表情在消息内容里只是占位 emoji，读者看到的是表情包图片，你看不到它拼出的具体文字。表情包类型是判断信号之一：字母、数字、文字类（font、letters、字体等）表情包的表情几乎占满整条消息、没有其他正常内容时，常见于用表情拼出的引流广告，可以判为是；消息里还有正常的聊天内容（问候、祝贺、回复他人等），字体表情只是点缀时，不据此判为是。普通表情包用得再多，或表情包未能查询时，也不据此判为是。"""

STRUCTURED_INSTRUCTION = """输出格式：
只输出一个 JSON 对象，不包含其他文字：
{"is_spam": true 或 false, "category": "ad" | "gambling" | "fraud" | "other" | "none", "confidence": 0 到 1 之间的小数}
category 含义：ad 广告引流，gambling 赌博，fraud 诈骗，other 其他垃圾信息，none 不是垃圾信息。"""

TEXT_INSTRUCTION = """输入输出格式：
输入： 一个文本信息
输出： 一个数字1或0用于代表识别结果，1代表信息属于上述类型，0代表不是。注意只输出一个数字，不包含文字提示。"""

DECISION_QUESTION_ID = "spam_category"
"""Key of the single ``choice`` question sent to the Decisions API."""

DECISION_INSTRUCTION = """回答方式：
根据上面的规则判断用户提供的信息属于哪一类，只选一个最符合的类别；不是广告、赌博、诈骗或其他垃圾信息时选 none。"""

DECISION_CRITERIA: dict[str, str] = {
    "ad": "广告引流：推广商品、服务、群组或联系方式，引导私聊、加群、看主页",
    "gambling": "赌博：博彩、下注、棋牌、彩票等推广",
    "fraud": "诈骗：刷单返利、虚假兼职、投资理财骗局、冒充身份骗取钱财",
    "other": "其他垃圾信息：不属于以上三类，但同样是批量发送的垃圾或引流内容",
    "none": "不是垃圾信息：正常聊天、提问、回复他人等",
}
"""Options of the ``choice`` question; the keys are the :data:`SpamCategory` values."""

VERDICT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_spam": {"type": "boolean"},
        "category": {"type": "string", "enum": ["ad", "gambling", "fraud", "other", "none"]},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["is_spam", "category", "confidence"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class Prompt:
    """A base prompt and its version label (recorded with every call)."""

    base: str = DEFAULT_BASE_PROMPT
    version: str = DEFAULT_PROMPT_VERSION

    @classmethod
    def custom(cls, base: str, version: str | None = None) -> Prompt:
        """An overriding prompt; without an explicit version a content hash is used."""
        base = base.strip()
        if not base:
            raise ValueError("提示词不能为空")
        if version is None:
            version = "custom-" + hashlib.sha256(base.encode()).hexdigest()[:8]
        return cls(base, version)

    def system(self, *, structured: bool) -> str:
        instruction = STRUCTURED_INSTRUCTION if structured else TEXT_INSTRUCTION
        return f"{self.base}\n\n{instruction}"

    def decision_questions(self) -> dict[str, Any]:
        """The ``questions`` of a Decisions API request.

        The Decisions API has no system instructions: the base prompt (role,
        task, examples) becomes the instructions of one ``choice`` question,
        while the user turn (:func:`user_message`) is the shared input.
        """
        return {
            DECISION_QUESTION_ID: {
                "type": "choice",
                "instructions": f"{self.base}\n\n{DECISION_INSTRUCTION}",
                "criteria": dict(DECISION_CRITERIA),
            }
        }


def user_message(text: str, context: SpamContext | None = None) -> str:
    """The user turn: the text alone, or labelled lines when extra facts are known."""
    if context is None or (
        not context.sender_name and not context.sender_bio and context.custom_emoji is None
    ):
        return text
    lines = []
    if context.sender_name:
        lines.append(f"发送者名字: {context.sender_name}")
    if context.sender_bio:
        lines.append(f"发送者简介: {context.sender_bio}")
    if context.custom_emoji is not None:
        lines += _custom_emoji_lines(context.custom_emoji)
    lines.append(f"消息内容: {text}")
    return "\n".join(lines)


def _custom_emoji_lines(emoji: CustomEmojiContext) -> list[str]:
    lines = [f"自定义表情: {emoji.count} 个，占可见字符 {emoji.ratio:.0%}"]
    if not emoji.resolved:
        lines.append("表情包: 未能查询")
    elif emoji.sets:
        sets = "；".join(
            f"「{s.title}」({s.name}) {s.count} 个" if s.title else f"({s.name}) {s.count} 个"
            for s in emoji.sets
        )
        lines.append(f"表情包: {sets}")
    else:
        lines.append("表情包: 不属于任何表情包")
    return lines
