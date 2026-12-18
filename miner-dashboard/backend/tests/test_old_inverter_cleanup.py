# -*- coding: utf-8 -*-
"""Das Update fasst keine Home-Assistant-Wechselrichter-Einträge an."""
import inspect
import unittest

import public_update


class OldInverterCleanupRemovedTests(unittest.TestCase):
    def test_update_code_does_not_delete_ha_config_entries(self):
        self.assertFalse(hasattr(public_update, "find_old_inverter_entries"))
        self.assertFalse(hasattr(public_update, "remove_old_inverter_integrations_once"))
        source = inspect.getsource(public_update)
        self.assertNotIn("core.config_entries", source)
        self.assertNotIn("Alte Wechselrichter", source)


if __name__ == "__main__":
    unittest.main()
