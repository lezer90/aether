#!/usr/bin/env python3
"""Run Aether straight from a source checkout: ``python main.py``."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from aether.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
