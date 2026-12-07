"""Serve the real Console with explicit UI assets and an isolated run provider."""

import os
import sys

from eval_runner.console import app as console

console.UI_BUILD_DIR = os.environ["WALKTHROUGH_UI_DIST"]
console.run_server(host="127.0.0.1", port=int(sys.argv[1]), debug=False)
