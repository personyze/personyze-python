"""What ships. Everything under personyze/ goes into the wheel and the sdist.

An allowlist, because the denylist in src/sdk/.gitignore has already been
outrun once: after it was written for two RSA private keys and a set of 2FA
backup codes, an internal PDF (the Feature Atlas, with its GATED and UNSHIPPED
chips) was committed into the same directory by an unrelated sweep. A pattern
list only names yesterday's accident; this names what a package is.
"""

from __future__ import annotations

import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "personyze"

# py.typed is the PEP 561 marker; everything else must be source.
ALLOWED_NAMES = {"py.typed"}
ALLOWED_SUFFIXES = {".py"}


class TestPackageContents(unittest.TestCase):
    def test_only_source_in_the_package_directory(self):
        stray = sorted(
            str(path.relative_to(PACKAGE))
            for path in PACKAGE.rglob("*")
            if path.is_file()
            and "__pycache__" not in path.parts
            and path.name not in ALLOWED_NAMES
            and path.suffix not in ALLOWED_SUFFIXES
        )
        self.assertEqual(
            stray,
            [],
            "these would be published to PyPI inside the wheel; move them out of personyze/",
        )


if __name__ == "__main__":
    unittest.main()
