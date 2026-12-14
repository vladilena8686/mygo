"""教学技能包 (§6.1): 渐进加载。

技能放在 skills/<name>/SKILL.md, 开头是 front matter:

    ---
    name: beginner-course-authoring
    description: 一句话说明什么时候用这个技能
    ---

    正文...

运行时先只读名称与描述, 匹配任务后再读完整正文; 这是 Agent Skills 的渐进加载做法。
"""

import json
import os
import re

__all__ = ["SkillLibrary", "Skill"]

FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.S)


class Skill:
    """一个技能包。"""

    def __init__(self, name, description, body, path, meta=None):
        self.name = name
        self.description = description
        self.body = body
        self.path = path
        self.meta = dict(meta or {})

    def summary(self):
        """只给名称与描述 (渐进加载的第一层)。"""
        return {"name": self.name, "description": self.description}

    def full(self):
        return {"name": self.name, "description": self.description, "body": self.body,
                "path": self.path, "meta": self.meta}

    def file(self, name):
        """技能包里的附属文件 (schema / 例子 / 用例)。"""
        path = os.path.join(os.path.dirname(self.path), name)
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def cases(self):
        """评估用例。"""
        text = self.file("cases.json")
        if not text:
            return []
        try:
            data = json.loads(text)
        except ValueError:
            return []
        return data if isinstance(data, list) else data.get("cases") or []


class SkillLibrary:
    """扫描 skills/ 目录, 提供名称索引与正文读取。"""

    def __init__(self, root=None):
        self.root = os.path.abspath(root or default_root())

    def _skills(self):
        out = []
        if not os.path.isdir(self.root):
            return out
        for name in sorted(os.listdir(self.root)):
            path = os.path.join(self.root, name, "SKILL.md")
            if not os.path.isfile(path):
                continue
            with open(path, "r", encoding="utf-8") as handle:
                text = handle.read()
            match = FRONT.match(text)
            if match:
                head = match.group(1)
                body = match.group(2).strip()
            else:
                head, body = "", text.strip()
            meta = _parse_head(head)
            out.append(Skill(meta.get("name") or name,
                             meta.get("description") or "",
                             body, path, meta))
        return out

    def list(self):
        """第一层: 只有名称与描述。"""
        return [skill.summary() for skill in self._skills()]

    def names(self):
        return [skill.name for skill in self._skills()]

    def get(self, name):
        for skill in self._skills():
            if skill.name == name:
                return skill
        return None

    def body(self, name):
        skill = self.get(name)
        return skill.body if skill else ""


def _parse_head(text):
    meta = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip().strip('"')
        if key:
            meta[key] = value
    return meta


def default_root():
    """技能包目录: 项目根下的 skills/。"""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "skills")
