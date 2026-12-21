"""Tests for AspenPlusWrapper's integration of the vendored aspen_interface library.

The real library needs Windows + Aspen Plus, so it is replaced by a fake module
that reproduces its problematic side effects: print() to stdout and os.chdir().
"""

import os
import sys
import types
from typing import Any

import pytest

from aspenplus_mcp.aspen_wrapper import RUN_STATUS_NODE, AspenPlusWrapper


class FakeNode:
    def __init__(self, value: Any = None) -> None:
        self.Value = value


class FakeTree:
    def __init__(self) -> None:
        self.nodes: dict[str, FakeNode] = {}

    def FindNode(self, path: str) -> FakeNode:
        return self.nodes.setdefault(path, FakeNode())


class FakeDocument:
    """Stand-in for the Apwn.Document COM object."""

    def __init__(self) -> None:
        self.Tree = FakeTree()
        self.closed = False

    def Close(self, *args: Any) -> None:
        self.closed = True


class FakeSimulation:
    """Mimics aspen_interface.Simulation, including its side effects."""

    def __init__(self, AspenFileName: str, WorkingDirectoryPath: str, VISIBILITY: bool = True):
        print("The current Directory is :  ")
        os.chdir(WorkingDirectoryPath)
        print("The Aspen is active now.")
        self.AspenSimulation = FakeDocument()
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.run_status: Any = 8  # what Aspen writes to RUN_STATUS_NODE on a run

    def _noisy(self, name: str, *args: Any) -> None:
        print(f"{name} {args}")
        self.calls.append((name, args))

    def CloseAspen(self) -> None:
        self._noisy("CloseAspen")
        self.AspenSimulation.closed = True

    def EngineRun(self) -> None:
        self._noisy("EngineRun")
        self.AspenSimulation.Tree.nodes[RUN_STATUS_NODE] = FakeNode(self.run_status)

    def BlockPlace(self, *args: Any) -> None:
        self._noisy("BlockPlace", *args)

    def BlockDelete(self, *args: Any) -> None:
        self._noisy("BlockDelete", *args)

    def StreamPlace(self, *args: Any) -> None:
        self._noisy("StreamPlace", *args)

    def StreamConnect(self, *args: Any) -> None:
        self._noisy("StreamConnect", *args)

    def Save(self) -> None:
        self._noisy("Save")

    def SaveAs(self, *args: Any) -> None:
        self._noisy("SaveAs", *args)


class FailingSimulation(FakeSimulation):
    def BlockPlace(self, *args: Any) -> None:
        os.chdir("/")
        print("about to fail")
        raise RuntimeError("COM error")


@pytest.fixture
def fake_library(monkeypatch):
    """Install a fake aspenplus_mcp.aspen_interface module."""
    module = types.ModuleType("aspenplus_mcp.aspen_interface")
    module.Simulation = FakeSimulation
    monkeypatch.setitem(sys.modules, "aspenplus_mcp.aspen_interface", module)
    return module


@pytest.fixture
def wrapper(fake_library) -> AspenPlusWrapper:
    """Wrapper that believes it runs on Windows with pywin32 available."""
    w = AspenPlusWrapper()
    w._is_windows = True
    w.win32com = object()
    return w


@pytest.fixture
def sim_file(tmp_path) -> str:
    sim_dir = tmp_path / "sims"
    sim_dir.mkdir()
    return str(sim_dir / "process.bkp")


@pytest.fixture
def opened(wrapper, sim_file, capsys) -> AspenPlusWrapper:
    wrapper.open_file(sim_file, use_enhanced=True)
    capsys.readouterr()  # discard output from opening
    return wrapper


# --- open -----------------------------------------------------------------


def test_enhanced_open_keeps_stdout_clean(wrapper, sim_file, capsys):
    wrapper.open_file(sim_file, use_enhanced=True)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "The Aspen is active now." in captured.err


def test_enhanced_open_restores_working_directory(wrapper, sim_file):
    cwd = os.getcwd()

    wrapper.open_file(sim_file, use_enhanced=True)

    assert os.getcwd() == cwd


def test_enhanced_open_passes_file_and_directory(wrapper, sim_file, monkeypatch):
    seen = {}

    class RecordingSimulation(FakeSimulation):
        def __init__(self, AspenFileName, WorkingDirectoryPath, VISIBILITY=True):
            seen.update(name=AspenFileName, dir=WorkingDirectoryPath, visible=VISIBILITY)
            super().__init__(AspenFileName, WorkingDirectoryPath, VISIBILITY)

    monkeypatch.setattr(
        sys.modules["aspenplus_mcp.aspen_interface"], "Simulation", RecordingSimulation
    )

    wrapper.open_file(sim_file, use_enhanced=True)

    assert seen == {"name": "process.bkp", "dir": os.path.dirname(sim_file), "visible": False}


# --- node-path tools in enhanced mode ---------------------------------------


def test_get_value_works_in_enhanced_mode(opened):
    doc = opened.simulation.AspenSimulation
    doc.Tree.nodes["\\Data\\T"] = FakeNode(42.5)

    assert opened.aspen is doc
    assert opened.get_value("\\Data\\T") == 42.5


def test_set_value_works_in_enhanced_mode(opened):
    opened.set_value("\\Data\\T", 25)

    assert opened.simulation.AspenSimulation.Tree.nodes["\\Data\\T"].Value == 25


# --- vendored calls ---------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "args", "expected_call"),
    [
        ("run_simulation", (), ("EngineRun", ())),
        ("place_block", ("B1", "Mixer"), ("BlockPlace", ("B1", "Mixer"))),
        ("delete_block", ("B1",), ("BlockDelete", ("B1",))),
        ("place_stream", ("S1", "MATERIAL"), ("StreamPlace", ("S1", "MATERIAL"))),
        ("connect_stream", ("B1", "S1", "IN1"), ("StreamConnect", ("B1", "S1", "IN1"))),
        ("save_simulation", (), ("Save", ())),
        ("save_simulation", ("out.bkp",), ("SaveAs", ("out.bkp",))),
    ],
)
def test_vendored_calls_keep_stdout_clean(opened, capsys, method, args, expected_call):
    getattr(opened, method)(*args)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert expected_call[0] in captured.err
    assert opened.simulation.calls == [expected_call]


def test_working_directory_restored_when_library_raises(wrapper, sim_file, capsys, monkeypatch):
    monkeypatch.setattr(
        sys.modules["aspenplus_mcp.aspen_interface"], "Simulation", FailingSimulation
    )
    wrapper.open_file(sim_file, use_enhanced=True)
    cwd = os.getcwd()

    with pytest.raises(RuntimeError, match="COM error"):
        wrapper.place_block("B1", "Mixer")

    assert os.getcwd() == cwd
    assert capsys.readouterr().out == ""


# --- close ------------------------------------------------------------------


def test_close_in_enhanced_mode(opened, capsys):
    doc = opened.simulation.AspenSimulation

    opened.close()

    assert doc.closed
    assert opened.simulation is None
    assert opened.aspen is None
    assert capsys.readouterr().out == ""


def test_stdout_restored_after_vendored_call(opened):
    stdout = sys.stdout

    opened.place_block("B1", "Mixer")

    assert sys.stdout is stdout


# --- Mode / loaded state (regression tests) --------------------------------


class FakeArchiveDocument(FakeDocument):
    """Basic-mode document: InitFromArchive2 succeeds unless told to fail."""

    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.opened: list[str] = []

    def InitFromArchive2(self, path: str) -> None:
        if self.fail:
            raise OSError("file not found")
        self.opened.append(path)


class BrokenSimulation:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Apwn.Document dispatch failed")


def basic_capable(wrapper: AspenPlusWrapper, fail: bool = False) -> FakeArchiveDocument:
    """Give the wrapper a win32com whose Dispatch returns a fake document."""
    doc = FakeArchiveDocument(fail)
    wrapper.win32com = types.SimpleNamespace(Dispatch=lambda name: doc)
    return doc


def test_new_wrapper_is_not_loaded(wrapper):
    assert (wrapper.is_loaded, wrapper.mode, wrapper.current_file) == (False, "basic", None)


def test_enhanced_open_sets_mode_and_loaded(wrapper, sim_file):
    wrapper.open_file(sim_file, use_enhanced=True)

    assert (wrapper.mode, wrapper.is_loaded, wrapper.current_file) == ("enhanced", True, sim_file)
    assert wrapper.enhanced_fallback_reason is None


def test_enhanced_failure_falls_back_to_basic_and_keeps_reason(
    wrapper, fake_library, sim_file, monkeypatch
):
    monkeypatch.setattr(fake_library, "Simulation", BrokenSimulation)
    doc = basic_capable(wrapper)

    assert wrapper.open_file(sim_file, use_enhanced=True) is True

    assert wrapper.mode == "basic"
    assert wrapper.enhanced_fallback_reason == "RuntimeError: Apwn.Document dispatch failed"
    assert (wrapper.is_loaded, wrapper.current_file) == (True, sim_file)
    assert doc.opened == [sim_file]
    with pytest.raises(RuntimeError, match="Enhanced interface not available"):
        wrapper.place_block("B1", "Mixer")


def test_fallback_reason_cleared_on_next_successful_enhanced_open(
    wrapper, fake_library, sim_file, monkeypatch
):
    monkeypatch.setattr(fake_library, "Simulation", BrokenSimulation)
    basic_capable(wrapper)
    wrapper.open_file(sim_file, use_enhanced=True)
    monkeypatch.setattr(fake_library, "Simulation", FakeSimulation)

    wrapper.open_file(sim_file, use_enhanced=True)

    assert (wrapper.mode, wrapper.enhanced_fallback_reason) == ("enhanced", None)


def test_failed_basic_open_is_not_loaded(wrapper, sim_file):
    doc = basic_capable(wrapper, fail=True)

    with pytest.raises(OSError, match="file not found"):
        wrapper.open_file(sim_file)

    assert wrapper.is_loaded is False
    assert wrapper.current_file is None
    assert doc.closed is True  # the failed document is discarded ...
    assert wrapper.aspen is None  # ... not kept for the next open


def test_failed_open_after_successful_open_is_not_loaded(wrapper, sim_file):
    doc = basic_capable(wrapper)
    wrapper.open_file(sim_file)
    doc.fail = True

    with pytest.raises(OSError):
        wrapper.open_file(sim_file + ".missing")

    assert wrapper.is_loaded is False


def test_close_resets_mode_and_loaded(opened):
    opened.close()

    assert (opened.mode, opened.is_loaded, opened.current_file) == ("basic", False, None)


def test_enhanced_open_without_pywin32_raises_instead_of_silent_success(fake_library, sim_file):
    """Without Windows/pywin32 neither open path used to run and open_file
    returned None, so the tool reported success (regression test)."""
    w = AspenPlusWrapper()
    w._is_windows = False
    w.win32com = None

    with pytest.raises(RuntimeError, match="pywin32 not available"):
        w.open_file(sim_file, use_enhanced=True)

    assert w.is_loaded is False


# --- Vendored class-level COM document (regression tests, found on Aspen Plus V14) ---


@pytest.fixture
def class_doc_library(monkeypatch):
    """Like the real library: ONE COM document stored on the class, created at import."""
    created: list[FakeArchiveDocument] = []

    class ClassDocSimulation(FakeSimulation):
        AspenSimulation = FakeArchiveDocument()

        def __init__(self, AspenFileName, WorkingDirectoryPath, VISIBILITY=True):
            print("noise")
            os.chdir(WorkingDirectoryPath)
            self.calls = []
            if self.AspenSimulation.closed:
                # what Aspen does when the closed document is reused
                raise RuntimeError("Unable to open file.")
            self.AspenSimulation.InitFromArchive2(os.path.abspath(AspenFileName))

    def ensure_dispatch(name):
        doc = FakeArchiveDocument()
        created.append(doc)
        return doc

    module = types.ModuleType("aspenplus_mcp.aspen_interface")
    module.Simulation = ClassDocSimulation
    monkeypatch.setitem(sys.modules, "aspenplus_mcp.aspen_interface", module)
    gencache = types.SimpleNamespace(EnsureDispatch=ensure_dispatch)
    return types.SimpleNamespace(cls=ClassDocSimulation, created=created, gencache=gencache)


@pytest.fixture
def class_doc_wrapper(class_doc_library) -> AspenPlusWrapper:
    w = AspenPlusWrapper()
    w._is_windows = True
    w.win32com = types.SimpleNamespace(
        Dispatch=lambda name: FakeArchiveDocument(), gencache=class_doc_library.gencache
    )
    return w


def test_close_releases_class_level_document(class_doc_wrapper, class_doc_library, sim_file):
    first_doc = class_doc_library.cls.AspenSimulation
    class_doc_wrapper.open_file(sim_file, use_enhanced=True)

    class_doc_wrapper.close()

    assert first_doc.closed is True
    assert class_doc_library.cls.AspenSimulation is None  # last reference dropped


def test_enhanced_reopen_after_close_uses_fresh_document(
    class_doc_wrapper, class_doc_library, sim_file
):
    """Reopening in enhanced mode used to reuse the closed class-level document and
    fail with "Unable to open file", falling back to basic mode."""
    class_doc_wrapper.open_file(sim_file, use_enhanced=True)
    class_doc_wrapper.close()

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)

    assert class_doc_wrapper.mode == "enhanced"
    assert class_doc_wrapper.enhanced_fallback_reason is None
    [fresh] = class_doc_library.created
    assert class_doc_wrapper.aspen is fresh
    assert fresh.opened == [sim_file]


def test_first_enhanced_open_keeps_import_time_document(
    class_doc_wrapper, class_doc_library, sim_file
):
    first_doc = class_doc_library.cls.AspenSimulation

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)

    assert class_doc_wrapper.aspen is first_doc
    assert class_doc_library.created == []


def test_enhanced_open_closes_open_basic_document(class_doc_wrapper, sim_file):
    """An open basic-mode document must be closed, not orphaned (it keeps
    AspenPlus.exe and a license alive)."""
    class_doc_wrapper.open_file(sim_file)
    basic_doc = class_doc_wrapper.aspen

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)

    assert basic_doc.closed is True
    assert class_doc_wrapper.mode == "enhanced"


# --- Clear errors for unknown node paths -----------------------------------


class NoneTree(FakeTree):
    def FindNode(self, path: str):
        return None  # what Aspen returns for an unknown path


@pytest.mark.parametrize("method, args", [("get_value", ()), ("set_value", (1.0,))])
def test_unknown_node_path_gives_clear_error(wrapper, sim_file, method, args):
    doc = basic_capable(wrapper)
    wrapper.open_file(sim_file)
    doc.Tree = NoneTree()
    path = "\\Data\\Streams\\NOPE\\Output\\X"

    with pytest.raises(LookupError) as exc:
        getattr(wrapper, method)(path, *args)

    assert str(exc.value).startswith(f"Node path not found: {path}.")
    assert "NoneType" not in str(exc.value)


# --- connect_stream: clear errors for unknown block/port --------------------


class DictTree:
    """Tree with only the given node paths; FindNode returns None otherwise (like Aspen)."""

    def __init__(self, *paths: str) -> None:
        self.paths = set(paths)

    def FindNode(self, path: str):
        if path not in self.paths:
            return None
        prefix = path + "\\"
        kids = sorted({p[len(prefix) :].split("\\")[0] for p in self.paths if p.startswith(prefix)})
        return types.SimpleNamespace(Elements=[types.SimpleNamespace(Name=k) for k in kids])


MIXER_TREE = (
    "\\Data\\Blocks\\M1",
    "\\Data\\Blocks\\M1\\Ports",
    "\\Data\\Blocks\\M1\\Ports\\F(IN)",
    "\\Data\\Blocks\\M1\\Ports\\P(OUT)",
)


def test_connect_stream_unknown_port_lists_available_ports(opened):
    opened.aspen.Tree = DictTree(*MIXER_TREE)

    with pytest.raises(LookupError) as exc:
        opened.connect_stream("M1", "S1", "IN1")

    assert str(exc.value) == "Port not found on block M1: IN1. Available ports: F(IN), P(OUT)"
    assert opened.simulation.calls == []  # library not called


def test_connect_stream_unknown_block(opened):
    opened.aspen.Tree = DictTree(*MIXER_TREE)

    with pytest.raises(LookupError, match="Block not found: NOPE"):
        opened.connect_stream("NOPE", "S1", "F(IN)")


def test_connect_stream_valid_port_calls_library(opened):
    opened.aspen.Tree = DictTree(*MIXER_TREE)

    assert opened.connect_stream("M1", "S1", "F(IN)") is True
    assert opened.simulation.calls == [("StreamConnect", ("M1", "S1", "F(IN)"))]


# --- close frees documents held only by reference cycles -------------------


def test_close_frees_document_kept_alive_by_reference_cycle(
    class_doc_wrapper, class_doc_library, sim_file
):
    """E.g. a traceback from a failed tool call can hold COM objects of the document
    in a reference cycle; close() must not leave AspenPlus.exe waiting for the next
    automatic GC run."""
    import gc
    import weakref

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)
    doc_ref = weakref.ref(class_doc_wrapper.aspen)
    cycle: dict = {"doc": class_doc_wrapper.aspen}
    cycle["self"] = cycle  # unreachable once `cycle` is deleted, freed only by gc
    del cycle

    gc.disable()
    try:
        class_doc_wrapper.close()
        assert doc_ref() is None
    finally:
        gc.enable()


# --- A failed open must not break later opens (found on Aspen Plus V14) ------


def fresh_documents(wrapper: AspenPlusWrapper, *fail: bool) -> list[FakeArchiveDocument]:
    """Dispatch returns a new document per call; the n-th fails InitFromArchive2 if fail[n]."""
    docs = [FakeArchiveDocument(f) for f in fail]
    it = iter(docs)
    wrapper.win32com = types.SimpleNamespace(Dispatch=lambda name: next(it))
    return docs


def test_open_after_failed_open_uses_fresh_document(wrapper, sim_file):
    """After a failed InitFromArchive2 Aspen refused every later file ("Unable to
    open file") until close_simulation was called."""
    bad, good = fresh_documents(wrapper, True, False)
    with pytest.raises(OSError):
        wrapper.open_file(sim_file + ".broken")

    assert wrapper.open_file(sim_file) is True

    assert bad.closed is True
    assert wrapper.aspen is good
    assert good.opened == [sim_file]
    assert (wrapper.is_loaded, wrapper.current_file) == (True, sim_file)


def test_open_after_failed_reopen_uses_fresh_document(wrapper, sim_file):
    first, second = fresh_documents(wrapper, False, False)
    wrapper.open_file(sim_file)
    first.fail = True
    with pytest.raises(OSError):
        wrapper.open_file(sim_file + ".broken")

    wrapper.open_file(sim_file)

    assert first.closed is True
    assert wrapper.aspen is second
    assert second.opened == [sim_file]


def test_failed_enhanced_open_releases_library_document(
    class_doc_wrapper, class_doc_library, sim_file
):
    """The library's document can be left half-open by a failed file; it must not be
    reused by the basic fallback or the next enhanced open."""
    import_doc = class_doc_library.cls.AspenSimulation
    import_doc.fail = True

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)  # falls back to basic

    assert class_doc_wrapper.mode == "basic"
    assert "file not found" in class_doc_wrapper.enhanced_fallback_reason
    assert import_doc.closed is True
    assert class_doc_library.cls.AspenSimulation is None
    assert class_doc_wrapper.aspen is not import_doc

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)

    assert class_doc_wrapper.mode == "enhanced"
    [fresh] = class_doc_library.created
    assert class_doc_wrapper.aspen is fresh


def test_enhanced_open_while_enhanced_open_uses_fresh_document(
    class_doc_wrapper, class_doc_library, sim_file
):
    class_doc_wrapper.open_file(sim_file, use_enhanced=True)
    old = class_doc_wrapper.aspen

    class_doc_wrapper.open_file(sim_file, use_enhanced=True)

    assert old.closed is True
    [fresh] = class_doc_library.created
    assert class_doc_wrapper.aspen is fresh
    assert class_doc_wrapper.mode == "enhanced"


def test_basic_open_while_enhanced_open_leaves_enhanced_mode(class_doc_wrapper, sim_file):
    class_doc_wrapper.open_file(sim_file, use_enhanced=True)
    enhanced_doc = class_doc_wrapper.aspen

    class_doc_wrapper.open_file(sim_file)

    assert enhanced_doc.closed is True
    assert class_doc_wrapper.mode == "basic"
    assert class_doc_wrapper.aspen is not enhanced_doc
    assert class_doc_wrapper.aspen.opened == [sim_file]


# --- run_simulation checks how the run completed (found on Aspen Plus V14) ---


class RunDocument(FakeArchiveDocument):
    """Basic document whose Engine.Run2 writes ``status`` to RUN_STATUS_NODE, like Aspen."""

    def __init__(self, status: Any) -> None:
        super().__init__()
        self.Tree = DictValueTree()
        self.status = status
        self.Engine = types.SimpleNamespace(Run2=self._run)

    def _run(self) -> None:
        if self.status is not None:
            self.Tree.values[RUN_STATUS_NODE] = self.status


class DictValueTree:
    """FindNode returns None for paths without a value (like Aspen before a run)."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def FindNode(self, path: str):
        return FakeNode(self.values[path]) if path in self.values else None


def open_with_run_status(wrapper: AspenPlusWrapper, sim_file: str, status: Any) -> RunDocument:
    doc = RunDocument(status)
    wrapper.win32com = types.SimpleNamespace(Dispatch=lambda name: doc)
    wrapper.open_file(sim_file)
    return doc


@pytest.mark.parametrize(("code", "expected"), [(8, "ok"), (10, "warnings")])
def test_run_reports_normal_and_warning_completion(wrapper, sim_file, code, expected):
    open_with_run_status(wrapper, sim_file, code)

    assert wrapper.run_simulation() == expected
    assert wrapper.last_run_status == expected


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (9, "Aspen Plus run completed with errors (run status 9)"),
        (None, "Aspen Plus run produced no run status"),
        (11, "Aspen Plus run did not complete normally (run status 11;"),
    ],
)
def test_run_with_errors_raises(wrapper, sim_file, code, message):
    """Engine.Run2 returns normally when the run has errors (e.g. an unconverged
    recycle); this used to be reported as "Simulation completed successfully"."""
    open_with_run_status(wrapper, sim_file, code)

    with pytest.raises(RuntimeError) as exc:
        wrapper.run_simulation()

    assert str(exc.value).startswith(message)
    assert ".his" in str(exc.value)
    assert wrapper.last_run_status is None


def test_failed_run_clears_previous_run_status(wrapper, sim_file):
    doc = open_with_run_status(wrapper, sim_file, 8)
    wrapper.run_simulation()
    doc.status = 9

    with pytest.raises(RuntimeError):
        wrapper.run_simulation()

    assert wrapper.last_run_status is None


@pytest.mark.parametrize(("code", "expected"), [(8, "ok"), (10, "warnings"), (9, None)])
def test_enhanced_run_checks_status_too(opened, code, expected):
    opened.simulation.run_status = code

    if expected is None:
        with pytest.raises(RuntimeError, match="completed with errors"):
            opened.run_simulation()
    else:
        assert opened.run_simulation() == expected
