"""
No LLM leaks — every model call must pass the budget guard.

CLAUDE.md invariant 12: no code path may reach a provider except through
`LLMBridge`, and therefore through `llm_budget.check_and_reserve()`. This suite
enforces that structurally, because it was violated in five places at once and
every one of them was invisible until the meter was added:

  1. `LLMAnalysisService.analyze_file()`        direct Gemini SDK, unmetered
  2. `LLMAnalysisService.validate_job_page_image()`  direct Gemini SDK, unmetered
  3. `_get_gemini_response()` fallback         sent TEXT to Gemini whenever the
                                               bridge errored — including when
                                               the budget guard REFUSED the call,
                                               so a refusal still spent money
  4. `POST /admin/test-llm`                    built its own model and called
                                               generate_content("Ping")
  5. `LLMAnalysisService.__init__`             held a live model handle, so any
                                               future line could quietly use it

A grep-based test is unusual, but the defect class is "somebody adds a direct
SDK call", and only a structural check catches that. Reviewing for it by hand is
exactly what failed.
"""

import ast
import inspect
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# The single file permitted to touch a provider SDK or endpoint.
BRIDGE = PROJECT_ROOT / "agents" / "core" / "llm_bridge.py"

# Runtime application code. Root-level legacy scripts and `scratch/` are
# excluded: they are standalone tools, not reachable from the served app.
RUNTIME_DIRS = [PROJECT_ROOT / "app", PROJECT_ROOT / "agents"]


def _runtime_py_files():
    for d in RUNTIME_DIRS:
        for path in d.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            if path.resolve() == BRIDGE.resolve():
                continue
            yield path


def _parse_or_none(path):
    """
    Parse a runtime file, or return None if it is not valid Python.

    Two files in agents/ are truncated fragments that begin mid-function and
    cannot be parsed or imported at all — see
    test_every_runtime_file_is_valid_python, which reports them explicitly. The
    leak scans skip them rather than erroring, so a broken file cannot mask a
    real leak elsewhere.
    """
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return None


#: Truncated fragments, known-broken and tracked in PENDING_ACTIONS (P2).
#: Listed explicitly so that a NEW unparseable file fails the suite instead of
#: being silently tolerated.
KNOWN_UNPARSEABLE = {
    "agents/interview_preparation_agent/interview_preparation_agent.py",
    "agents/network_agent/network_agent.py",
}


class TestNoDirectProviderAccess:
    def test_no_runtime_module_imports_a_provider_sdk(self):
        """
        Only the bridge may import a provider SDK. An import elsewhere is how
        an unmetered call gets written next.
        """
        banned = {"google.generativeai", "anthropic", "openai"}
        offenders = []

        for path in _runtime_py_files():
            tree = _parse_or_none(path)
            if tree is None:
                continue
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for n in names:
                    root = n.split(".")[0]
                    if n in banned or root in {"anthropic", "openai"}:
                        offenders.append(
                            f"{path.relative_to(PROJECT_ROOT)}:{node.lineno} imports {n}"
                        )

        assert not offenders, (
            "Provider SDKs may only be imported by agents/core/llm_bridge.py:\n  "
            + "\n  ".join(offenders)
        )

    def test_no_sdk_generate_content_call_outside_the_bridge(self):
        """
        `generate_content()` is the Gemini SDK's call method — but it is also the
        name of this app's own `SocialContentAgent.generate_content()`, so the
        bare attribute name proves nothing on its own.

        A call can only be an SDK call in a file that imported the SDK, so this
        is scoped to those files. Combined with
        test_no_runtime_module_imports_a_provider_sdk (which currently allows
        none), an SDK call outside the bridge would trip both.
        """
        offenders = []
        for path in _runtime_py_files():
            tree = _parse_or_none(path)
            if tree is None:
                continue

            imports_sdk = any(
                (isinstance(n, ast.Import)
                 and any(a.name.startswith("google.generativeai") for a in n.names))
                or (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("google"))
                for n in ast.walk(tree)
            )
            if not imports_sdk:
                continue

            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "generate_content"):
                    offenders.append(f"{path.relative_to(PROJECT_ROOT)}:{node.lineno}")

        assert not offenders, (
            "Direct SDK generate_content() calls bypass the budget guard:\n  "
            + "\n  ".join(offenders)
        )

    def test_no_runtime_module_posts_to_a_provider_endpoint(self):
        """A hand-rolled HTTP call to a provider is a leak like any other."""
        hosts = [
            "api.deepseek.com",
            "generativelanguage.googleapis.com",
            "api.anthropic.com",
            "api.openai.com",
        ]
        offenders = []
        for path in _runtime_py_files():
            text = path.read_text(encoding="utf-8")
            for host in hosts:
                if host in text:
                    offenders.append(f"{path.relative_to(PROJECT_ROOT)} references {host}")

        assert not offenders, (
            "Provider endpoints may only appear in the bridge:\n  "
            + "\n  ".join(offenders)
        )

    def test_every_runtime_file_is_valid_python(self):
        """
        A file that cannot be parsed cannot be scanned for leaks, so a broken
        file is a hole in this suite's coverage as well as dead weight.

        `interview_preparation_agent.py` and `network_agent.py` are truncated
        fragments that start mid-function. This corrects an earlier audit note
        that called them "complete with tests but wired to nothing" — they are
        not complete, and could never have been imported.
        """
        broken = []
        for path in _runtime_py_files():
            if _parse_or_none(path) is None:
                broken.append(path.relative_to(PROJECT_ROOT).as_posix())

        assert set(broken) <= KNOWN_UNPARSEABLE, (
            "New unparseable runtime file(s) — they cannot be leak-scanned:\n  "
            + "\n  ".join(sorted(set(broken) - KNOWN_UNPARSEABLE))
        )

    def test_llm_analysis_holds_no_model_handle(self):
        """
        The service used to keep a live `genai.GenerativeModel`. A handle in
        scope is a leak waiting for its first caller.
        """
        from app.services.llm_analysis import LLMAnalysisService
        svc = LLMAnalysisService()
        assert not hasattr(svc, "model") or svc.model is None, (
            "LLMAnalysisService must not hold a provider model handle"
        )


class TestEveryBridgeEntryPointIsMetered:
    """
    The bridge's three public methods are the whole surface. Each must reserve
    budget before reaching a provider.
    """

    @pytest.mark.parametrize("method", ["text", "vision", "multimodal"])
    def test_public_method_calls_check_and_reserve(self, method):
        from agents.core.llm_bridge import LLMBridge
        src = inspect.getsource(getattr(LLMBridge, method))
        assert "check_and_reserve" in src, (
            f"LLMBridge.{method}() must pass through the budget guard"
        )

    def test_bridge_public_surface_has_not_grown_unnoticed(self):
        """
        A new public method is a new way to reach a provider. If this fails,
        either meter the new method or add it here deliberately.
        """
        from agents.core.llm_bridge import LLMBridge
        public = {
            n for n, _ in inspect.getmembers(LLMBridge, inspect.isfunction)
            if not n.startswith("_")
        }
        assert public == {"text", "vision", "multimodal",
                          "is_available", "vision_available"}, (
            f"Unexpected public bridge surface: {sorted(public)}"
        )


class TestNoTextFallbackToVisionProvider:
    def test_text_response_helper_has_no_gemini_fallback(self):
        """
        The removed fallback fired on ANY bridge error, and a budget refusal is
        an error — so a call the guard had just refused went to Gemini and spent
        money anyway. Refusal must stay refused.
        """
        from app.services.llm_analysis import LLMAnalysisService
        src = inspect.getsource(LLMAnalysisService._get_text_response)
        assert "generate_content" not in src
        assert "self.model" not in src

    @pytest.mark.asyncio
    async def test_refused_text_call_does_not_reach_any_provider(self):
        """End-to-end: a refusal returns, and nothing is sent anywhere."""
        from unittest.mock import patch
        import agents.core.llm_bridge as bridge_mod
        from agents.core.llm_bridge import LLMBridge, LLMTier
        from app.services.llm_budget import BudgetDecision

        bridge = LLMBridge(deepseek_api_key="k", gemini_api_key=None)
        refusal = BudgetDecision(False, "Daily deepseek limit reached.", "deepseek", 200)

        with patch.object(bridge_mod, "check_and_reserve", return_value=refusal), \
             patch.object(bridge_mod.requests, "post") as post:
            result = await bridge.text("hello", LLMTier.MICRO)
            assert post.call_count == 0

        assert result["llm_refused"] is True


class TestVisionIsRoutedToGemini:
    """
    DeepSeek has no vision capability, so anything visual MUST reach Gemini —
    and only Gemini.
    """

    @pytest.mark.asyncio
    async def test_vision_reserves_against_gemini_not_deepseek(self):
        from unittest.mock import patch
        import agents.core.llm_bridge as bridge_mod
        from agents.core.llm_bridge import LLMBridge

        bridge = LLMBridge(deepseek_api_key="k", gemini_api_key="g")
        bridge._gemini_vision_model = object()   # pretend the SDK built one
        seen = {}

        def _spy(provider, prompt="", db=None):
            from app.services.llm_budget import BudgetDecision
            seen["provider"] = provider
            return BudgetDecision(False, "stop here", provider, 0)

        with patch.object(bridge_mod, "check_and_reserve", _spy):
            await bridge.vision("what is this", b"\x89PNG")
        assert seen["provider"] == "gemini"

        seen.clear()
        with patch.object(bridge_mod, "check_and_reserve", _spy):
            await bridge.multimodal("read this", b"%PDF-1.4", "application/pdf")
        assert seen["provider"] == "gemini"

    @pytest.mark.asyncio
    async def test_text_reserves_against_deepseek(self):
        from unittest.mock import patch
        import agents.core.llm_bridge as bridge_mod
        from agents.core.llm_bridge import LLMBridge, LLMTier
        from app.services.llm_budget import BudgetDecision

        bridge = LLMBridge(deepseek_api_key="k", gemini_api_key="g")
        seen = {}

        def _spy(provider, prompt="", db=None):
            seen["provider"] = provider
            return BudgetDecision(False, "stop here", provider, 0)

        with patch.object(bridge_mod, "check_and_reserve", _spy):
            await bridge.text("hello", LLMTier.MICRO)
        assert seen["provider"] == "deepseek"

    @pytest.mark.asyncio
    async def test_vision_without_gemini_key_is_reported_not_silently_skipped(self):
        """
        If Gemini is unconfigured, every visual feature is dead. That is an
        operator problem and must surface, not degrade quietly.
        """
        from agents.core.llm_bridge import LLMBridge
        bridge = LLMBridge(deepseek_api_key="k", gemini_api_key=None)
        assert bridge.vision_available() is False

        result = await bridge.vision("what is this", b"\x89PNG")
        assert "error" in result
        assert "gemini" in result["error"].lower()

    def test_document_analysis_uses_the_bridge_for_scanned_files(self):
        """
        Scanned CVs and certificates are the main visual workload. They arrive
        as PDFs and JPEGs, which is why `multimodal()` exists alongside
        `vision()`.
        """
        from app.services.llm_analysis import LLMAnalysisService
        src = inspect.getsource(LLMAnalysisService.analyze_file)
        assert "multimodal" in src, "scanned files must go through the bridge"
        # Whether it ALSO calls the SDK is settled by the AST scans above.
        # Asserting on source text here would trip over comments that merely
        # mention the removed call.


class TestAdminTestEndpointIsMetered:
    def test_admin_test_llm_goes_through_the_bridge(self):
        """
        It used to build its own model and ping it — unmetered spend behind a
        button an admin could hold down.
        """
        import app.main as main
        src = inspect.getsource(main.admin_test_llm)
        assert "build_bridge_from_settings" in src, (
            "the connectivity test must go through the metered bridge"
        )

    @pytest.mark.asyncio
    async def test_admin_test_llm_rejects_removed_providers(self):
        """
        Calling the handler directly rather than over HTTP: the point under test
        is the provider whitelist, not the admin dependency.
        """
        import app.main as main
        body = await main.admin_test_llm({"provider": "claude"}, admin_user=None)
        assert body["success"] is False
        assert "unsupported" in body["error"].lower()

    @pytest.mark.asyncio
    async def test_admin_test_llm_surfaces_a_budget_refusal_as_such(self):
        """
        An admin pressing "test" while the cap is spent must be told the budget
        refused it, not that the provider is broken.
        """
        from unittest.mock import patch
        import agents.core.llm_bridge as bridge_mod
        import app.main as main
        from app.services.llm_budget import BudgetDecision

        refusal = BudgetDecision(False, "Daily deepseek limit of 200 calls reached.",
                                 "deepseek", 200)
        with patch.object(bridge_mod, "check_and_reserve", return_value=refusal), \
             patch.object(bridge_mod.LLMBridge, "is_available", lambda self: True):
            body = await main.admin_test_llm({"provider": "deepseek"}, admin_user=None)

        assert body["success"] is False
        assert body.get("refused_by_budget") is True
