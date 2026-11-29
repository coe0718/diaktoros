"""#2657: an ``app-webhook`` loop whose ``apps`` is no object is a config refusal, never a TypeError.

``normalize`` looks ``ingress_app`` up in ``apps`` (#1940). It built that lookup by iterating
``apps`` whatever it held, so a hand-edited ``"apps": 5`` (or ``1.5``, ``true``) raised
``TypeError`` out of ``normalize`` in place of the refusal that names ``ingress_app``. Now an
invalid or empty ``ingress_app`` is refused by name whatever ``apps`` holds, and a valid one over
an ``apps`` that is no object gets ``check_apps``'s own refusal of its shape. Driven through
``config.normalize``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from diaktoros import config  # noqa: E402

APP = "acme-reader[bot]"
MAPPED = {APP: {"app_id": 5416115, "key_file": "/abs/acme-reader.pem"}}
# Every JSON shape ``apps`` can hold that is not an object, the falsy ones included.
NOT_OBJECTS = (5, 1.5, True, False, 0, "", APP, [], [APP], [MAPPED])
NEEDS_INGRESS_APP = "'ingress' app-webhook needs 'ingress_app'"
NOT_AN_OBJECT = "'apps' must be an object of App bot logins"


def _raw(**extra) -> dict:
    return {"id": "widgets", "repo": "acme/widgets", "fixers": ["fixer"], "reviewers": ["reviewer"],
            "read_token": APP, "ingress": "app-webhook", "ingress_app": APP, "apps": MAPPED,
            "seats": {"reviewer": {"profile": "rev", "route": "r"},
                      "fixer": {"profile": "fix", "route": "f"}},
            **extra}


class AppsShape(unittest.TestCase):
    def refused(self, **extra) -> str:
        """``normalize``'s refusal; any other exception (a TypeError) fails the test."""
        with self.assertRaises(config.ConfigError) as cm:
            config.normalize(_raw(**extra))
        return str(cm.exception)

    def test_the_mapped_app_loads(self):
        self.assertEqual(config.normalize(_raw())["ingress_app"], APP)
        self.assertEqual(config.normalize(_raw(ingress_app="ACME-Reader[bot]"))["apps"], MAPPED)

    def test_an_invalid_ingress_app_is_named_whatever_apps_holds(self):
        for apps in (*NOT_OBJECTS, None, {}, MAPPED):
            for ingress_app in ("", "  ", "not a login", "fixer", "reader[bot] x"):
                with self.subTest(apps=apps, ingress_app=ingress_app):
                    self.assertIn(NEEDS_INGRESS_APP,
                                  self.refused(apps=apps, ingress_app=ingress_app))
        # A valid login the object does not map is ingress_app's refusal too.
        self.assertIn(NEEDS_INGRESS_APP, self.refused(ingress_app="unmapped[bot]"))

    def test_a_valid_ingress_app_over_apps_that_is_no_object_gets_the_shape_refusal(self):
        for apps in NOT_OBJECTS:
            for ingress_app in (APP, "ACME-Reader[bot]", "unmapped[bot]"):
                with self.subTest(apps=apps, ingress_app=ingress_app):
                    message = self.refused(apps=apps, ingress_app=ingress_app)
                    self.assertEqual(message, f"widgets: {NOT_AN_OBJECT}")

    def test_no_apps_at_all_still_names_ingress_app(self):
        # Nothing mapped: the login is valid but names no App, so the refusal is ingress_app's.
        for apps in (None, {}):
            with self.subTest(apps=apps):
                self.assertIn(NEEDS_INGRESS_APP, self.refused(apps=apps))
        raw = _raw()
        del raw["apps"]
        with self.assertRaises(config.ConfigError) as cm:
            config.normalize(raw)
        self.assertIn(NEEDS_INGRESS_APP, str(cm.exception))

    def test_a_repo_hooks_loop_gets_the_same_shape_refusal(self):
        # The lookup is app-webhook's alone: any other ingress reaches check_apps as before.
        for apps in NOT_OBJECTS:
            with self.subTest(apps=apps):
                message = self.refused(apps=apps, ingress="repo-hooks", ingress_app="")
                self.assertEqual(message, f"widgets: {NOT_AN_OBJECT}")


if __name__ == "__main__":
    unittest.main()
