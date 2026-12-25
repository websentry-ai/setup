"""No test may reach the real gateway or the real ~/.unbound, however it loads a hook: both are read on import."""

import os
import tempfile

os.environ["HOME"] = os.environ["USERPROFILE"] = tempfile.mkdtemp(prefix="unbound-test-home-")
os.environ["UNBOUND_GATEWAY_URL"] = "http://127.0.0.1:9"
