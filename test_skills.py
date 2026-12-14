"""教学技能包 (§6.1) 的测试: 渐进加载、正文读取与教练工具接入。"""

import unittest

from llmboard.coach_tools import build_registry
from llmboard.skills import SkillLibrary


class SkillLibraryTests(unittest.TestCase):

    def setUp(self):
        self.library = SkillLibrary()

    def test_lists_the_five_teaching_skills(self):
        names = self.library.names()
        for name in ("beginner-course-authoring", "guided-questioning", "graduated-hints",
                     "misconception-diagnosis", "transfer-and-review"):
            self.assertIn(name, names)

    def test_list_only_exposes_name_and_description(self):
        for item in self.library.list():
            self.assertEqual(sorted(item), ["description", "name"])
            self.assertTrue(item["description"])

    def test_body_is_loaded_on_demand(self):
        body = self.library.body("graduated-hints")
        self.assertIn("提示阶梯", body)
        self.assertIn("第一级", body.replace("1", "第一级"))

    def test_unknown_skill_is_missing(self):
        self.assertIsNone(self.library.get("no-such-skill"))

    def test_skill_carries_schema_and_cases(self):
        skill = self.library.get("beginner-course-authoring")
        self.assertIsNotNone(skill.file("schema.json"))
        self.assertTrue(skill.cases())
        case = skill.cases()[0]
        self.assertIn("id", case)
        self.assertIn("expect", case)


class SkillToolTests(unittest.TestCase):

    def test_load_tool_returns_the_full_skill(self):
        registry = build_registry(store=None, context=None, skills=SkillLibrary())
        tool = registry.get("load_teaching_skill")
        result = tool["handler"]({"name": "transfer-and-review"}, {"mode": "student"})
        self.assertEqual(result["name"], "transfer-and-review")
        self.assertIn("迁移题", result["body"])

    def test_load_tool_reports_unknown_skill(self):
        from llmboard.coach_store import CoachError
        registry = build_registry(store=None, context=None, skills=SkillLibrary())
        tool = registry.get("load_teaching_skill")
        with self.assertRaises(CoachError) as ctx:
            tool["handler"]({"name": "nope"}, {"mode": "student"})
        self.assertEqual(ctx.exception.code, "resource_missing")


if __name__ == "__main__":
    unittest.main()
