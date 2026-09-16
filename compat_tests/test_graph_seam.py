"""Dependency-light checks for the upstream-compatible graph and dotenv seams."""

import importlib.util
import os
import runpy
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_analyst_execution():
    name = "_quanttrade_analyst_execution_test"
    path = ROOT / "tradingagents" / "graph" / "analyst_execution.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def load_graph_setup(monkeypatch):
    package_name = "_quanttrade_graph_seam_test"
    package = types.ModuleType(package_name)
    package.__path__ = []
    monkeypatch.setitem(sys.modules, package_name, package)

    analyst_path = ROOT / "tradingagents" / "graph" / "analyst_execution.py"
    analyst_name = package_name + ".analyst_execution"
    analyst_spec = importlib.util.spec_from_file_location(analyst_name, analyst_path)
    analyst_module = importlib.util.module_from_spec(analyst_spec)
    monkeypatch.setitem(sys.modules, analyst_name, analyst_module)
    analyst_spec.loader.exec_module(analyst_module)

    conditional = types.ModuleType(package_name + ".conditional_logic")
    conditional.ConditionalLogic = object
    monkeypatch.setitem(sys.modules, conditional.__name__, conditional)

    class FakeStateGraph:
        def __init__(self, _state):
            self.nodes = {}

        def add_node(self, name, node):
            self.nodes[name] = node

        def add_edge(self, *_args):
            pass

        def add_conditional_edges(self, *_args):
            pass

    graph_module = types.ModuleType("langgraph.graph")
    graph_module.END = "END"
    graph_module.START = "START"
    graph_module.StateGraph = FakeStateGraph
    prebuilt = types.ModuleType("langgraph.prebuilt")
    prebuilt.ToolNode = object
    monkeypatch.setitem(sys.modules, "langgraph", types.ModuleType("langgraph"))
    monkeypatch.setitem(sys.modules, "langgraph.graph", graph_module)
    monkeypatch.setitem(sys.modules, "langgraph.prebuilt", prebuilt)

    tradingagents = types.ModuleType("tradingagents")
    tradingagents.__path__ = []
    agents = types.ModuleType("tradingagents.agents")
    agents.__path__ = []

    def default_factory(name):
        return lambda *_args: "default:" + name

    for name in (
        "create_aggressive_debator",
        "create_bear_researcher",
        "create_bull_researcher",
        "create_conservative_debator",
        "create_fundamentals_analyst",
        "create_market_analyst",
        "create_msg_delete",
        "create_neutral_debator",
        "create_news_analyst",
        "create_portfolio_manager",
        "create_research_manager",
        "create_sentiment_analyst",
        "create_trader",
    ):
        setattr(agents, name, default_factory(name))
    utils = types.ModuleType("tradingagents.agents.utils")
    utils.__path__ = []
    states = types.ModuleType("tradingagents.agents.utils.agent_states")
    states.AgentState = dict
    monkeypatch.setitem(sys.modules, "tradingagents", tradingagents)
    monkeypatch.setitem(sys.modules, "tradingagents.agents", agents)
    monkeypatch.setitem(sys.modules, "tradingagents.agents.utils", utils)
    monkeypatch.setitem(sys.modules, "tradingagents.agents.utils.agent_states", states)

    setup_name = package_name + ".setup"
    setup_spec = importlib.util.spec_from_file_location(
        setup_name, ROOT / "tradingagents" / "graph" / "setup.py"
    )
    setup_module = importlib.util.module_from_spec(setup_spec)
    monkeypatch.setitem(sys.modules, setup_name, setup_module)
    setup_spec.loader.exec_module(setup_module)
    return setup_module


def test_dependency_light_factory_override_seam():
    module = load_analyst_execution()
    defaults = {"market": lambda: "default", "news": lambda: "news"}

    def override():
        return "frozen"

    merged = module.merge_analyst_factories(defaults, {"market": override})
    assert merged["market"] is override
    assert merged["news"] is defaults["news"]
    assert defaults["market"]() == "default"


def test_factory_override_seam_rejects_topology_expansion():
    module = load_analyst_execution()
    with pytest.raises(ValueError):
        module.merge_analyst_factories({"market": lambda: None}, {"unknown": lambda: None})
    with pytest.raises(TypeError):
        module.merge_analyst_factories({"market": lambda: None}, {"market": object()})


def test_graph_setup_uses_override_without_changing_topology(monkeypatch):
    module = load_graph_setup(monkeypatch)

    def frozen_market():
        return "frozen:market"

    conditional = types.SimpleNamespace(
        should_continue_market=lambda *_args: None,
        should_continue_debate=lambda *_args: None,
        should_continue_risk_analysis=lambda *_args: None,
    )
    setup = module.GraphSetup(
        object(),
        object(),
        {"market": "frozen:tools"},
        conditional,
        analyst_factories={"market": frozen_market},
    )
    workflow = setup.setup_graph(["market"])
    assert workflow.nodes["Market Analyst"] == "frozen:market"
    assert workflow.nodes["tools_market"] == "frozen:tools"
    assert "Portfolio Manager" in workflow.nodes


def run_initializer(monkeypatch, disable_value):
    calls = []
    dotenv = types.ModuleType("dotenv")
    dotenv.find_dotenv = lambda *args, **kwargs: (args, kwargs)
    dotenv.load_dotenv = lambda *args, **kwargs: calls.append((args, kwargs))
    monkeypatch.setitem(sys.modules, "dotenv", dotenv)
    monkeypatch.setitem(sys.modules, "langchain_core", types.ModuleType("langchain_core"))
    if disable_value is None:
        monkeypatch.delenv("TRADINGAGENTS_DISABLE_DOTENV", raising=False)
    else:
        monkeypatch.setenv("TRADINGAGENTS_DISABLE_DOTENV", disable_value)
    runpy.run_path(str(ROOT / "tradingagents" / "__init__.py"))
    return calls


def test_default_import_still_loads_both_dotenv_files(monkeypatch):
    calls = run_initializer(monkeypatch, None)
    assert len(calls) == 2
    assert calls[1][1] == {"override": False}


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_explicit_dotenv_opt_out(monkeypatch, value):
    assert run_initializer(monkeypatch, value) == []


@pytest.mark.parametrize("value", ["", "0", "false", "off"])
def test_non_opt_out_values_preserve_default(monkeypatch, value):
    assert len(run_initializer(monkeypatch, value)) == 2


def test_quanttrade_package_import_does_not_set_dotenv_opt_out():
    import quanttrade_compat

    assert "TRADINGAGENTS_DISABLE_DOTENV" not in os.environ
    assert quanttrade_compat is not None
