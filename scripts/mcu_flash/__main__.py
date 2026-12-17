"""`python3 scripts/mcu_flash ...` or `python3 -m mcu_flash ...` from scripts/."""

import sys
from pathlib import Path

# mcu_flash imports its sibling scripts (mcu_versions, mcu_preflight) as top-level modules.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcu_flash.cli import main  # noqa: E402

sys.exit(main())
