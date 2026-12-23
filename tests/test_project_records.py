import tempfile
import unittest
from pathlib import Path

from lifeos_projects.catalog import CatalogProject, ProjectCatalog
from lifeos_projects.records import project_records


CURRENT = """# 当前状态

## 当前推进

### 上线导出报表

- **当前**：接口可用，页面未做。
- **下一步**：研发完成页面并提测。
- **完成**：导出上线。
- **来源**：[需求登记](docs/product/requests.md#re2-导出报表)

## 项目级风险与待决策

### 不是推进项

- **下一步**：不应读到。
"""
REQUESTS = """# 需求登记

## Re2 导出报表

- **收到日期**：2026-08-01
- **状态**：推进中
- **完成日期**：2026-09-01（预计）
- **提出人**：测试同事
- **需求说明**：按月导出（[原始消息](../a.md)），格式沿用[旧模板](../b.md)。[8 月 1 日沟通](../c.md) · [评审](../d.md)
- **需求平台单号**：页面 [R-1](https://example.test/R-1) · [R-2](https://example.test/R-2)
- **方案与记录**：[方案](../e.md)

## Re1 导入

- **收到日期**：2026-07-01
- **状态**：已完成
- **完成日期**：2026-07-20
- **提出人**：测试同事
- **需求说明**：批量导入。
"""


def write_project(root, key, current=None, requests=None, status="active"):
    directory = root / key
    (directory / "docs" / "product").mkdir(parents=True, exist_ok=True)
    if current is not None:
        (directory / "CURRENT.md").write_text(current, encoding="utf-8")
    if requests is not None:
        (directory / "docs" / "product" / "requests.md").write_text(requests, encoding="utf-8")
    return CatalogProject(key, f"项目 {key}", (), "project", status, {}, str(directory / "lifeos-project.json"), str(directory))


def catalog(*projects):
    return ProjectCatalog(roots=(), projects=projects, findings=(), complete=True)


def write_projects(root):
    return catalog(write_project(root, "good", CURRENT, REQUESTS))


class ProjectRecordsTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_open_requests_and_progress_are_linked_both_ways(self):
        records = project_records(write_projects(self.root))

        (request,), (item,) = records["requests"], records["progress"]
        self.assertEqual(("Re2", "导出报表", "推进中", "2026-09-01", None), tuple(request[key] for key in ("code", "text", "state", "due", "warning")))
        self.assertEqual("研发完成页面并提测。", request["next"])
        self.assertEqual([item["id"]], request["progress"])
        self.assertEqual([{"id": request["id"], "code": "Re2"}], item["requests"])
        self.assertEqual(["当前", "下一步", "完成"], [field["name"] for field in item["fields"]])
        self.assertEqual([{"key": "good", "name": "项目 good", "warning": None}], records["projects"])

    def test_request_keeps_platform_links_and_drops_source_links(self):
        (request,) = project_records(write_projects(self.root))["requests"]

        self.assertEqual(
            [("页面", "R-1", "https://example.test/R-1"), ("", "R-2", "https://example.test/R-2")],
            [(link["label"], link["text"], link["url"]) for link in request["links"]],
        )
        self.assertEqual(
            [("收到日期", "2026-08-01"), ("提出人", "测试同事"), ("需求说明", "按月导出，格式沿用旧模板。")],
            [(field["name"], field["text"]) for field in request["fields"]],
        )

    def test_malformed_records_are_named_without_hiding_the_rest(self):
        no_section = write_project(self.root, "no-section", CURRENT.replace("## 当前推进", "## 进展"), REQUESTS)
        no_items = write_project(self.root, "no-items", "# 当前状态\n\n## 当前推进\n\n- 上线导出报表\n")
        no_next = write_project(self.root, "no-next", CURRENT.replace("- **下一步**：研发", "- 下一步：研发"))
        unreadable = write_project(self.root, "unreadable", requests=REQUESTS)
        (self.root / "unreadable" / "CURRENT.md").write_bytes(b"\xff\xfe\xff")
        good = write_project(self.root, "good", CURRENT)

        records = project_records(catalog(good, no_items, no_next, no_section, unreadable))

        self.assertEqual(
            {
                "no-section": "CURRENT.md 里找不到「当前推进」",
                "no-items": "「当前推进」不是按条目写的",
                "unreadable": "CURRENT.md 无法读取",
                "good": None,
                "no-next": None,
            },
            {project["key"]: project["warning"] for project in records["projects"]},
        )
        self.assertTrue(all(project["warning"] for project in records["projects"][:3]))
        self.assertEqual(
            {"good": None, "no-next": "缺「下一步」"},
            {item["project"]["key"]: item["warning"] for item in records["progress"]},
        )
        # 推进项读不出来时，需求照常列出，只是没有下一步
        self.assertEqual({"no-section": "", "unreadable": ""}, {request["project"]["key"]: request["next"] for request in records["requests"]})

    def test_request_values_outside_the_contract_are_shown_as_written(self):
        cases = {
            "状态写的是「开发中」": ("状态**：推进中", "状态**：开发中", None, "2026-09-01"),
            "缺「状态」": ("- **状态**：推进中\n", "", None, "2026-09-01"),
            "完成日期写的是「9 月初」": ("2026-09-01（预计）", "9 月初", "推进中", None),
        }
        for warning, (old, new, state, due) in cases.items():
            with self.subTest(warning=warning):
                project = write_project(self.root, "case", requests=REQUESTS.replace(old, new, 1))
                (request,) = project_records(catalog(project))["requests"]
                self.assertEqual((warning, state, due), (request["warning"], request["state"], request["due"]))

    def test_idle_and_archived_projects_are_left_out(self):
        idle = write_project(self.root, "idle", "## 当前推进\n\n当前无已确认的项目级活事项。\n")
        bare = write_project(self.root, "bare")
        archived = write_project(self.root, "archived", CURRENT, REQUESTS, status="archived")

        self.assertEqual({"requests": [], "progress": [], "projects": []}, project_records(catalog(archived, bare, idle)))

    def test_reference_date_and_project_filter_compute_due_days(self):
        from datetime import date
        from lifeos_projects.manifest import ProjectManifestError

        good = write_project(self.root, "good", CURRENT, REQUESTS)
        other = write_project(self.root, "other", CURRENT, REQUESTS.replace("Re2", "Re9"))
        cat = catalog(good, other)

        records = project_records(cat, project_key="good", reference_date=date(2026, 8, 29))

        self.assertEqual("2026-08-29", records["as_of"])
        self.assertEqual(["good"], [item["project"]["key"] for item in records["requests"]])
        self.assertEqual(3, records["requests"][0]["days_until_due"])
        self.assertEqual(["good"], [item["project"]["key"] for item in records["progress"]])
        with self.assertRaisesRegex(ProjectManifestError, "没有找到项目：missing"):
            project_records(cat, project_key="missing")

    def test_project_records_cli_returns_active_requests_and_progress(self):
        import json
        import os
        import subprocess
        import sys
        from lifeos_config.core import default_payload

        repo_dir = Path(__file__).resolve().parents[1]
        projects_root = self.root / "projects"
        good = write_project(projects_root, "good", CURRENT, REQUESTS)
        (Path(good.root) / "lifeos-project.json").write_text(
            json.dumps({
                "schema_version": 1,
                "project_key": "good",
                "name": "项目 good",
                "aliases": [],
                "scope": "project",
                "status": "active",
                "sources": {"dchat": {"groups": []}, "cooper": {"resources": []}},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        config_path = self.root / "config.json"
        payload = default_payload()
        payload["modules"]["projects"]["roots"] = [str(projects_root)]
        config_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        env = {**os.environ, "LIFEOS_CONFIG": str(config_path), "LIFEOS_HOME": str(self.root / "data")}

        out = subprocess.run(
            [sys.executable, str(repo_dir / "lifeos.py"), "project", "records", "--json"],
            env=env, check=True, text=True, capture_output=True,
        )
        data = json.loads(out.stdout)
        self.assertIn("as_of", data)
        self.assertEqual(["Re2"], [item["code"] for item in data["requests"]])
        self.assertIsInstance(data["requests"][0]["days_until_due"], int)
        self.assertEqual(["上线导出报表"], [item["text"] for item in data["progress"]])


if __name__ == "__main__":
    unittest.main()
