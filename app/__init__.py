import sys
from pathlib import Path

# The vendored modules under app/legacy/ (copied verbatim from
# /home/sundar/resume-pipeline) use flat, top-level imports like
# `import config` and `from config import X` rather than package-relative
# ones. Putting legacy/ on sys.path lets those imports resolve unmodified,
# so the copies stay byte-for-byte identical to the originals.
LEGACY_DIR = Path(__file__).resolve().parent / "legacy"
if str(LEGACY_DIR) not in sys.path:
    sys.path.insert(0, str(LEGACY_DIR))

# Real bugs found in the vendored pipeline by a 2026-08-30 ultrareview pass,
# fixed without touching app/legacy/* itself - see app/legacy_patches.py's
# own module docstring for how and why this is safe to do from here.
from app import legacy_patches
legacy_patches.apply()
