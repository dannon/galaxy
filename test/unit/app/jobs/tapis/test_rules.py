"""Tests for the Tapis dynamic destination rules.

These are the routing fix: uploads / data-fetch / Galaxy-lib tools must go to a
LOCAL destination rather than reaching the Tapis runner and failing, and a user
with no linked Tapis identity must be told before the job is queued.
"""

import types

import pytest

from galaxy.jobs.mapper import JobMappingException
from galaxy.jobs.runners.util.tapis.rules.tapis import tapis_or_local
from galaxy.util.submodules import import_submodules


def test_rule_is_found_the_way_the_mapper_loads_rules_modules():
    # A dynamic destination's rules_module is walked as a package and only its
    # submodules are searched for the function (JobRunnerMapper), so the name
    # the sample job_conf uses has to resolve that way.
    modules = import_submodules("galaxy.jobs.runners.util.tapis.rules", ordered=True)
    assert any(getattr(module, "tapis_or_local", None) for module in modules)


def _tool(tool_id="cat1", tool_type="default", requires_python=False):
    return types.SimpleNamespace(
        id=tool_id,
        old_id=tool_id,
        tool_type=tool_type,
        requires_galaxy_python_environment=requires_python,
    )


def _wrapper(tool):
    # check_supported() inspects the wrapper's tool; give it a real one so the
    # surface gate makes a genuine decision rather than failing closed.
    return types.SimpleNamespace(tool=tool, get_id_tag=lambda: "1")


def _user(providers=()):
    return types.SimpleNamespace(social_auth=[types.SimpleNamespace(provider=p) for p in providers])


@pytest.mark.parametrize("tool_id", ["__DATA_FETCH__", "upload1", "export_remote"])
def test_galaxy_machinery_routes_local(tool_id):
    # __DATA_FETCH__ backs every upload -- if this routes to Tapis, data import breaks.
    assert tapis_or_local(None, _tool(tool_id), _user(["tapis"]), tapis_environment="T", local_environment="L") == "L"


@pytest.mark.parametrize("tool_type", ["expression", "interactive", "data_source"])
def test_unstageable_tool_types_route_local(tool_type):
    assert (
        tapis_or_local(None, _tool(tool_type=tool_type), _user(["tapis"]), tapis_environment="T", local_environment="L")
        == "L"
    )


def test_tool_requiring_galaxy_python_routes_local():
    assert (
        tapis_or_local(
            None, _tool(requires_python=True), _user(["tapis"]), tapis_environment="T", local_environment="L"
        )
        == "L"
    )


def test_tool_outside_the_supported_surface_routes_local():
    # The runner would reject this at queue time; the rule should route it
    # locally instead of letting it get that far.
    tool = _tool(tool_type="cwl")
    assert tapis_or_local(_wrapper(tool), tool, _user(["tapis"]), tapis_environment="T", local_environment="L") == "L"


def test_ordinary_tool_with_linked_identity_routes_to_tapis():
    tool = _tool()
    assert tapis_or_local(_wrapper(tool), tool, _user(["tapis"]), tapis_environment="T", local_environment="L") == "T"


def test_unlinked_user_is_told_before_the_job_is_queued():
    tool = _tool()
    with pytest.raises(JobMappingException, match="not linked"):
        tapis_or_local(_wrapper(tool), tool, _user(["google"]), tapis_environment="T", local_environment="L")


def test_anonymous_user_is_refused_with_a_readable_message():
    tool = _tool()
    with pytest.raises(JobMappingException, match="signed-in"):
        tapis_or_local(_wrapper(tool), tool, None, tapis_environment="T", local_environment="L")
