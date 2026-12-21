"""docs/settings.md lists every settings-form field, generated from the form and the loop reader.

The table is generated (``python3 tests/settings_doc.py --write``); this test fails when a field
changed without regenerating it, or when a field's loop key has no row in docs/configuration.md,
the one reference for what each setting does (#3255).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import settings_doc  # noqa: E402


class SettingsDoc(unittest.TestCase):
    def test_the_table_is_current_and_every_field_is_documented(self):
        rows = settings_doc.fields()
        text = settings_doc.DOC.read_text()
        self.assertEqual(settings_doc.problems(text, rows), [])
        self.assertEqual(settings_doc.render(text, rows), text,
                         "the form-field table is stale: run `python3 tests/settings_doc.py --write`")

    def test_every_schema_field_has_a_row(self):
        from diaktoros.config import settings_form
        self.assertEqual([row["name"] for row in settings_doc.fields()],
                         list(settings_form.SETTINGS_SCHEMA))

    def test_a_key_is_found_by_its_row_bullet_or_bold_lead(self):
        sections = [("a", "## A\n| `cap` | 3 | x |\n"), ("b", "## B\n- `shadow.every`: n\n"),
                    ("c", "## C\n**Holding (`shadow.escalate`).** x\n"),
                    ("d", "## D\n| `seats.<seat>.max_steps` | 60 | x |\n"),
                    ("e", "## E\nprose naming `shadow.issues_daily` only\n")]
        self.assertEqual(settings_doc.section("cap", sections), "a")
        self.assertEqual(settings_doc.section("shadow.every", sections), "b")
        self.assertEqual(settings_doc.section("shadow.escalate", sections), "c")
        self.assertEqual(settings_doc.section("seats.fixer.max_steps", sections), "d")
        self.assertEqual(settings_doc.section("shadow.issues_daily", sections), "e")
        self.assertEqual(settings_doc.section("nowhere", sections), "")

    def test_without_sections_it_reads_the_configuration_page(self):
        sections = settings_doc._sections()
        self.assertEqual(settings_doc.section("not.a.key"), "")
        for key in ("cap", "observer.events", "seats.fixer.max_steps"):
            self.assertEqual(settings_doc.section(key), settings_doc.section(key, sections), key)

    def test_a_missing_table_is_named(self):
        self.assertIn("no <!-- form-fields --> table", settings_doc.problems("", settings_doc.fields()))


if __name__ == "__main__":
    unittest.main()
