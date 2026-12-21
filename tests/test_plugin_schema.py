"""plugin.yaml's config_schema block is generated from SETTINGS_SCHEMA and checked in (#3311).

``SETTINGS_SCHEMA`` (diaktoros/config/settings_form.py) is the one definition the CLI, Desktop and
the Hermes form share; ``python3 tests/plugin_schema.py --write`` writes the manifest's block from
it. These tests fail when the checked-in block differs from what the schema renders, so a fix
that edits only one copy goes red.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import importlib.util
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import plugin_schema  # noqa: E402
from diaktoros import config  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402

SCHEMA = settings_form.SETTINGS_SCHEMA


def manifest() -> str:
    return plugin_schema.MANIFEST.read_text()


class CheckedInBlock(unittest.TestCase):
    def test_the_checked_in_block_is_what_the_schema_renders(self):
        text = manifest()
        self.assertEqual(plugin_schema.render(text, SCHEMA), text,
                         "plugin.yaml config_schema is stale: run "
                         "`python3 tests/plugin_schema.py --write`")
        self.assertEqual(plugin_schema.main([]), 0)

    def test_the_form_and_the_cli_name_every_ingress_mode(self):
        described = SCHEMA["ingress"]["description"]
        block = manifest().split("\n  ingress:\n", 1)[1].split("\n  ingress_app:\n", 1)[0]
        for mode in config.INGRESS_MODES:
            self.assertIn(mode, described)
            self.assertIn(mode, block)
            self.assertIn(mode, config.ingress.INGRESS_HELP)
        self.assertIn("    default: \"\"", block)
        self.assertEqual(SCHEMA["ingress"]["default"], "")

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "PyYAML not installed")
    def test_a_yaml_reader_gets_back_the_whole_schema_in_order(self):
        import yaml
        loaded = yaml.safe_load(manifest())["config_schema"]
        self.assertEqual(list(loaded), list(SCHEMA))
        self.assertEqual(loaded, SCHEMA)
        for key, spec in SCHEMA.items():
            self.assertIs(type(loaded[key]["default"]), type(spec["default"]), key)


@unittest.skipUnless(importlib.util.find_spec("hermes_cli"), "Hermes not importable")
class HermesRenderedForm(unittest.TestCase):
    """#3328 F2: the form Hermes itself renders from plugin.yaml (``hermes plugins config`` and
    the Desktop Plugins hub both read ``plugin_settings_fields``) matches SETTINGS_SCHEMA."""

    def test_hermes_form_names_every_ingress_mode_and_matches_the_schema(self):
        from hermes_cli.plugins_settings.fields import plugin_settings_fields
        fields = plugin_settings_fields("diaktoros", plugin_schema.MANIFEST.parent)
        by_key = {field["key"]: field for field in fields}
        self.assertEqual(list(by_key), list(SCHEMA))
        for mode in config.INGRESS_MODES:
            self.assertIn(mode, by_key["ingress"]["description"])
        for key, spec in SCHEMA.items():
            with self.subTest(key=key):
                field = by_key[key]
                self.assertEqual((field["label"], field["description"], field["default"]),
                                 (spec["label"], spec["description"], spec["default"]))
                self.assertIs(type(field["default"]), type(spec["default"]))


class ManifestOnlyEdits(unittest.TestCase):
    """A change to one field's property in the manifest alone fails verification."""

    def edited(self, old: str, new: str) -> str:
        text = manifest()
        self.assertEqual(text.count(old), 1, old)
        return text.replace(old, new)

    def assert_refused(self, text: str):
        self.assertNotEqual(plugin_schema.render(text, SCHEMA), text)

    def test_description_label_type_and_default(self):
        cap = SCHEMA["cap"]
        self.assert_refused(self.edited(f'    description: "{cap["description"]}"',
                                        f'    description: "{cap["description"]}."'))
        self.assert_refused(self.edited(f'  cap:\n    label: "{cap["label"]}"',
                                        f'  cap:\n    label: "{cap["label"]} "'))
        self.assert_refused(self.edited("  cap:\n    label: \"Review cap (verdicts)\"\n    type: int",
                                        "  cap:\n    label: \"Review cap (verdicts)\"\n    type: str"))
        self.assert_refused(self.edited("    type: int\n    default: 3\n",
                                        "    type: int\n    default: \"3\"\n"))
        self.assert_refused(self.edited("  attribution:\n    label: \"Sign what the loop posts\"\n"
                                        "    type: bool\n    default: true",
                                        "  attribution:\n    label: \"Sign what the loop posts\"\n"
                                        "    type: bool\n    default: True"))

    def test_key_order_and_quoting(self):
        text = manifest()
        self.assertIn('  base:\n    label: "Base branch"\n    type: str\n    default: "main"\n', text)
        self.assertIn("    type: int\n    default: 900\n", text)
        self.assertIn('    type: str\n    default: ""\n', text)
        swapped = text.replace("  cap:\n", "  cap_tmp:\n", 1)
        self.assert_refused(swapped)


class Regeneration(unittest.TestCase):
    def test_twice_is_stable_and_leaves_the_rest_of_the_manifest(self):
        text = manifest()
        stale = text.replace("repo-hooks, app-webhook or sweep.", "repo-hooks or app-webhook.", 1)
        once = plugin_schema.render(stale, SCHEMA)
        self.assertEqual(plugin_schema.render(once, SCHEMA), once)
        head, tail = text.split("\nconfig_schema:\n", 1)
        self.assertTrue(once.startswith(head + "\nconfig_schema:\n"))
        self.assertEqual(once, text)

    def test_a_block_followed_by_more_metadata_keeps_it(self):
        text = "name: x\n# about the form\nconfig_schema:\n  old:\n    label: \"Old\"\n\n# next\nhooks: []\n"
        schema = {"cap": {"label": "Cap", "type": "int", "default": 3, "description": "a \"q\""}}
        out = plugin_schema.render(text, schema)
        self.assertEqual(out, "name: x\n# about the form\nconfig_schema:\n  cap:\n    label: \"Cap\"\n"
                              "    type: int\n    default: 3\n    description: \"a \\\"q\\\"\"\n"
                              "\n# next\nhooks: []\n")
        self.assertEqual(plugin_schema.render(out, schema), out)

    SMALL = {"cap": {"label": "L", "type": "str", "default": "", "description": "D"}}
    SMALL_BLOCK = ("config_schema:\n  cap:\n    label: \"L\"\n    type: str\n    default: \"\"\n"
                   "    description: \"D\"\n")

    def test_a_last_property_without_a_final_newline_is_replaced_not_kept(self):
        # #3328 F1: `label: old` with no final newline used to survive after the generated
        # block, and a YAML reader took it over the generated value.
        text = "name: x\nconfig_schema:\n  cap:\n    type: str\n    label: old"
        out = plugin_schema.render(text, self.SMALL)
        self.assertEqual(out, "name: x\n" + self.SMALL_BLOCK)
        self.assertNotIn("old", out)
        self.assertEqual(plugin_schema.render(out, self.SMALL), out)

    def test_top_level_comments_at_the_end_of_the_file_are_kept(self):
        # #3328 F1: a trailing top-level comment at EOF used to be consumed with the block.
        for end in ("# unrelated end comment\n", "\n# unrelated end comment\n",
                    "# unrelated end comment", "\n\n"):
            with self.subTest(end=end):
                text = "name: x\nconfig_schema:\n  cap:\n    label: old\n" + end
                out = plugin_schema.render(text, self.SMALL)
                self.assertEqual(out, "name: x\n" + self.SMALL_BLOCK + end)
                self.assertEqual(plugin_schema.render(out, self.SMALL), out)

    def test_unhandled_properties_and_types_are_refused_not_dropped(self):
        base = {"label": "L", "type": "str", "default": "", "description": "D"}
        for bad in ({**base, "choices": ["a"]}, {**base, "type": "float", "default": 1.5},
                    {**base, "type": "int", "default": "3"}, {**base, "type": "int", "default": True},
                    {k: v for k, v in base.items() if k != "description"}):
            with self.subTest(bad=bad), self.assertRaises(plugin_schema.SchemaError):
                plugin_schema.render_block({"k": bad})


if __name__ == "__main__":
    unittest.main()
