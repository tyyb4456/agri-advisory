"""The README says what the code does: routes, settings, model, files and tools."""

import re
from pathlib import Path

import pytest

from app.core.config import Settings
from test_access_control import FARMER, PORTAL_LOGIN, PUBLIC, all_routes

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
# Read by Docker Compose, not by the app.
COMPOSE_ONLY = {"POSTGRES_PASSWORD", "REDIS_PASSWORD"}


def shape(path):
    """Parameter names differ between the README and the code; their places do not."""
    return re.sub(r"{\w+}", "{}", path)


def table():
    rows = re.findall(r"^\| `([A-Z]+)` \| `(\S+)` \| ([^|]+) \|", README, re.M)
    return {(method, shape("/api/v1" + path)): auth.strip() for method, path, auth in rows}


def test_the_endpoint_table_is_complete():
    routes = {(m, shape(p)) for m, p in all_routes() if p.startswith("/api/v1")}
    assert set(table()) == routes


def test_the_endpoint_table_says_who_may_call():
    portal = {(m, shape(p)) for m, p in PORTAL_LOGIN}
    farmer = {(m, shape(p)) for m, p in FARMER}
    public = {(m, shape(p)) for m, p in PUBLIC}
    for route, who in table().items():
        assert (who == "Portal") == (route in portal), route
        assert (who == "Farmer") == (route in farmer), route
        assert (who in ("Public", "Meta signature", "Verify token")) == (route in public), route


def test_the_settings_are_complete():
    block = re.search(r"```env\n(.*?)```", README, re.S).group(1)
    names = set(re.findall(r"^([A-Z_]+)=", block, re.M))
    assert names - COMPOSE_ONLY == set(Settings.model_fields)


def test_the_model_is_the_default_one():
    default = Settings.model_fields["GEMINI_MODEL"].default
    assert f"GEMINI_MODEL={default}" in README
    assert set(re.findall(r"gemini-[\w.-]*\w", README)) == {default}
    assert not re.search(r"Gemini \d", README)


def test_the_folder_tree_exists():
    tree = re.search(r"## Project Structure\n+```\n(.*?)```", README, re.S).group(1)
    folders, missing = [], []
    for line in tree.splitlines()[1:]:
        found = re.match(r"([│ ├└─]*)([^#]+)", line)
        depth = len(found.group(1)) // 4
        for name in found.group(2).split(","):
            path = "/".join([*folders[:depth - 1], name.strip().rstrip("/")])
            if not (ROOT / path).exists():
                missing.append(path)
        folders[depth - 1:] = [found.group(2).strip().rstrip("/")]
    assert missing == []
    for path in (ROOT / "app/services").rglob("*.py"):
        assert path.name == "__init__.py" or path.name in tree, path


def test_the_tools_are_the_real_ones():
    from app.services.agent.tools import build_tools

    for tool in build_tools("+923001234567"):
        assert tool.name in README
    for old in ("get_farmer_profile", "analyze_crop_photo", "save_field_location"):
        assert old not in README


@pytest.mark.parametrize("claim", [
    r"\bRAG\b", "agri-dashboard", "farmer-portal", "React", "Node", r"npm ", "Prometheus",
    r"< ?\d+ ?(ms|s)\b", r"within \d+ seconds", "Build Phases", r"/scan/\{", "/advisory/status",
])
def test_old_claims_are_gone(claim):
    assert not re.search(claim, README)


def test_the_links_inside_the_page_work():
    titles = {
        re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        for title in re.findall(r"^#+ (.+)$", README, re.M)
    }
    assert set(re.findall(r"\]\(#([^)]+)\)", README)) <= titles
