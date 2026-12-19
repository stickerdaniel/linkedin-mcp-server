"""Structural contracts for the final extractor facade."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

import ast
import inspect
import sys

import pytest

from linkedin_mcp_server.linkedin import LinkedInExtractor
from linkedin_mcp_server.linkedin import contracts, text


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "linkedin_mcp_server"
LINKEDIN = PACKAGE / "linkedin"
EXTRACTOR = LINKEDIN / "extractor.py"
FACADE_PACKAGE_IMPORTERS = {
    Path("linkedin_mcp_server/dependencies.py"),
    Path("tests/linkedin/policy_scenarios.py"),
    Path("tests/linkedin/test_facade_contracts.py"),
    Path("tests/linkedin/test_facade_results.py"),
    Path("tests/linkedin/test_facade_structure.py"),
    Path("tests/test_dependencies.py"),
    Path("tests/test_tools.py"),
}

PUBLIC_SIGNATURES = {
    "click_button_by_text": "(self, text: 'str', *, scope: 'str' = 'main', timeout: 'int' = 5000) -> 'bool'",
    "connect_with_person": "(self, username: 'str', *, note: 'str | None' = None) -> 'dict[str, Any]'",
    "extract_feed": (
        "(self, num_posts: 'int' = 10, max_scrolls: 'int | None' = None)"
        " -> 'ExtractedSection'"
    ),
    "extract_page": "(self, url: 'str', section_name: 'str', max_scrolls: 'int | None' = None) -> 'ExtractedSection'",
    "get_company_employees": "(self, company_name: 'str', keywords: 'str | None' = None, max_scrolls: 'int | None' = None) -> 'dict[str, Any]'",
    "get_company_posts": "(self, company_name: 'str', *, max_posts: 'int | None' = None, max_scrolls: 'int | None' = None, since_date: 'str | None' = None, until_date: 'str | None' = None, tool_timeout: 'float' = 180.0) -> 'dict[str, Any]'",
    "get_conversation": "(self, linkedin_username: 'str | None' = None, thread_id: 'str | None' = None, index: 'int' = 0) -> 'dict[str, Any]'",
    "get_inbox": "(self, limit: 'int' = 20) -> 'dict[str, Any]'",
    "get_job_apply_url": "(self, job_id: 'str') -> 'dict[str, Any]'",
    "get_easy_apply_form": "(self, job_id: 'str') -> 'dict[str, Any]'",
    "get_my_profile": "(self, sections: 'set[str] | None' = None, callbacks: 'ProgressCallback | None' = None, max_scrolls: 'int | None' = None) -> 'dict[str, Any]'",
    "get_page_text": "(self) -> 'str'",
    "get_person_posts": "(self, username: 'str', activity_type: 'str' = 'all', max_posts: 'int | None' = None, max_scrolls: 'int | None' = None, since_date: 'str | None' = None, until_date: 'str | None' = None, tool_timeout: 'float' = 180.0) -> 'dict[str, Any]'",
    "get_saved_jobs": "(self, max_pages: 'int' = 3, stage: 'JobsTrackerStage' = 'saved') -> 'dict[str, Any]'",
    "save_job": "(self, job_id: 'str') -> 'dict[str, Any]'",
    "unsave_job": "(self, job_id: 'str') -> 'dict[str, Any]'",
    "archive_job": "(self, job_id: 'str', stage: 'JobsTrackerStage' = 'applied') -> 'dict[str, Any]'",
    "dismiss_job": "(self, job_id: 'str') -> 'dict[str, Any]'",
    "get_sidebar_profiles": "(self, username: 'str') -> 'dict[str, Any]'",
    "read_company": "(self, company_name: 'str', requested: 'set[str]', callbacks: 'ProgressCallback | None' = None, max_scrolls: 'int | None' = None) -> 'dict[str, Any]'",
    "read_job": "(self, job_id: 'str') -> 'dict[str, Any]'",
    "read_person": "(self, username: 'str', requested: 'set[str]', callbacks: 'ProgressCallback | None' = None, max_scrolls: 'int | None' = None, *, main_profile_already_loaded: 'bool' = False, allow_self_alias: 'bool' = False) -> 'dict[str, Any]'",
    "search_companies": "(self, keywords: 'str') -> 'dict[str, Any]'",
    "search_conversations": "(self, keywords: 'str', limit: 'int' = 20) -> 'dict[str, Any]'",
    "archive_conversation": "(self, thread_id: 'str') -> 'dict[str, Any]'",
    "search_jobs": "(self, keywords: 'str', location: 'str | None' = None, max_pages: 'int' = 3, date_posted: 'str | None' = None, job_type: 'str | None' = None, experience_level: 'str | None' = None, work_type: 'str | None' = None, easy_apply: 'bool' = False, sort_by: 'str | None' = None, tool_timeout: 'float' = 180.0, start: 'int' = 0, dismiss_ids: 'list[str] | None' = None) -> 'dict[str, Any]'",
    "search_people": "(self, keywords: 'str', location: 'str | None' = None, network: 'list[str] | None' = None, current_company: 'str | None' = None, connection_of: 'str | None' = None) -> 'dict[str, Any]'",
    "submit_easy_apply": "(self, job_id: 'str', answers: 'Mapping[str, EasyApplyAnswer] | None' = None, follow_company: 'bool' = False, confirm_submit: 'bool' = False) -> 'dict[str, Any]'",
    "search_posts": "(self, keywords: 'str', date_posted: 'str | None' = None, max_pages: 'int' = 3, content_type: 'str | None' = None, sort_by: 'str | None' = None, from_member: 'str | list[str] | None' = None, since_date: 'str | None' = None, until_date: 'str | None' = None, max_posts: 'int | None' = None, tool_timeout: 'float' = 180.0) -> 'dict[str, Any]'",
    "send_message": "(self, linkedin_username: 'str', message: 'str', *, confirm_send: 'bool', profile_urn: 'str | None' = None) -> 'dict[str, Any]'",
    "reply_to_conversation": "(self, thread_id: 'str', message: 'str', *, confirm_send: 'bool') -> 'dict[str, Any]'",
}

DELEGATES = {
    "click_button_by_text": ("_content", "click_button_by_text"),
    "connect_with_person": ("_connection", "connect_with_person"),
    "extract_feed": ("_feed", "extract_feed"),
    "extract_page": ("_capture", "extract_page"),
    "get_company_employees": ("_company", "get_company_employees"),
    "get_company_posts": ("_company", "get_company_posts"),
    "get_conversation": ("_conversations", "get_conversation"),
    "get_inbox": ("_conversations", "get_inbox"),
    "get_job_apply_url": ("_jobs", "get_job_apply_url"),
    "get_easy_apply_form": ("_jobs", "get_easy_apply_form"),
    "get_my_profile": ("_person", "get_my_profile"),
    "get_page_text": ("_content", "get_page_text"),
    "get_person_posts": ("_posts", "get_person_posts"),
    "get_saved_jobs": ("_jobs", "get_saved_jobs"),
    "save_job": ("_jobs", "save_job"),
    "unsave_job": ("_jobs", "unsave_job"),
    "archive_job": ("_jobs", "archive_job"),
    "dismiss_job": ("_jobs", "dismiss_job"),
    "get_sidebar_profiles": ("_person", "get_sidebar_profiles"),
    "read_company": ("_company", "read_company"),
    "read_job": ("_jobs", "read_job"),
    "read_person": ("_person", "read_person"),
    "search_companies": ("_company", "search_companies"),
    "search_conversations": ("_conversations", "search_conversations"),
    "archive_conversation": ("_conversations", "archive_conversation"),
    "search_jobs": ("_jobs", "search_jobs"),
    "search_people": ("_person", "search_people"),
    "search_posts": ("_posts", "search_posts"),
    "submit_easy_apply": ("_jobs", "submit_easy_apply"),
    "send_message": ("_message_sender", "send_message"),
    "reply_to_conversation": ("_message_sender", "reply_to_conversation"),
}

DELEGATE_CALLS = {
    "click_button_by_text": "self._content.click_button_by_text(text, scope=scope, timeout=timeout)",
    "connect_with_person": "self._connection.connect_with_person(username, note=note)",
    "extract_feed": "self._feed.extract_feed(num_posts, max_scrolls)",
    "extract_page": "self._capture.extract_page(url, section_name, max_scrolls)",
    "get_company_employees": "self._company.get_company_employees(company_name, keywords, max_scrolls)",
    "get_company_posts": "self._company.get_company_posts(company_name, max_posts=max_posts, max_scrolls=max_scrolls, since_date=since_date, until_date=until_date, tool_timeout=tool_timeout)",
    "get_conversation": "self._conversations.get_conversation(linkedin_username, thread_id, index)",
    "get_inbox": "self._conversations.get_inbox(limit)",
    "get_job_apply_url": "self._jobs.get_job_apply_url(job_id)",
    "get_easy_apply_form": "self._jobs.get_easy_apply_form(job_id)",
    "get_my_profile": "self._person.get_my_profile(sections, callbacks, max_scrolls)",
    "get_page_text": "self._content.get_page_text()",
    "get_person_posts": "self._posts.get_person_posts(username, activity_type=activity_type, max_posts=max_posts, max_scrolls=max_scrolls, since_date=since_date, until_date=until_date, tool_timeout=tool_timeout)",
    "get_saved_jobs": "self._jobs.get_saved_jobs(max_pages, stage)",
    "save_job": "self._jobs.save_job(job_id)",
    "unsave_job": "self._jobs.unsave_job(job_id)",
    "archive_job": "self._jobs.archive_job(job_id, stage)",
    "dismiss_job": "self._jobs.dismiss_job(job_id)",
    "get_sidebar_profiles": "self._person.get_sidebar_profiles(username)",
    "read_company": "self._company.read_company(company_name, requested, callbacks, max_scrolls)",
    "read_job": "self._jobs.read_job(job_id)",
    "read_person": "self._person.read_person(username, requested, callbacks, max_scrolls, main_profile_already_loaded=main_profile_already_loaded, allow_self_alias=allow_self_alias)",
    "search_companies": "self._company.search_companies(keywords)",
    "search_conversations": "self._conversations.search_conversations(keywords, limit)",
    "archive_conversation": "self._conversations.archive_conversation(thread_id)",
    "search_jobs": "self._jobs.search_jobs(keywords, location, max_pages, date_posted, job_type, experience_level, work_type, easy_apply, sort_by, tool_timeout, start, dismiss_ids)",
    "search_people": "self._person.search_people(keywords, location=location, network=network, current_company=current_company, connection_of=connection_of)",
    "search_posts": "self._posts.search_posts(keywords, date_posted=date_posted, max_pages=max_pages, content_type=content_type, sort_by=sort_by, from_member=from_member, since_date=since_date, until_date=until_date, max_posts=max_posts, tool_timeout=tool_timeout)",
    "submit_easy_apply": "self._jobs.submit_easy_apply(job_id, answers, follow_company, confirm_submit)",
    "send_message": "self._message_sender.send_message(linkedin_username, message, confirm_send=confirm_send, profile_urn=profile_urn)",
    "reply_to_conversation": "self._message_sender.reply_to_conversation(thread_id, message, confirm_send=confirm_send)",
}

FACADE_STATE = {
    "_capture",
    "_company",
    "_connection",
    "_content",
    "_conversations",
    "_feed",
    "_jobs",
    "_message_sender",
    "_person",
    "_posts",
}

PERMANENT_ALIASES = {
    "ExtractedSection": contracts.ExtractedSection,
    "FilterValidationError": contracts.FilterValidationError,
    "rate_limited_section_error": contracts.rate_limited_section_error,
    "strip_linkedin_noise": text.strip_linkedin_noise,
    "strip_conversation_chrome": text.strip_conversation_chrome,
}

FORBIDDEN_LAYER_PREFIXES = (
    "linkedin_mcp_server.browser_",
    "linkedin_mcp_server.daemon",
    "linkedin_mcp_server.drivers",
    "linkedin_mcp_server.hidden_target",
    "linkedin_mcp_server.private_state",
    "linkedin_mcp_server.process_",
    "linkedin_mcp_server.profile_claim",
    "linkedin_mcp_server.profile_lease",
    "linkedin_mcp_server.server_role",
    "linkedin_mcp_server.session_state",
)


def _facade(source: str) -> ast.ClassDef:
    tree = ast.parse(source)
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "LinkedInExtractor"
    )


def _method(facade: ast.ClassDef, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return next(
        node
        for node in facade.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def _assert_facade_shape(source: str) -> None:
    facade = _facade(source)
    assert not facade.bases
    assert not facade.keywords
    methods = {
        node.name: node
        for node in facade.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert set(methods) == {*PUBLIC_SIGNATURES, "__init__"}
    assert all(
        isinstance(methods[name], ast.AsyncFunctionDef) for name in PUBLIC_SIGNATURES
    )
    assert isinstance(methods["__init__"], ast.FunctionDef)
    assert "__getattr__" not in methods


def _assert_delegate_bodies(source: str) -> None:
    facade = _facade(source)
    for name, (owner, target) in DELEGATES.items():
        method = _method(facade, name)
        statements = method.body[1:] if ast.get_docstring(method) else method.body
        assert len(statements) == 1
        statement = statements[0]
        assert isinstance(statement, ast.Return)
        assert isinstance(statement.value, ast.Await)
        call = statement.value.value
        assert isinstance(call, ast.Call)
        assert ast.unparse(call) == DELEGATE_CALLS[name]
        assert isinstance(call.func, ast.Attribute) and call.func.attr == target
        receiver = call.func.value
        assert isinstance(receiver, ast.Attribute) and receiver.attr == owner
        assert isinstance(receiver.value, ast.Name) and receiver.value.id == "self"
        assert not any(
            isinstance(node, (ast.Try, ast.Raise)) for node in ast.walk(method)
        )

        parameters = {
            argument.arg
            for argument in [
                *method.args.posonlyargs,
                *method.args.args[1:],
                *method.args.kwonlyargs,
            ]
        }
        forwarded = {
            node.id
            for argument in [*call.args, *(keyword.value for keyword in call.keywords)]
            for node in ast.walk(argument)
            if isinstance(node, ast.Name)
        }
        assert forwarded == parameters


def _assert_state(source: str) -> None:
    init = _method(_facade(source), "__init__")
    assigned = {
        node.attr
        for node in ast.walk(init)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and isinstance(node.ctx, ast.Store)
    }
    assert assigned == FACADE_STATE


def _imports(path: Path, source: str) -> set[str]:
    package_parts = list(path.parent.parts)
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parent_parts = package_parts[: len(package_parts) - node.level + 1]
                imported_from = ".".join(
                    [*parent_parts, *(node.module or "").split(".")]
                ).rstrip(".")
            else:
                imported_from = node.module or ""
            if imported_from:
                modules.add(imported_from)
            modules.update(
                f"{imported_from}.{alias.name}" if imported_from else alias.name
                for alias in node.names
                if alias.name != "*"
            )
    return modules


def _assert_package_dependencies(sources: dict[Path, str]) -> None:
    graph: dict[str, set[str]] = defaultdict(set)
    for path, source in sources.items():
        module = f"linkedin_mcp_server.linkedin.{path.stem}"
        for imported in _imports(path, source):
            assert not imported.startswith(FORBIDDEN_LAYER_PREFIXES)
            if path.name not in {"__init__.py", "extractor.py"}:
                assert imported not in {
                    "linkedin_mcp_server.linkedin",
                    "linkedin_mcp_server.linkedin.extractor",
                }
            if imported.startswith("linkedin_mcp_server.linkedin."):
                graph[module].add(imported)

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(module: str) -> None:
        assert module not in visiting, f"linkedin package import cycle through {module}"
        if module in visited:
            return
        visiting.add(module)
        for dependency in graph[module]:
            visit(dependency)
        visiting.remove(module)
        visited.add(module)

    for module in list(graph):
        visit(module)


def _assert_no_private_facade_accesses(sources: dict[Path, str]) -> None:
    for path, source in sources.items():
        tree = ast.parse(source, filename=str(path))
        facade_classes = {"LinkedInExtractor"}
        facade_names = {"extractor"}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if _resolved_import_module(path, node) != "linkedin_mcp_server.linkedin":
                continue
            facade_classes.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "LinkedInExtractor"
            )

        assignments = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign))
        ]
        changed = True
        while changed:
            changed = False
            for node in assignments:
                value = node.value
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                names = {
                    target.id for target in targets if isinstance(target, ast.Name)
                }
                if isinstance(value, ast.Name) and value.id in facade_classes:
                    additions = names - facade_classes
                    facade_classes.update(additions)
                    changed |= bool(additions)
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id in facade_classes
                ) or (isinstance(value, ast.Name) and value.id in facade_names):
                    additions = names - facade_names
                    facade_names.update(additions)
                    changed |= bool(additions)

        facade_names.update(facade_classes)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr.startswith("_")
                and isinstance(node.value, ast.Name)
                and node.value.id in facade_names
            ):
                raise AssertionError(
                    f"{path}:{node.lineno}: private facade access {node.attr}"
                )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"object", "setattr"}
                and len(node.args) > 1
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in facade_names
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and node.args[1].value.startswith("_")
            ):
                raise AssertionError(
                    f"{path}:{node.lineno}: private facade patch {node.args[1].value}"
                )


def _resolved_import_module(path: Path, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    package = list(path.parent.parts)
    keep = len(package) - node.level + 1
    if keep < 0:
        return None
    resolved = package[:keep]
    if node.module:
        resolved.extend(node.module.split("."))
    return ".".join(resolved)


def _facade_package_imports(
    path: Path, tree: ast.AST
) -> list[ast.Import | ast.ImportFrom]:
    imports: list[ast.Import | ast.ImportFrom] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name == "linkedin_mcp_server.linkedin" for alias in node.names
        ):
            imports.append(node)
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolved_import_module(path, node)
            if resolved == "linkedin_mcp_server" and any(
                alias.name == "linkedin" for alias in node.names
            ):
                imports.append(node)
            elif resolved == "linkedin_mcp_server.linkedin" and any(
                alias.name in {"LinkedInExtractor", "*"} for alias in node.names
            ):
                imports.append(node)
    return imports


def _assert_no_obsolete_extractor_seams(sources: dict[Path, str]) -> None:
    extractor_module = "linkedin_mcp_server.linkedin.extractor"
    for path, source in sources.items():
        tree = ast.parse(source, filename=str(path))
        if path not in FACADE_PACKAGE_IMPORTERS:
            imports = _facade_package_imports(path, tree)
            assert not imports, (
                f"{path}:{imports[0].lineno}: unauthorized linkedin facade import"
            )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != extractor_module for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                imported_from = _resolved_import_module(path, node)
                names = {alias.name for alias in node.names}
                if imported_from == extractor_module:
                    package_export = path == Path(
                        "linkedin_mcp_server/linkedin/__init__.py"
                    ) and names == {"LinkedInExtractor"}
                    permanent_aliases = path == Path(
                        "tests/linkedin/test_facade_contracts.py"
                    ) and names <= set(PERMANENT_ALIASES)
                    assert package_export or permanent_aliases
                if imported_from == "linkedin_mcp_server.linkedin":
                    assert "extractor" not in names
                    if "LinkedInExtractor" in names:
                        assert path in FACADE_PACKAGE_IMPORTERS
            if isinstance(node, ast.Call) and node.args:
                function = node.func
                is_patch = isinstance(function, ast.Name) and function.id == "patch"
                is_setattr = (
                    isinstance(function, ast.Attribute) and function.attr == "setattr"
                )
                target = node.args[0]
                if (
                    (is_patch or is_setattr)
                    and isinstance(target, ast.Constant)
                    and isinstance(target.value, str)
                ):
                    assert not target.value.startswith(
                        "linkedin_mcp_server.linkedin.extractor."
                    )


def _sources(root: Path) -> dict[Path, str]:
    return {
        path.relative_to(ROOT): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.py"))
    }


def _assert_runtime_signatures(facade: Any) -> None:
    assert {
        name: str(inspect.signature(getattr(facade, name)))
        for name in PUBLIC_SIGNATURES
    } == PUBLIC_SIGNATURES


def test_public_surface_signatures_and_coroutine_status_are_exact():
    source = EXTRACTOR.read_text(encoding="utf-8")
    _assert_facade_shape(source)
    _assert_runtime_signatures(LinkedInExtractor)


def test_facade_state_and_delegate_bodies_are_explicit():
    source = EXTRACTOR.read_text(encoding="utf-8")
    _assert_state(source)
    _assert_delegate_bodies(source)


def test_package_export_and_permanent_aliases_keep_identity():
    module = sys.modules["linkedin_mcp_server.linkedin.extractor"]
    assert LinkedInExtractor is module.LinkedInExtractor
    for name, owner in PERMANENT_ALIASES.items():
        assert getattr(module, name) is owner


def test_package_dependencies_are_one_way_acyclic_and_layered():
    _assert_package_dependencies(_sources(LINKEDIN))


def test_imports_canonicalize_absolute_and_relative_from_imports():
    path = Path("linkedin_mcp_server/linkedin/nested/module.py")
    source = """
from linkedin_mcp_server import process_protocol
from .. import capture
from ..capture import SectionCapture
from ...config import settings
"""

    imports = _imports(path, source)

    assert "linkedin_mcp_server.process_protocol" in imports
    assert "linkedin_mcp_server.linkedin.capture" in imports
    assert "linkedin_mcp_server.config" in imports


def test_obsolete_extractor_seams_and_private_accesses_are_absent():
    sources = {**_sources(PACKAGE), **_sources(ROOT / "tests")}
    _assert_no_obsolete_extractor_seams(sources)
    _assert_no_private_facade_accesses(sources)


@pytest.mark.parametrize(
    "mutate,guard",
    [
        (
            lambda value: value.replace(
                "async def get_page_text", "async def page_text", 1
            ),
            _assert_facade_shape,
        ),
        (
            lambda value: value.replace(
                "async def get_page_text", "def get_page_text", 1
            ),
            _assert_facade_shape,
        ),
        (
            lambda value: value.replace(
                "self._content = content",
                "self._content = content\n        self._page = page",
                1,
            ),
            _assert_state,
        ),
        (
            lambda value: value.replace(
                "self._jobs.search_jobs", "self._posts.search_jobs", 1
            ),
            _assert_delegate_bodies,
        ),
        (
            lambda value: value.replace(
                "            keywords,\n            location,",
                "            location,\n            keywords,",
                1,
            ),
            _assert_delegate_bodies,
        ),
    ],
)
def test_facade_ast_guards_reject_representative_mutations(mutate, guard):
    with pytest.raises(AssertionError):
        guard(mutate(EXTRACTOR.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "path,addition",
    [
        (
            Path("linkedin_mcp_server/linkedin/content.py"),
            "from . import capture\n",
        ),
        (
            Path("linkedin_mcp_server/linkedin/content.py"),
            "from .capture import SectionCapture\n",
        ),
        (
            Path("linkedin_mcp_server/linkedin/content.py"),
            "from linkedin_mcp_server import process_protocol\n",
        ),
        (
            Path("linkedin_mcp_server/linkedin/content.py"),
            "from .. import process_protocol\n",
        ),
        (
            Path("linkedin_mcp_server/linkedin/content.py"),
            "from linkedin_mcp_server.daemon.owner import owner\n",
        ),
        (
            Path("linkedin_mcp_server/linkedin/content.py"),
            "from linkedin_mcp_server.linkedin import LinkedInExtractor\n",
        ),
    ],
)
def test_dependency_guards_reject_cycles_layers_and_reverse_imports(path, addition):
    sources = _sources(LINKEDIN)
    sources[path] = addition + sources[path]
    with pytest.raises(AssertionError):
        _assert_package_dependencies(sources)


@pytest.mark.parametrize(
    "path,addition",
    [
        (
            Path("linkedin_mcp_server/tools/feed.py"),
            "from linkedin_mcp_server.linkedin.extractor import LinkedInExtractor\n",
        ),
        (
            Path("tests/test_tools.py"),
            "import linkedin_mcp_server.linkedin.extractor as extractor_module\n"
            "patch.object(extractor_module, '_drain_listener_tasks', fake)\n",
        ),
        (
            Path("tests/test_tools.py"),
            "import linkedin_mcp_server.linkedin.extractor as extractor_module\n"
            "monkeypatch.setattr("
            "extractor_module, '_drain_listener_tasks', fake, raising=False)\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "from linkedin_mcp_server.linkedin import extractor as extractor_module\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "import linkedin_mcp_server.linkedin\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "import linkedin_mcp_server.linkedin as pages\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "from linkedin_mcp_server import linkedin\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "from linkedin_mcp_server import linkedin as linkedin_package\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "from linkedin_mcp_server.linkedin import LinkedInExtractor\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "from linkedin_mcp_server.linkedin import LinkedInExtractor as Facade\n",
        ),
        (
            Path("linkedin_mcp_server/server.py"),
            "from linkedin_mcp_server.linkedin import *\n",
        ),
        (
            Path("tests/test_tools.py"),
            "from unittest.mock import patch\npatch('linkedin_mcp_server.linkedin.extractor.logger')\n",
        ),
    ],
)
def test_obsolete_extractor_seam_guard_rejects_mutations(path, addition):
    sources = {path: addition}
    with pytest.raises(AssertionError):
        _assert_no_obsolete_extractor_seams(sources)


@pytest.mark.parametrize(
    "source",
    [
        "import linkedin_mcp_server.linkedin\n",
        "import linkedin_mcp_server.linkedin as pages\n",
        "from linkedin_mcp_server import linkedin\n",
        "from linkedin_mcp_server import linkedin as linkedin_package\n",
        "from linkedin_mcp_server.linkedin import LinkedInExtractor\n",
        "from linkedin_mcp_server.linkedin import LinkedInExtractor as Facade\n",
        "from linkedin_mcp_server.linkedin import *\n",
    ],
)
def test_approved_facade_consumers_accept_equivalent_import_forms(source):
    _assert_no_obsolete_extractor_seams(
        {Path("linkedin_mcp_server/dependencies.py"): source}
    )


def test_non_facade_package_imports_and_unrelated_scopes_are_allowed():
    _assert_no_obsolete_extractor_seams(
        {
            Path("linkedin_mcp_server/tools/feed.py"): (
                "from linkedin_mcp_server.linkedin import contracts, fields\n"
                "from linkedin_mcp_server.linkedin.contracts import ExtractedSection\n"
                "\n"
                "def unrelated(pages):\n"
                "    return pages.LinkedInExtractor\n"
            )
        }
    )


@pytest.mark.parametrize(
    "addition",
    [
        "extractor = LinkedInExtractor(page)\nextractor._content\n",
        "patch.object(LinkedInExtractor, '_content', replacement)\n",
        "from linkedin_mcp_server.linkedin import LinkedInExtractor as Facade\n"
        "subject = Facade(page)\n"
        "patch.object(subject, '_content', fake)\n",
    ],
)
def test_private_facade_access_guard_rejects_mutations(addition):
    with pytest.raises(AssertionError):
        _assert_no_private_facade_accesses({Path("tests/synthetic.py"): addition})


def test_signature_guard_rejects_a_mutated_default():
    class MutatedFacade:
        pass

    for name in PUBLIC_SIGNATURES:
        setattr(MutatedFacade, name, getattr(LinkedInExtractor, name))

    async def get_page_text(self, unexpected: bool = False) -> str:
        return ""

    setattr(MutatedFacade, "get_page_text", get_page_text)
    with pytest.raises(AssertionError):
        _assert_runtime_signatures(MutatedFacade)
