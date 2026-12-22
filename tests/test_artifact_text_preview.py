import json

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_board_actions import ServiceCase

from agent_handoff.service import PREVIEW_MAX_BYTES
from agent_handoff.views import _artifact_actions


class ArtifactTextActionsTest(ServiceCase):
    def test_artifact_actions_classify_text_extensions_and_kinds(self):
        text_exts = (".md", ".markdown", ".txt", ".diff", ".patch", ".json", ".log", ".yaml", ".yml", ".MD", ".YAML")
        for ext in text_exts:
            self.assertEqual(_artifact_actions(f"file{ext}", "data_file", []), ["open_text", "download"], ext)

        text_kinds = ("plan", "research_note", "verdict", "doc_update", "diff")
        for kind in text_kinds:
            self.assertEqual(_artifact_actions("output.out", kind, []), ["open_text", "download"], kind)
            self.assertEqual(
                _artifact_actions("output", kind, [{"page": "1"}]),
                ["open_text", "download", "view_cells"],
                kind,
            )

        # CSV keeps open_csv and never gets open_text, even with a text-like kind.
        self.assertEqual(_artifact_actions("table.csv", "plan", []), ["open_csv", "download"])
        self.assertEqual(_artifact_actions("TABLE.CSV", "data_file", [{"cell": "A1"}]), ["open_csv", "download", "view_cells"])

        # Non-CSV, non-text artifacts only get download (and view_cells if anchored).
        self.assertEqual(_artifact_actions("archive.tar.gz", "data_file", []), ["download"])
        self.assertEqual(_artifact_actions("image.png", "data_file", [{"box": "1"}]), ["download", "view_cells"])

    def test_card_detail_includes_open_text_for_text_artifacts(self):
        task, _ = self.make_card()
        plan_path = self.tmp / "plan.out"
        plan_path.write_text("# Step 1\n", encoding="utf-8")
        self.seed.add_artifact(task, plan_path, "plan", name="plan.out")

        log_path = self.tmp / "run.LOG"
        log_path.write_text("ok\n", encoding="utf-8")
        self.seed.add_artifact(task, log_path, "data_file", name="run.LOG", anchors=[{"line": "1"}])

        bin_path = self.tmp / "data.bin"
        bin_path.write_bytes(b"\x01\x02\x03")
        self.seed.add_artifact(task, bin_path, "data_file", name="data.bin")

        detail = self.result("GET", f"/api/tasks/{task}")
        actions = {a["name"]: a["actions"] for a in detail["artifacts"]}
        self.assertEqual(actions["plan.out"], ["open_text", "download"])
        self.assertEqual(actions["run.LOG"], ["open_text", "download", "view_cells"])
        self.assertEqual(actions["data.bin"], ["download"])


class ArtifactTextPreviewTest(ServiceCase):
    def _add_bytes(self, task, name, data, kind="data_file"):
        path = self.tmp / name
        path.write_bytes(data)
        return self.seed.add_artifact(task, path, kind, name=name)

    def test_text_extensions_and_kinds_return_text_preview_json(self):
        task, _ = self.make_card()
        md = self._add_bytes(task, "notes.MD", b"# Title\nBody\n", kind="data_file")
        plan = self._add_bytes(task, "plan-raw", b"Step 1: check\n", kind="plan")

        for art, expected_text in ((md, "# Title\nBody\n"), (plan, "Step 1: check\n")):
            status, response, raw = self.request("GET", f"/api/artifacts/{art['artifact_id']}/versions/1/preview")
            self.assertEqual(status, 200)
            self.assertEqual(response.getheader("Content-Type"), "application/json")
            result = json.loads(raw)["result"]
            self.assertEqual(
                result,
                {
                    "format": "text",
                    "text": expected_text,
                    "truncated": False,
                    "size_bytes": len(expected_text.encode("utf-8")),
                    "shown_bytes": len(expected_text.encode("utf-8")),
                },
            )

    def test_empty_text_artifact_previews_cleanly(self):
        task, _ = self.make_card()
        empty = self._add_bytes(task, "empty.txt", b"", kind="research_note")
        preview = self.result("GET", f"/api/artifacts/{empty['artifact_id']}/versions/1/preview")
        self.assertEqual(
            preview,
            {"format": "text", "text": "", "truncated": False, "size_bytes": 0, "shown_bytes": 0},
        )

    def test_undecodable_bytes_are_replaced_and_html_is_returned_verbatim(self):
        task, _ = self.make_card()
        payload = b"<script>alert(1)</script>\n\xff\xfeend"
        art = self._add_bytes(task, "verdict.txt", payload, kind="verdict")
        preview = self.result("GET", f"/api/artifacts/{art['artifact_id']}/versions/1/preview")
        self.assertEqual(preview["format"], "text")
        self.assertEqual(preview["text"], "<script>alert(1)</script>\n\ufffd\ufffdend")
        self.assertFalse(preview["truncated"])
        self.assertEqual(preview["size_bytes"], len(payload))
        self.assertEqual(preview["shown_bytes"], len(payload))

    def test_large_text_artifact_is_truncated_at_preview_max_bytes(self):
        task, _ = self.make_card()
        extra = 256
        data = b"a" * (PREVIEW_MAX_BYTES + extra)
        art = self._add_bytes(task, "big.log", data, kind="data_file")
        preview = self.result("GET", f"/api/artifacts/{art['artifact_id']}/versions/1/preview")
        self.assertEqual(preview["format"], "text")
        self.assertTrue(preview["truncated"])
        self.assertEqual(preview["size_bytes"], PREVIEW_MAX_BYTES + extra)
        self.assertEqual(preview["shown_bytes"], PREVIEW_MAX_BYTES)
        self.assertEqual(len(preview["text"]), PREVIEW_MAX_BYTES)

    def test_nul_byte_in_first_8192_bytes_is_rejected_as_binary(self):
        task, _ = self.make_card()
        nul_at_start = self._add_bytes(task, "fake1.txt", b"\x00hello", kind="research_note")
        nul_at_8191 = self._add_bytes(task, "fake2.md", (b"x" * 8191) + b"\x00" + b"tail", kind="doc_update")
        nul_after_8192 = self._add_bytes(task, "late.txt", (b"x" * 8192) + b"\x00", kind="data_file")

        for art in (nul_at_start, nul_at_8191):
            self.assertEqual(
                self.error_code("GET", f"/api/artifacts/{art['artifact_id']}/versions/1/preview", status=415),
                "not_previewable",
            )

        late_preview = self.result("GET", f"/api/artifacts/{nul_after_8192['artifact_id']}/versions/1/preview")
        self.assertEqual(late_preview["format"], "text")
        self.assertEqual(late_preview["size_bytes"], 8193)

    def test_non_previewable_artifact_returns_415_with_allowed_kinds_message(self):
        task, _ = self.make_card()
        art = self._add_bytes(task, "image.png", b"\x89PNG\r\n\x1a\n", kind="data_file")
        status, _, raw = self.request("GET", f"/api/artifacts/{art['artifact_id']}/versions/1/preview")
        self.assertEqual(status, 415)
        err = json.loads(raw)["error"]
        self.assertEqual(err["code"], "not_previewable")
        msg = err["message"].lower()
        for expected in ("csv", "plan", "research_note", "verdict", "doc_update", "diff"):
            self.assertIn(expected, msg)

    def test_csv_with_text_kind_still_uses_csv_preview(self):
        task, _ = self.make_card()
        art = self._add_bytes(task, "metrics.csv", b"col1,col2\n1,2\n", kind="plan")
        preview = self.result("GET", f"/api/artifacts/{art['artifact_id']}/versions/1/preview")
        self.assertEqual(preview["columns"], ["col1", "col2"])
        self.assertEqual(preview["rows"], [["1", "2"]])
        self.assertNotIn("format", preview)

    def test_preview_respects_versions_authorization_and_read_only_guarantee(self):
        task_a, _ = self.make_card()
        task_b, _ = self.make_card()
        art_v1 = self._add_bytes(task_a, "report.md", b"version 1\n", kind="research_note")
        path_v2 = self.tmp / "report-v2.md"
        path_v2.write_text("version 2\n", encoding="utf-8")
        self.seed.add_artifact(task_a, path_v2, "research_note", name="report.md")

        token_a = self.seed.issue_capability(task_a, "read")
        token_b = self.seed.issue_capability(task_b, "read")

        before = self.counts()
        v1 = self.result("GET", f"/api/artifacts/{art_v1['artifact_id']}/versions/1/preview", token=token_a)
        v2 = self.result("GET", f"/api/artifacts/{art_v1['artifact_id']}/versions/2/preview", token=token_a)
        self.assertEqual(v1["text"], "version 1\n")
        self.assertEqual(v2["text"], "version 2\n")

        status, _, raw = self.request("GET", f"/api/artifacts/{art_v1['artifact_id']}/versions/1/preview", token=token_b)
        self.assertEqual(status, 403)
        self.assertNotIn(b"version 1", raw)
        self.assertEqual(self.error_code("GET", f"/api/artifacts/{art_v1['artifact_id']}/versions/1/preview", token=None, status=401), "unauthorized")
        self.assertEqual(self.counts(), before)
