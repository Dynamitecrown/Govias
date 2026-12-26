"""Self-check for the model presets: python test_app.py  (no lights needed, opens no window)"""
import os
import tempfile

import engine

path = os.path.join(tempfile.mkdtemp(), "config.json")
engine.config_path = lambda: path   # never touch the real settings
import app


class Done:
    def is_alive(self):
        return False


def discover(sku):
    a._finish_discover(Done(), {"devices": [{"ip": "127.0.0.1", "sku": sku}]})


a = app.App()
a.withdraw()
a.count_var.set(4)
discover("H9999")
assert a.count_var.get() == 4 and not a.engine.cfg["devices"], "unknown model: leave the settings alone"

discover("H6056")
saved = engine.SyncEngine()
assert a.count_var.get() == 6 and saved.segment_count() == 6 and saved.cfg["devices"][0]["sku"] == "H6056"

a.order_var.set("5,4,3,2,1,0")
a._save_layout()
discover("H6056")
assert engine.SyncEngine().cfg["devices"][0]["segments"][5]["x"] == 0, "keep the user's own order"

a.upright_var.set(True)
a.order_var.set("3,4,5,0,1,2")
a._save_layout()
a.order_var.set("")
a._load_into_widgets()
assert a.order_var.get() == "3,4,5,0,1,2" and a.upright_var.get(), "an upright layout must survive a restart"
a.destroy()
print("ok")
