"""DESIGN.md's UI primitives index must name only classes, tokens and attributes that ship."""

import re
from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).parents[1]
STATIC = ROOT / "src/yourturn/static"
SECTION = re.search(
    r"^### UI primitives\n(.*?)(?=^#{1,3} |\Z)", (ROOT / "DESIGN.md").read_text(), re.M | re.S
).group(1)


def uncommented(name):
    return re.sub(r"/\*.*?\*/", "", (STATIC / name).read_text(), flags=re.S)


CSS = uncommented("app.css")
TOKENS = uncommented("tokens.css")
HTML = (STATIC / "index.html").read_text()
JS = uncommented("app.js")
CLASS = r"\.[a-z][\w-]*"


class ClassNames(HTMLParser):
    def __init__(self):
        super().__init__()
        self.names = set()

    def handle_starttag(self, tag, attrs):
        self.names.update(c for key, value in attrs if key == "class" and value for c in value.split())


def backticked(pattern):
    return set(re.findall(rf"`({pattern})`", SECTION))


def present(name, text):
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text)


def test_index_states_reuse_rule_and_all_groups():
    assert "Reuse rule" in SECTION and "compose from" in SECTION
    assert "only when no existing primitive fits" in SECTION
    assert "register" in SECTION and "same change" in SECTION
    assert "no separate component registry" in SECTION
    for group in ("Row", "Status", "Tag", "Filter", "Card"):
        row = re.search(rf"^\| {group}\b[^|]*\|(.*)\|$", SECTION, re.M)
        assert row and re.search(rf"`{CLASS}`", row.group(1)), f"UI primitives group {group} is missing or empty"


def test_indexed_classes_exist():
    classes = backticked(CLASS)
    assert classes
    parser = ClassNames()
    parser.feed(HTML)
    missing = [c for c in classes if not present(c, CSS) and c[1:] not in parser.names]
    assert not missing, f"Indexed classes absent from app.css and index.html: {sorted(missing)}"


def test_indexed_tokens_exist():
    tokens = backticked(r"--[a-z][\w-]*")
    assert tokens
    declared = TOKENS + CSS
    missing = [t for t in tokens if not re.search(rf"(?<![\w-]){re.escape(t)}\s*:", declared)]
    assert not missing, f"Indexed tokens not declared in tokens.css or app.css: {sorted(missing)}"


def test_indexed_data_attributes_exist():
    attributes = backticked(r"data-[a-z0-9-]+")
    assert attributes
    missing = [a for a in attributes if not any(present(a, source) for source in (CSS, HTML, JS))]
    assert not missing, f"Indexed data attributes unused by the UI: {sorted(missing)}"
