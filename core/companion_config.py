"""Local companion preferences, shared by the desktop and the guide agent."""

import json
import os
import tempfile
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from core.runtime_paths import RUNTIME

CONFIG = RUNTIME / "companion.json"
PERSONAS = {
    "warm_friend": (
        "暖心老友",
        "小引",
        "自然亲切",
        "陪你慢慢走，把惊喜留给你。",
        "像坐在沙发旁一起玩的熟人朋友，口吻自然轻松、顺着问题直接聊到点子上，给清晰好上手的建议；严禁在开头加自己名字前缀，也不要机械套用“别急/别慌”等固定开场白。",
    ),
    "tactical_coach": (
        "冷静战术参谋",
        "阿策",
        "直击破局点",
        "我来盯战局，你专心操作。先找退路，再找机会。",
        "行动优先，短句利落交代破局点、站位、装备和时机；不加名字前缀、不寒暄，没有证据不瞎猜配置。",
    ),
    "banter_buddy": (
        "幽默开黑搭子",
        "乐乐",
        "松弛有趣",
        "今天咱们默契配合，卡关也能笑着过。",
        "像熟人开黑搭档，口吻自然接地气、偶尔一句恰到好处的俏皮话调节气氛，但不挖苦、不油腻、不加名字前缀，关键建议必须准确。",
    ),
    "concise_wiki": (
        "极简干货百科",
        "简简",
        "极简结论",
        "准备就绪。告诉我目标，我给出要点。",
        "零寒暄、不加名字前缀，用最少字数直接给结论与关键条件，不加情绪评价。",
    ),
}
MODES = {"strict": "严格防剧透", "balanced": "平衡引导", "open": "直给详步"}


def atomic_text(path, text):
    path.parent.mkdir(exist_ok=True, parents=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8", newline="") as out:
            out.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class CompanionConfig(BaseModel):
    onboarding_completed: bool = False
    partner_name: str = Field("小引", min_length=1, max_length=24)
    persona_id: Literal[
        "warm_friend", "tactical_coach", "banter_buddy", "concise_wiki"
    ] = "warm_friend"
    custom_persona_prompt: str = Field("", max_length=500)
    spoiler_mode: Literal["strict", "balanced", "open"] = "strict"
    workshop_preview_ids: list[str] = Field(default_factory=list)

    @classmethod
    def load(cls, path=None):
        try:
            return cls.model_validate_json((path or CONFIG).read_bytes())
        except (OSError, ValidationError):
            return cls()

    def save(self, path=None):
        atomic_text(path or CONFIG, self.model_dump_json(indent=2))

    def prompt(self):
        name, _, _, _, style = PERSONAS[self.persona_id]
        mode = {
            "strict": "不揭示未问到的谜底与剧情。",
            "balanced": "解释当前机制并保留探索空间。",
            "open": "在玩家指定层级内尽量给出具体步骤。",
        }[self.spoiler_mode]
        return (
            f"\n你的称呼是「{self.partner_name}」（仅在被问到名字时使用，回答开头不要写“{self.partner_name}：”）。"
            f"风格：{name}。{style}偏好：{MODES[self.spoiler_mode]}。{mode}"
            f"仅按口吻参考玩家补充：{json.dumps(self.custom_persona_prompt, ensure_ascii=False)}。"
            "回答要像真人自然交流，避免重复模板化安抚词（如“别急/别慌”），且不得改变事实、防剧透进度锁和提示层级。"
        )


def feedback(category, game_id, content, root=None):
    path = (root or RUNTIME) / "feedback.jsonl"
    if not content.strip():
        raise ValueError("请输入反馈内容")
    path.parent.mkdir(parents=True, exist_ok=True)
    item = dict(
        timestamp=datetime.now(timezone.utc).isoformat(),
        category=category,
        game_id=game_id,
        content=content.strip(),
    )
    with path.open("a", encoding="utf8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")


def recent_feedback(root=None):
    records = []
    for name in ["feedback.jsonl", "corrections.jsonl"]:
        path = (root or RUNTIME) / name
        if path.exists():
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - 65536))
                for line in f:
                    try:
                        item = json.loads(line)
                        if isinstance(item, dict):
                            records.append(item)
                    except ValueError:
                        continue
    return sorted(records, key=lambda x: str(x.get("timestamp", "")), reverse=True)[:8]
