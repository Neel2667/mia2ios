"""Allow ``python -m mia`` as well as the ``mia`` script."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from .cli import main                                      # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
