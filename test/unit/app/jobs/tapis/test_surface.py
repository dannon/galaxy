"""Unit tests for the bounded supported-surface gate.

Pure logic -- no Galaxy import. Uses lightweight fakes so accept/reject decisions
and the specific reason strings are asserted without a Galaxy environment.
"""

from __future__ import annotations

from typing import (
    Any,
)

import pytest

from galaxy.jobs.runners.util.tapis.surface import (
    check_supported,
    SUPPORTED_TOOL_TYPES,
    SurfaceDecision,
)


class FakeTool:
    """Minimal stand-in for a Galaxy Tool -- only what the gate inspects."""

    def __init__(
        self,
        *,
        tool_type: str = "default",
        interpreter: str | None = None,
        requires_galaxy_python_environment: bool = False,
        id: str | None = "cat1",
        old_id: str | None = None,
        command: str | None = "cat '$input' > '$output'",
        shell_command: str | None = None,
    ) -> None:
        self.tool_type = tool_type
        self.interpreter = interpreter
        self.requires_galaxy_python_environment = requires_galaxy_python_environment
        self.id = id
        self.old_id = old_id
        self.command = command
        self.shell_command = shell_command


class FakeJobWrapper:
    def __init__(self, tool: Any) -> None:
        self.tool = tool


def _decide(**tool_kw: Any) -> SurfaceDecision:
    return check_supported(FakeJobWrapper(FakeTool(**tool_kw)))


def _joined(decision: SurfaceDecision) -> str:
    return " || ".join(decision.reasons)


# -- accept ---------------------------------------------------------------


def test_plain_default_tool_is_supported():
    decision = _decide()
    assert decision.supported is True
    assert decision.reasons == []


def test_ce_routed_macros_are_not_rejected():
    # __tool_directory__ / __new_file_path__ DO route through the ComputeEnvironment,
    # so they must NOT be treated as forbidden local-path injections.
    decision = _decide(command="run --tool $__tool_directory__/x.py --out $__new_file_path__/o")
    assert decision.supported is True, _joined(decision)


def test_bare_object_without_special_attrs_is_supported():
    # getattr defaults must make an attribute-light object pass rather than crash.
    class Bare:
        tool_type = "default"

    decision = check_supported(FakeJobWrapper(Bare()))
    assert decision.supported is True, _joined(decision)


# -- reject: tool type ----------------------------------------------------


def test_cwl_tool_rejected():
    decision = _decide(tool_type="cwl")
    assert decision.supported is False
    assert "CWL" in _joined(decision)


def test_interactive_tool_rejected():
    decision = _decide(tool_type="interactive")
    assert decision.supported is False
    assert "interactive" in _joined(decision)


def test_data_source_tool_rejected():
    decision = _decide(tool_type="data_source")
    assert decision.supported is False
    assert "data_source" in _joined(decision)


def test_unknown_tool_type_gets_generic_reason():
    decision = _decide(tool_type="set_metadata")
    assert decision.supported is False
    assert "set_metadata" in _joined(decision)
    assert "supported surface" in _joined(decision)


def test_default_is_the_only_allowed_type():
    # Guard the allow-list intent: keep the surface bounded to 'default'.
    assert SUPPORTED_TOOL_TYPES == frozenset({"default"})


# -- reject: legacy interpreter ------------------------------------------


def test_legacy_interpreter_rejected():
    decision = _decide(interpreter="python")
    assert decision.supported is False
    assert "interpreter" in _joined(decision)


# -- reject: requires galaxy python --------------------------------------


def test_requires_galaxy_python_rejected():
    decision = _decide(requires_galaxy_python_environment=True)
    assert decision.supported is False
    assert "Galaxy's Python environment" in _joined(decision)


def test_requires_galaxy_python_property_raising_is_conservative():
    class ExplodingTool:
        tool_type = "default"
        interpreter = None
        id = "cat1"
        old_id = None
        command = "cat x"
        shell_command = None

        @property
        def requires_galaxy_python_environment(self):
            raise RuntimeError("app.config not available")

    decision = check_supported(FakeJobWrapper(ExplodingTool()))
    assert decision.supported is False
    assert "could not evaluate requires_galaxy_python_environment" in _joined(decision)


# -- reject: upload / data-fetch ids -------------------------------------


@pytest.mark.parametrize("tool_id", ["upload1", "__DATA_FETCH__", "send_to_cloud"])
def test_upload_and_data_fetch_ids_rejected(tool_id):
    decision = check_supported(FakeJobWrapper(FakeTool(id=tool_id, tool_type="default")))
    assert decision.supported is False
    assert "upload/data-fetch" in _joined(decision)


def test_data_fetch_detected_via_old_id():
    decision = _decide(id="toolshed.example/repos/x/data_fetch/1.0", old_id="__DATA_FETCH__")
    assert decision.supported is False
    assert "upload/data-fetch" in _joined(decision)


# -- reject: local-path macros in the command ----------------------------


@pytest.mark.parametrize(
    "token",
    [
        "$__local_working_directory__/x",
        "$__app__.config.foo",
        "$GALAXY_DATA_INDEX_DIR/loc",
        "$__tool_data_path__/loc",
        "$GALAXY_ROOT_DIR/lib",
        "$__root_dir__/lib",
        "cat $inputs.paths_as_file()",
    ],
)
def test_forbidden_command_macros_rejected(token):
    decision = _decide(command=f"tool {token} > out")
    assert decision.supported is False, token
    assert "command template references" in _joined(decision)


def test_forbidden_macro_detected_in_shell_command():
    decision = _decide(command="", shell_command="echo $__app__.config.data_dir")
    assert decision.supported is False
    assert "__app__" in _joined(decision)


# -- composition ----------------------------------------------------------


def test_reasons_accumulate():
    decision = _decide(
        interpreter="python",
        requires_galaxy_python_environment=True,
        command="run $__app__.config.x",
    )
    assert decision.supported is False
    assert len(decision.reasons) >= 3


# -- degenerate inputs ----------------------------------------------------


def test_missing_tool_rejected():
    decision = check_supported(FakeJobWrapper(None))
    assert decision.supported is False
    assert "no resolvable tool" in _joined(decision)


def test_job_wrapper_without_tool_attr_rejected():
    decision = check_supported(object())
    assert decision.supported is False
