"""Put the agent modules on the path. They are three flat files, not a package."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
