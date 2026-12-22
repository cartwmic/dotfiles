"""The query reader the fake `gh` of the comment tests answers with (graphql_fields.py)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from graphql_fields import answer, page_cursor, requested  # noqa: E402

QUERY = """query($owner:String!, $next:String) {
  repository(owner:$owner) {
    threads(first:100, after:$next) { nodes { id comments(first:5) { nodes { ... on Comment { body } author { login } } } } }
  }
}"""


class GraphQLFields(unittest.TestCase):
    def test_a_query_is_read_as_the_fields_it_asks_for(self):
        comment = {"body": {}, "author": {"login": {}}}
        self.assertEqual(requested(QUERY), {"repository": {"threads": {"nodes": {"id": {}, "comments": {"nodes": comment}}}}})
        self.assertEqual(requested("mutation($id:ID!) { close(input:{id:$id}) { thread { done } } }"), {"close": {"thread": {"done": {}}}})

    def test_the_answer_holds_only_what_the_query_asks_for(self):
        comment = {"body": "hi", "author": {"login": "a", "name": "b"}, "url": "u"}
        threads = {"nodes": [{"id": 1, "comments": {"nodes": [comment, dict(comment, author=None)], "totalCount": 2}}], "pageInfo": {}}
        self.assertEqual(answer(QUERY, {"repository": {"threads": threads, "name": "r"}}), {"data": {"repository": {"threads": {"nodes": [
            {"id": 1, "comments": {"nodes": [{"body": "hi", "author": {"login": "a"}}, {"body": "hi", "author": None}]}}]}}}})

    def test_a_field_asked_for_in_the_wrong_form_is_an_error(self):
        for data in ({"repository": "text"}, {"repository": {"threads": {"nodes": [{"id": {"n": 1}}]}}}):
            with self.subTest(data), self.assertRaises(AssertionError):
                answer(QUERY, data)

    def test_the_paging_variable_is_found_under_any_name(self):
        self.assertEqual(page_cursor(QUERY, "threads"), "next")
        self.assertEqual(page_cursor("{ threads (after : $c1, first:9) { id } }", "threads"), "c1")
        self.assertIsNone(page_cursor(QUERY, "comments"))
        self.assertIsNone(page_cursor('{ threads(after:"x") { id } }', "threads"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
