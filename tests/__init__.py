"""Offline unit tests for Bypassarr.

The tests import the production modules straight from ``src/`` so they can
exercise the real code paths without a browser, without network access and
without a Docker stack.  Run them from the repository root with:

    python -m unittest discover -s tests -t . -v
"""

import os
import sys

_SRC = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, 'src')
)
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
