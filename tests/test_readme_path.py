from pathlib import Path
import unittest


class TestReadmeSetupPath(unittest.TestCase):
    def test_readme_uses_jobblitz_path(self):
        readme_path = Path(__file__).resolve().parent.parent / "README.md"
        content = readme_path.read_text(encoding="utf-8")
        self.assertNotIn("job-hunt-anya", content.lower())
        self.assertIn(r"cd D:\JobBlitz", content)


if __name__ == "__main__":
    unittest.main()
