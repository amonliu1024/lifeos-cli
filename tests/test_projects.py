import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from lifeos_projects.cooper import add_resource, delete_resource, list_resources
from lifeos_projects.groups import add_group, delete_group, list_groups
from lifeos_projects.manifest import ProjectManifestError, load_manifest, normalize_manifest
from lifeos_config.core import default_payload, normalize_config
from lifeos_projects.catalog import discover_projects, init_project


def manifest(**overrides):
    payload = {
        "schema_version": 1,
        "project_key": "synthetic-project",
        "name": "合成项目",
        "aliases": ["Synthetic"],
        "scope": "project",
        "status": "active",
        "sources": {
            "dchat": {"groups": [{
                    "vid": "123456",
                    "name": "合成项目群",
                    "description": "项目核心协作群",
                }]},
            "cooper": {"resources": [{
                    "link": "https://cooper.didichuxing.com/docs2/sheet/123456",
                    "name": "需求大盘",
                    "description": "项目需求总入口",
                }]},
        },
    }
    payload.update(overrides)
    return payload


class ProjectManifestTest(unittest.TestCase):
    def test_exact_contract_round_trips(self):
        self.assertEqual(manifest(), normalize_manifest(manifest()))

    def test_underscore_scope_is_rejected(self):
        with self.assertRaisesRegex(ProjectManifestError, "project-group"):
            normalize_manifest(manifest(scope="project_group"))

    def test_alias_cannot_repeat_the_canonical_name(self):
        with self.assertRaisesRegex(ProjectManifestError, "项目 name"):
            normalize_manifest(manifest(aliases=["合成项目"]))

    def test_unknown_fields_are_rejected_at_every_level(self):
        payload = manifest(content_scope="project")
        with self.assertRaisesRegex(ProjectManifestError, "未知字段"):
            normalize_manifest(payload)
        payload = manifest()
        payload["sources"]["dchat"]["groups"][0]["since"] = "2026-01-01"
        with self.assertRaisesRegex(ProjectManifestError, "未知字段"):
            normalize_manifest(payload)

    def test_cooper_must_be_an_internal_cooper_link(self):
        for link in (
            "https://example.com/sheet/123",
            "https://cooper.evil-didichuxing.com/phish",
        ):
            with self.subTest(link=link):
                payload = manifest()
                payload["sources"]["cooper"]["resources"][0]["link"] = link
                with self.assertRaisesRegex(ProjectManifestError, "Cooper"):
                    normalize_manifest(payload)

    def test_directory_input_reads_fixed_manifest_name(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lifeos-project.json"
            path.write_text(json.dumps(manifest(), ensure_ascii=False), encoding="utf-8")
            self.assertEqual("synthetic-project", load_manifest(directory)["project_key"])

    def test_status_is_required_and_only_active_or_archived(self):
        with self.assertRaisesRegex(ProjectManifestError, "status"):
            normalize_manifest(manifest(status="paused"))
        payload = manifest()
        del payload["status"]
        with self.assertRaisesRegex(ProjectManifestError, "缺少字段：status"):
            normalize_manifest(payload)

    def test_unknown_schema_is_rejected(self):
        with self.assertRaisesRegex(ProjectManifestError, "schema_version 必须为 1"):
            normalize_manifest(manifest(schema_version=2))


class ProjectCatalogTest(unittest.TestCase):
    def config(self, root: Path):
        payload = default_payload()
        payload["modules"]["projects"]["roots"] = [str(root)]
        return normalize_config(payload, root / "config.json", exists=True)

    def write_manifest(self, root: Path, key: str, name: Optional[str] = None):
        root.mkdir(parents=True, exist_ok=True)
        payload = manifest(
            project_key=key,
            name=name or key,
            aliases=[],
            sources={"dchat": {"groups": []}, "cooper": {"resources": []}},
        )
        (root / "lifeos-project.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def test_discovers_new_and_nested_projects_without_work_registration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(root / "one", "one")
            self.write_manifest(root / "group" / "child", "child")
            catalog = discover_projects(self.config(root))
            self.assertEqual(["child", "one"], sorted(catalog.by_key))
            self.assertFalse(catalog.findings)

    def test_duplicate_project_key_is_isolated_from_other_projects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(root / "one", "duplicate")
            self.write_manifest(root / "two", "duplicate")
            self.write_manifest(root / "healthy", "healthy")
            catalog = discover_projects(self.config(root))
            self.assertEqual(["healthy"], list(catalog.by_key))
            self.assertEqual("key_conflict", catalog.hard_findings[0].code)

    def test_invalid_manifest_does_not_hide_valid_projects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_manifest(root / "healthy", "healthy")
            invalid = root / "invalid"
            invalid.mkdir()
            (invalid / "lifeos-project.json").write_text("{}", encoding="utf-8")
            catalog = discover_projects(self.config(root))
            self.assertEqual(["healthy"], list(catalog.by_key))
            self.assertEqual("invalid_manifest", catalog.hard_findings[0].code)

    def test_checkouts_are_found_beside_manifests_without_worktrees_or_excluded_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.write_manifest(root / "one", "one")
            for path in ("one/app/.git", "loose/.git", "one/node_modules/dependency/.git"):
                (root / path).mkdir(parents=True)
            (root / "one" / "app-worktree").mkdir()
            (root / "one" / "app-worktree" / ".git").write_text("gitdir: ../app/.git\n", encoding="utf-8")
            catalog = discover_projects(self.config(root))
            self.assertEqual(
                (str(root / "loose"), str(root / "one" / "app")), catalog.repositories
            )

    def test_overlapping_discovery_roots_do_not_duplicate_one_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "group"
            self.write_manifest(child / "project", "one")
            payload = default_payload()
            payload["modules"]["projects"]["roots"] = [str(root), str(child)]
            config = normalize_config(payload, root / "config.json", exists=True)
            catalog = discover_projects(config)
            self.assertEqual(["one"], list(catalog.by_key))
            self.assertFalse(catalog.findings)


class ProjectInitTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.existing = self.root / "existing"
        self.existing.mkdir()
        (self.existing / "lifeos-project.json").write_text(
            json.dumps(manifest(project_key="existing", status="archived")), encoding="utf-8"
        )
        self.target = self.root / "new-project"
        self.target.mkdir()

    def catalog(self, *roots):
        payload = default_payload()
        payload["modules"]["projects"]["roots"] = [str(item) for item in roots or (self.root,)]
        return discover_projects(normalize_config(payload, self.root / "config.json", exists=True))

    def test_created_manifest_defaults_to_the_directory_name_and_is_discovered(self):
        init_project(self.catalog(), self.target, name="新项目", aliases=["New"])
        project = self.catalog().by_key["new-project"]
        self.assertEqual(
            ("新项目", ("New",), "project", "active"),
            (project.name, project.aliases, project.scope, project.status),
        )
        self.assertEqual({"dchat": {"groups": []}, "cooper": {"resources": []}}, project.sources)

    def test_existing_manifest_is_never_replaced(self):
        path = self.existing / "lifeos-project.json"
        before = path.read_bytes()
        with self.assertRaisesRegex(ProjectManifestError, "已存在"):
            init_project(self.catalog(), self.existing, name="另一个", project_key="another")
        self.assertEqual(before, path.read_bytes())

    def test_refused_input_leaves_no_file(self):
        missing = self.root / "missing"
        cases = (
            ("project_key 已被使用", self.catalog(), {"name": "新项目", "project_key": "existing"}),
            ("已被 existing 使用", self.catalog(), {"name": "合成项目"}),
            ("已被 existing 使用", self.catalog(), {"name": "新项目", "aliases": ["synthetic"]}),
            ("kebab-case", self.catalog(), {"name": "新项目", "project_key": "New_Project"}),
            ("没有扫描完整", self.catalog(self.root, missing), {"name": "新项目"}),
        )
        for message, catalog, arguments in cases:
            with self.subTest(message=message, arguments=arguments):
                with self.assertRaisesRegex(ProjectManifestError, message):
                    init_project(catalog, self.target, **arguments)
                self.assertEqual([], os.listdir(self.target))
        with self.assertRaisesRegex(ProjectManifestError, "目录不存在"):
            init_project(self.catalog(), missing, name="新项目")
        self.assertFalse(missing.exists())


class ProjectGroupsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for key in ("alpha", "beta"):
            (self.root / key).mkdir()
            self.path(key).write_text(
                json.dumps(manifest(project_key=key, name=key, aliases=[]), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    def path(self, key):
        return self.root / key / "lifeos-project.json"

    def catalog(self):
        payload = default_payload()
        payload["modules"]["projects"]["roots"] = [str(self.root)]
        return discover_projects(normalize_config(payload, self.root / "config.json", exists=True))

    def test_shared_group_is_one_row_and_filters_keep_every_project(self):
        add_group(self.catalog(), "beta", vid="789", name="Release 群", description="发布协作")
        rows = list_groups(self.catalog())
        self.assertEqual(["789", "123456"], [row["vid"] for row in rows])
        self.assertEqual(["alpha", "beta"], [item["project_key"] for item in rows[1]["projects"]])
        self.assertEqual(["123456"], [row["vid"] for row in list_groups(self.catalog(), project_key="alpha")])
        self.assertEqual(["789"], [row["vid"] for row in list_groups(self.catalog(), query="release")])
        self.assertEqual([], list_groups(self.catalog(), query="7"))
        with self.assertRaisesRegex(ProjectManifestError, "没有找到项目：gamma"):
            list_groups(self.catalog(), project_key="gamma")

    def test_archived_project_keeps_its_groups_but_is_no_longer_collected(self):
        self.path("alpha").write_text(
            json.dumps(manifest(project_key="alpha", name="alpha", aliases=[], status="archived")),
            encoding="utf-8",
        )
        catalog = self.catalog()
        self.assertEqual(["beta"], [item.project_key for item in catalog.active_projects])
        self.assertEqual(["beta"], [item["project_key"] for item in list_groups(catalog)[0]["projects"]])
        self.assertEqual([], list_groups(catalog, project_key="alpha"))
        with self.assertRaisesRegex(ProjectManifestError, "已归档"):
            add_group(catalog, "alpha", vid="789", name="新群", description="协作")

    def test_add_then_delete_restores_the_file_and_its_mode(self):
        os.chmod(self.path("alpha"), 0o640)
        before = self.path("alpha").read_bytes()
        add_group(self.catalog(), "alpha", vid="789", name="新群", description="协作")
        groups = load_manifest(self.path("alpha"))["sources"]["dchat"]["groups"]
        self.assertEqual({"vid": "789", "name": "新群", "description": "协作"}, groups[-1])
        self.assertEqual("新群", delete_group(self.catalog(), "alpha", vid="789")["name"])
        self.assertEqual(before, self.path("alpha").read_bytes())
        self.assertEqual(0o640, stat.S_IMODE(self.path("alpha").stat().st_mode))
        self.assertEqual(["lifeos-project.json"], os.listdir(self.root / "alpha"))

    def test_rejected_changes_leave_the_file_untouched(self):
        before = self.path("alpha").read_bytes()
        catalog = self.catalog()
        with self.assertRaisesRegex(ProjectManifestError, "已登记"):
            add_group(catalog, "alpha", vid="123456", name="重复", description="重复")
        with self.assertRaisesRegex(ProjectManifestError, "非空字符串"):
            add_group(catalog, "alpha", vid="789", name="新群", description=" ")
        with self.assertRaisesRegex(ProjectManifestError, "没有登记这个群：789"):
            delete_group(catalog, "alpha", vid="789")
        self.assertEqual(before, self.path("alpha").read_bytes())

    def test_delete_names_the_projects_that_do_declare_the_group(self):
        add_group(self.catalog(), "beta", vid="789", name="新群", description="协作")
        with self.assertRaisesRegex(ProjectManifestError, "登记它的项目：beta"):
            delete_group(self.catalog(), "alpha", vid="789")

    def test_group_can_be_added_to_a_manifest_without_a_dchat_source(self):
        self.path("alpha").write_text(
            json.dumps(manifest(project_key="alpha", name="alpha", aliases=[], sources={})), encoding="utf-8"
        )
        add_group(self.catalog(), "alpha", vid="789", name="新群", description="协作")
        self.assertEqual("789", load_manifest(self.path("alpha"))["sources"]["dchat"]["groups"][0]["vid"])

    def test_concurrent_adds_to_one_project_are_all_kept(self):
        catalog = self.catalog()
        vids = [str(1000 + index) for index in range(12)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda vid: add_group(catalog, "alpha", vid=vid, name=vid, description="协作"), vids))
        groups = load_manifest(self.path("alpha"))["sources"]["dchat"]["groups"]
        self.assertEqual({"123456", *vids}, {item["vid"] for item in groups})


class ProjectCooperTest(unittest.TestCase):
    LINK = "https://cooper.didichuxing.com/docs2/sheet/789?sheetId=MODOC"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for key, status in (("alpha", "active"), ("beta", "archived")):
            (self.root / key).mkdir()
            self.path(key).write_text(
                json.dumps(
                    manifest(project_key=key, name=key, aliases=[], status=status, sources={}),
                    ensure_ascii=False, indent=2,
                ) + "\n",
                encoding="utf-8",
            )

    def path(self, key):
        return self.root / key / "lifeos-project.json"

    def catalog(self):
        payload = default_payload()
        payload["modules"]["projects"]["roots"] = [str(self.root)]
        return discover_projects(normalize_config(payload, self.root / "config.json", exists=True))

    def add(self, key, link=LINK, name="需求大盘", description="需求总入口"):
        return add_resource(self.catalog(), key, link=link, name=name, description=description)

    def test_added_entry_is_listed_by_project_name_id_and_link(self):
        self.assertEqual([], self.add("alpha")["other_projects"])
        self.assertEqual(["alpha"], self.add("beta", name="Plan")["other_projects"])
        def keys(**filters):
            return [row["project_key"] for row in list_resources(self.catalog(), **filters)]
        self.assertEqual(["alpha", "beta"], keys())
        self.assertEqual(["alpha"], keys(project_key="alpha"))
        self.assertEqual(["beta"], keys(query="plan"))
        self.assertEqual(["alpha", "beta"], keys(query="789"))
        self.assertEqual(["alpha", "beta"], keys(query=self.LINK))
        with self.assertRaisesRegex(ProjectManifestError, "没有找到项目：gamma"):
            keys(project_key="gamma")

    def test_delete_removes_only_the_named_project_and_link(self):
        self.add("alpha")
        self.add("alpha", link="https://cooper.didichuxing.com/didocs/456", name="整体计划")
        self.add("beta")
        removed = delete_resource(self.catalog(), "alpha", link=self.LINK)
        self.assertEqual(("需求大盘", ["beta"]), (removed["name"], removed["other_projects"]))
        self.assertEqual(
            [("alpha", "整体计划"), ("beta", "需求大盘")],
            [(row["project_key"], row["name"]) for row in list_resources(self.catalog())],
        )

    def test_rejected_changes_leave_the_file_untouched(self):
        self.add("alpha")
        before = self.path("alpha").read_bytes()
        for message, arguments in (
            ("已登记", {}),
            ("Cooper", {"link": "https://example.com/sheet/1"}),
            ("非空字符串", {"link": "https://cooper.didichuxing.com/didocs/456", "description": " "}),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ProjectManifestError, message):
                self.add("alpha", **arguments)
        with self.assertRaisesRegex(ProjectManifestError, "登记它的项目：alpha"):
            delete_resource(self.catalog(), "beta", link=self.LINK)
        self.assertEqual(before, self.path("alpha").read_bytes())


if __name__ == "__main__":
    unittest.main()
