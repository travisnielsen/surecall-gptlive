import unittest

from surecall_gateway.messages import validate_catalog


def catalog(**translated):
    labels = {"DEFAULT": "open"}
    return {
        "default_locale": "en-US",
        "locales": {
            "en-US": {
                "spoken": {"greet": "Hello {name}"},
                "guidance": {"wait": "Wait."},
                "status_labels": labels,
            },
            "es-US": {"status_labels": labels, **translated},
        },
    }


class MessageCatalogTests(unittest.TestCase):
    def test_translation_may_reorder_text_and_omit_guidance(self):
        validate_catalog(catalog(spoken={"greet": "{name}, hola"}))

    def test_incomplete_or_mismatched_translation_is_rejected(self):
        for translated in (
            {"spoken": {}},
            {"spoken": {"greet": "Hola"}},
            {"spoken": {"greet": "Hola {nombre}"}},
            {"spoken": {"greet": "Hola {name}", "extra": "x"}},
            {"spoken": {"greet": "Hola {name}"}, "status_labels": {}},
        ):
            with self.subTest(translated=translated), self.assertRaises(ValueError):
                validate_catalog(catalog(**translated))
