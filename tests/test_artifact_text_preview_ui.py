import shutil
import subprocess
import unittest

import support  # noqa: F401  (first: puts this checkout's src on the import path)
from test_kanban_round2_ui import DOM, extract


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ArtifactTextPreviewUiTest(unittest.TestCase):
    def run_node(self, source, assertions):
        result = subprocess.run(
            ["node", "-"], input=DOM + source + assertions,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def run_artifact_test(self, assertions):
        self.run_node(
            extract("function h(tag", "// Reading window.localStorage")
            + extract("async function api", "function savedFilters")
            + extract("// Open drawer refresh", "// End Open drawer refresh")
            + extract("function renderArtifact", "// A target is a live terminal")
            + r"""
const token = 'test-token';
const announcements = [];
const live = (message) => announcements.push(message);
const calls = [];
const literal = '<b>Bold?</b>\n  Second line';
const response = (result) => ({ ok: true, status: 200, json: async () => ({ ok: true, result }) });
const textResponse = response({ format: 'text', text: literal, truncated: true,
  shown_bytes: 256 * 1024, size_bytes: 300 * 1024 + 700 });
let reply = () => textResponse;
const fetch = async (path, options) => {
  calls.push([path, options.headers['X-Agent-Handoff-Token']]);
  return reply();
};
const artifact = { artifact_id: 'A/1', latest_version: 2, name: 'plan.md',
  kind: 'plan', actions: ['open_text', 'download', 'view_cells'] };
const button = (view, label) => find(view, (item) => item.tagName === 'button' && item.textContent === label);
async function test() {
""",
            assertions + """
}
test().catch((error) => { console.error(error); process.exitCode = 1; });
""",
        )

    def test_preview_fetches_with_authentication_and_toggles_literal_text(self):
        self.run_artifact_test(r"""
const view = renderArtifact(artifact);
const toggle = button(view, 'Preview');
assert.ok(toggle, 'Text artifacts have a Preview button');
assert.ok(byClass(toggle, 'secondary'));
assert.ok(button(view, 'Download'));
assert.ok(button(view, 'View cells'));
assert.deepEqual(calls, []);
assert.equal(toggle.attrs['aria-expanded'], 'false');

const clicked = toggle.listeners.click();
assert.match(view.textContent, /Loading preview/);
assert.equal(toggle.textContent, 'Hide preview');
assert.equal(toggle.attrs['aria-expanded'], 'true');
await clicked;
assert.deepEqual(calls, [['/api/artifacts/A%2F1/versions/2/preview', 'test-token']]);
const content = find(view, (item) => item.tagName === 'pre');
assert.equal(content.textContent, literal);
assert.equal(content.attrs.role, 'region');
assert.equal(content.attrs.tabindex, '0');
assert.equal(find(view, (item) => item.tagName === 'b'), undefined);
assert.ok(view.textContent.includes('Showing the first 256 KB of 301 KB. Download to read the rest.'));
await toggle.listeners.click();
assert.equal(toggle.textContent, 'Preview');
assert.equal(toggle.attrs['aria-expanded'], 'false');
assert.equal(find(view, (item) => item.tagName === 'pre'), undefined);
assert.doesNotMatch(view.textContent, /Showing the first/);
""")

    def test_refresh_keeps_the_artifact_open_until_hidden(self):
        self.run_artifact_test(r"""
const view = renderArtifact(artifact);
await button(view, 'Preview').listeners.click();
reply = () => response({ format: 'text', text: literal, truncated: false, shown_bytes: 25, size_bytes: 25 });
const refreshed = renderArtifact({ ...artifact, latest_version: 3 });
const toggle = button(refreshed, 'Hide preview');
assert.ok(toggle, 'An open preview stays expanded after the artifact is rendered again');
assert.equal(toggle.attrs['aria-expanded'], 'true');
assert.ok(button(renderArtifact({ ...artifact, artifact_id: 'A-2' }), 'Preview'));
await new Promise(setImmediate);
assert.equal(find(refreshed, (item) => item.tagName === 'pre').textContent, literal);
assert.doesNotMatch(refreshed.textContent, /Showing the first/);

await toggle.listeners.click();
assert.ok(button(renderArtifact(artifact), 'Preview'));
assert.deepEqual(calls.map(([path]) => path), [
  '/api/artifacts/A%2F1/versions/2/preview', '/api/artifacts/A%2F1/versions/3/preview',
]);
""")

    def test_preview_errors_show_inline_and_can_be_retried(self):
        self.run_artifact_test(r"""
const view = renderArtifact(artifact);
const toggle = button(view, 'Preview');
for (const [status, code, message] of [
  [415, 'not_previewable', 'Binary artifacts cannot be previewed.'],
  [404, 'not_found', 'Artifact version is missing.'],
]) {
  reply = () => ({ ok: false, status, json: async () => ({ ok: false, error: { code, message } }) });
  await toggle.listeners.click();
  assert.equal(find(view, (item) => item.attrs?.role === 'status').textContent, message);
  assert.equal(find(view, (item) => item.tagName === 'pre'), undefined);
  assert.equal(toggle.textContent, 'Hide preview');
  assert.deepEqual(announcements, []);
  await toggle.listeners.click();
  assert.ok(!view.textContent.includes(message));
}
reply = () => textResponse;
await toggle.listeners.click();
assert.equal(find(view, (item) => item.tagName === 'pre').textContent, literal);
""")

    def test_hidden_preview_ignores_a_response_that_arrives_after_reopening(self):
        self.run_artifact_test(r"""
let complete;
reply = () => new Promise((resolve) => { complete = resolve; });
const view = renderArtifact(artifact);
const toggle = button(view, 'Preview');
const first = toggle.listeners.click();
await toggle.listeners.click();
assert.doesNotMatch(view.textContent, /Loading preview/);
assert.equal(find(view, (item) => item.tagName === 'pre'), undefined);
reply = () => textResponse;
await toggle.listeners.click();
complete(response({ format: 'text', text: 'Stale content', truncated: false }));
await first;
assert.equal(find(view, (item) => item.tagName === 'pre').textContent, literal);
assert.doesNotMatch(view.textContent, /Stale content/);
""")

    def test_csv_and_download_only_artifacts_keep_their_existing_actions(self):
        self.run_artifact_test(r"""
const csv = renderArtifact({ ...artifact, name: 'table.csv', kind: 'sheet', actions: ['open_csv', 'download'] });
const downloadOnly = renderArtifact({ ...artifact, name: 'image.png', kind: 'image', actions: ['download'] });
assert.equal(button(csv, 'Preview'), undefined);
assert.equal(button(downloadOnly, 'Preview'), undefined);
assert.ok(button(downloadOnly, 'Download'));
reply = () => response({ columns: ['Item'], rows: [['One']], truncated: true });
await button(csv, 'Open CSV').listeners.click();
assert.deepEqual(calls, [['/api/artifacts/A%2F1/versions/2/preview?rows=50', 'test-token']]);
assert.equal(find(csv, (item) => item.tagName === 'table').textContent, 'ItemOne');
assert.match(csv.textContent, /Preview truncated/);
""")

    def test_truncation_message_rounds_both_byte_counts_to_whole_kb(self):
        self.run_node(extract("// Text preview size", "// End text preview size"), r"""
assert.equal(textPreviewSize(511, 1536), 'Showing the first 0 KB of 2 KB. Download to read the rest.');
assert.equal(textPreviewSize(512, 1535), 'Showing the first 1 KB of 1 KB. Download to read the rest.');
""")
