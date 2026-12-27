"""Helper of .github/workflows/action.yml: create a broken project, check the report."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from corpus import CASES, build  # noqa: E402

command, folder = sys.argv[1], Path(sys.argv[2])
case = next(c for c in CASES if c.name == "off_by_one")
if command == "create":
    built = build(case, folder)
    (folder / "culprit").write_text(built.shas[built.culprit], encoding="utf-8")
else:
    culprit = (folder / "culprit").read_text(encoding="utf-8")
    reports = Path(sys.argv[3])
    (markdown,), (html,) = reports.glob("*.md"), reports.glob("*.html")
    headline = markdown.read_text(encoding="utf-8").splitlines()[1]
    print(headline)
    assert culprit[:8] in headline
    assert culprit[:8] in html.read_text(encoding="utf-8")
