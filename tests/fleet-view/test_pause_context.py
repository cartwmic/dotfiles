import os
from pathlib import Path
import tempfile
import unittest

from test_item_context import FakePlaneServer, ic


class PauseContext(unittest.TestCase):
    def test_only_the_identified_pause_note_is_excluded_from_both_reads(self):
        ticket = dict(id="one", project="proj-agent", name="Test", updated_at="2027-01-01T00:00:00Z")
        note = dict(external_source="plane-order", external_id="one", comment_html="<p>Said: t3:a/b</p>")
        server = FakePlaneServer({"AGENT-1": ticket}, {"one": [
            dict(note, id="pause"), dict(note, external_source="other", id="real"),
            dict(note, external_id="two", id="different")]})
        self.addCleanup(server.close)
        old = os.environ.copy()
        self.addCleanup(os.environ.update, old)
        self.addCleanup(os.environ.clear)
        os.environ.update(PLANE_BASE_URL=server.base_url, PLANE_API_KEY="test-key", FLEET_VIEW_PLANE_CONTEXT="1")
        with tempfile.TemporaryDirectory() as tmp:
            for indexed in (False, True):
                cache = Path(tmp) / str(indexed)
                index = ic.fetch_plane_index(cache) if indexed else None
                rows, err = ic.sync_plane_items({"AGENT-1"}, cache, index, priority_keys={"AGENT-1"})
                self.assertFalse(err)
                self.assertEqual([c["id"] for c in rows["AGENT-1"]["comments"]], ["real", "different"])
                calls = len(server.calls)
                ic.sync_plane_items({"AGENT-1"}, cache, index, priority_keys={"AGENT-1"})
                self.assertEqual(len(server.calls), calls)


if __name__ == "__main__":
    unittest.main()
