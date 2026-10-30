"""python3 -m unittest test_publish_ipfs, in the images image (see SETUP.md, Tests)."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("FORGEJO_URL", "https://forgejo.example")
import publish_ipfs as p  # noqa: E402


class LinkPackages(unittest.TestCase):
    def test_links_follow_the_mirror(self):
        with tempfile.TemporaryDirectory() as t:
            srv = Path(t)
            p.SRV, p.PACKAGES = srv, srv / "ipfs-parts" / "packages"
            m = srv / "mirror"
            (m / "debian" / "pool").mkdir(parents=True)
            (m / ".ipfs").mkdir()
            (m / "debian" / "Release").write_text("old")
            (m / "debian" / "pool" / "a.deb").write_text("a")
            (m / "debian" / "pool" / "b.deb").write_text("b")
            (m / "debian" / "x.part").write_text("partial")
            (m / ".ipfs" / "root").write_text("cid")
            p.link_packages()
            pk = p.PACKAGES
            self.assertTrue(os.path.samefile(m / "debian" / "pool" / "a.deb", pk / "debian" / "pool" / "a.deb"))
            self.assertFalse((pk / "debian" / "x.part").exists())
            self.assertFalse((pk / ".ipfs").exists())
            published = pk / "debian" / "Release"

            # the sync replaces a file, prunes one and a whole folder, adds one
            tmp = m / "debian" / "Release.part"
            tmp.write_text("new")
            os.replace(tmp, m / "debian" / "Release")
            self.assertEqual(published.read_text(), "old")  # what the node reads until the next publish
            (m / "debian" / "pool" / "b.deb").unlink()
            (m / "debian" / "pool" / "c.deb").write_text("c")
            p.link_packages()
            self.assertEqual((pk / "debian" / "Release").read_text(), "new")
            self.assertFalse((pk / "debian" / "pool" / "b.deb").exists())
            self.assertTrue((pk / "debian" / "pool" / "c.deb").exists())

            for f in (m / "debian" / "pool").iterdir():
                f.unlink()
            (m / "debian" / "pool").rmdir()
            p.link_packages()
            self.assertFalse((pk / "debian" / "pool").exists())
            self.assertEqual(sorted(x.name for x in pk.rglob("*")), ["Release", "debian"])


if __name__ == "__main__":
    unittest.main()
