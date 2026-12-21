"""Wrapper for Aspen Plus COM interface."""

import gc
import logging
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from typing import Any, Optional
import sys
import os

logger = logging.getLogger(__name__)

# Class attribute of the vendored aspen_interface.Simulation holding its COM document
_CLASS_DOC = "AspenSimulation"

# Completion status of the last run. Engine.Run2 does not raise when the run itself
# has errors, so it has to be read from the results tree. Values seen on Aspen Plus
# V14: 8 = normal completion, 9 = completed with errors (e.g. a recycle that did not
# converge), 10 = completed with warnings. PER_ERROR is not usable for this: it was
# 1 for a clean run (an information message) as well.
RUN_STATUS_NODE = "\\Data\\Results Summary\\Run-Status\\Output\\UOSSTAT2"
RUN_STATUS_OK = 8
RUN_STATUS_ERRORS = 9
RUN_STATUS_WARNINGS = 10


@contextmanager
def _isolated_vendored_call() -> Iterator[None]:
    """Contain side effects of the vendored aspen_interface library.

    The library is kept unmodified (see THIRD_PARTY_NOTICES.md), but it
    - prints to stdout, which is the MCP JSON-RPC channel in stdio mode, and
    - calls os.chdir(), changing the working directory of the whole server.
    Within this context stdout goes to stderr and the working directory is
    restored afterwards.
    """
    cwd = os.getcwd()
    try:
        with redirect_stdout(sys.stderr):
            yield
    finally:
        if os.getcwd() != cwd:
            os.chdir(cwd)


class AspenPlusWrapper:
    """Wrapper class for Aspen Plus COM automation with extended capabilities."""

    def __init__(self):
        """Initialize the Aspen Plus wrapper."""
        self.aspen = None
        self.simulation = None  # Enhanced interface from aspen_interface
        self._is_windows = sys.platform == "win32"
        self._current_file = None
        self._working_directory = None
        # Why the last open_file(use_enhanced=True) fell back to basic mode (None if it didn't)
        self.enhanced_fallback_reason: Optional[str] = None
        # Outcome of the last successful run_simulation(): "ok" or "warnings"
        self.last_run_status: Optional[str] = None

        if self._is_windows:
            try:
                import win32com.client

                self.win32com = win32com.client
                logger.info("Windows COM interface available")
            except ImportError:
                logger.warning("pywin32 not installed - Aspen Plus connection unavailable")
                self.win32com = None
        else:
            logger.warning("Not running on Windows - Aspen Plus connection unavailable")
            self.win32com = None

    @property
    def mode(self) -> str:
        """Interface actually in use: "enhanced" or "basic"."""
        return "enhanced" if self.simulation else "basic"

    @property
    def current_file(self) -> Optional[str]:
        """Path of the successfully opened simulation file, or None."""
        return self._current_file

    @property
    def is_loaded(self) -> bool:
        """True only after a simulation file was opened successfully (and not closed)."""
        return self._current_file is not None

    def connect(self) -> bool:
        """
        Connect to Aspen Plus application.

        Returns:
            bool: True if connection successful, False otherwise
        """
        if not self.win32com:
            raise RuntimeError("Cannot connect to Aspen Plus: pywin32 not available")

        try:
            self.aspen = self.win32com.Dispatch("Apwn.Document")
            logger.info("Connected to Aspen Plus")
            return True
        except Exception as e:
            logger.error(f"Failed to connect to Aspen Plus: {e}")
            raise

    def open_file(self, filepath: str, use_enhanced: bool = False) -> bool:
        """
        Open an Aspen Plus simulation file.

        Args:
            filepath: Path to .bkp or .apw file
            use_enhanced: Use the enhanced interface with additional capabilities

        Returns:
            bool: True if file opened successfully

        If the enhanced interface cannot be used, the file is opened in basic mode
        and the reason is kept in ``enhanced_fallback_reason``; check ``mode``.
        """
        self.enhanced_fallback_reason = None
        self.last_run_status = None
        if use_enhanced and not (self._is_windows and self.win32com):
            # Go through the basic path, which raises a clear error without pywin32
            # (previously neither branch ran and the open was reported as successful)
            self.enhanced_fallback_reason = "pywin32/Windows not available"
            use_enhanced = False

        if use_enhanced and self._is_windows and self.win32com:
            if self.aspen is not None:
                # Start from a clean state: an open basic-mode document would otherwise be
                # orphaned (keeping an AspenPlus.exe process and a license alive), and an
                # open enhanced document is released so a fresh one is used below
                self.close()
            simulation_class = None
            try:
                working_dir = os.path.dirname(os.path.abspath(filepath))
                filename = os.path.basename(filepath)
                with _isolated_vendored_call():
                    # Importing creates the COM dispatch (class attribute), so it is isolated too
                    from .aspen_interface import Simulation

                    simulation_class = Simulation

                    if _CLASS_DOC in vars(Simulation) and Simulation.AspenSimulation is None:
                        # Released by close(): the library creates its document only once,
                        # at import, so give it a fresh one (reusing the closed document
                        # fails with "Unable to open file")
                        Simulation.AspenSimulation = self.win32com.gencache.EnsureDispatch(
                            "Apwn.Document"
                        )
                    self.simulation = Simulation(
                        AspenFileName=filename, WorkingDirectoryPath=working_dir, VISIBILITY=False
                    )
                # Share the library's COM document so node-path tools (get_value,
                # set_value) also work in enhanced mode
                self.aspen = self.simulation.AspenSimulation
                self._current_file = filepath
                self._working_directory = working_dir
                logger.info(f"Opened file with enhanced interface: {filepath}")
                return True
            except Exception as e:
                logger.warning(f"Failed to use enhanced interface, falling back to basic: {e}")
                self.enhanced_fallback_reason = f"{type(e).__name__}: {e}"
                # The library's document may have failed mid-open; don't reuse it
                self._discard_enhanced_document(simulation_class)
                use_enhanced = False

        if not use_enhanced:
            if self.simulation is not None:
                # An enhanced document is open; opening another file on it in basic mode
                # would leave mode == "enhanced" and the library pointing at the new file
                self.close()
            if not self.aspen:
                self.connect()

            try:
                self.aspen.InitFromArchive2(filepath)
                self._current_file = filepath
                logger.info(f"Opened file: {filepath}")
                return True
            except Exception as e:
                # After a failed InitFromArchive2 the document refuses every later file
                # ("Unable to open file", seen on Aspen Plus V14), so discard it; the next
                # open connects a fresh one
                self._current_file = None
                self._discard_document()
                logger.error(f"Failed to open file {filepath}: {e}")
                raise

    def _discard_document(self) -> None:
        """Close and drop the basic-mode COM document (errors are only logged)."""
        if self.aspen is None:
            return
        try:
            self.aspen.Close()
        except Exception as e:
            logger.warning(f"Error closing discarded Aspen Plus document: {e}")
        finally:
            self.aspen = None
            gc.collect()

    def _discard_enhanced_document(self, simulation_class: Any) -> None:
        """Release the vendored library's document after a failed enhanced open."""
        self.simulation = None
        self.aspen = None
        if simulation_class is None or _CLASS_DOC not in vars(simulation_class):
            return
        doc = getattr(simulation_class, _CLASS_DOC)
        if doc is not None:
            try:
                doc.Close()
            except Exception as e:
                logger.warning(f"Error closing discarded Aspen Plus document: {e}")
            # open_file() creates a fresh document for the next enhanced open
            setattr(simulation_class, _CLASS_DOC, None)
        gc.collect()

    def close(self):
        """Close the Aspen Plus connection."""
        if self.simulation:
            try:
                with _isolated_vendored_call():
                    self.simulation.CloseAspen()
                logger.info("Closed Aspen Plus connection (enhanced interface)")
            except Exception as e:
                logger.error(f"Error closing Aspen Plus: {e}")
            finally:
                simulation_class = type(self.simulation)
                if _CLASS_DOC in vars(simulation_class):
                    # The library keeps its COM document on the class; drop that last
                    # reference so AspenPlus.exe can exit (and free its license).
                    # open_file() creates a fresh document for the next enhanced open.
                    simulation_class.AspenSimulation = None
                self.simulation = None
                # self.aspen is the library's document in enhanced mode - already closed
                self.aspen = None
                # Exceptions from earlier tool calls (e.g. a failed connect_stream) can keep
                # COM objects of this document alive in reference cycles; collect them now
                # so AspenPlus.exe can exit instead of waiting for the next GC run
                gc.collect()

        if self.aspen:
            try:
                self.aspen.Close()
                logger.info("Closed Aspen Plus connection")
            except Exception as e:
                logger.error(f"Error closing Aspen Plus: {e}")
            finally:
                self.aspen = None
                gc.collect()

        self._current_file = None
        self._working_directory = None
        self.last_run_status = None

    def run_simulation(self) -> str:
        """
        Run the current simulation and check how the run completed.

        Returns:
            str: "ok" (normal completion) or "warnings" (completed with warnings)

        Raises:
            RuntimeError: if the run completed with errors or without a normal status.
            Engine.Run2 itself does not raise for those, so the status is read from
            the results tree (RUN_STATUS_NODE).
        """
        self.last_run_status = None
        if self.simulation:
            try:
                with _isolated_vendored_call():
                    self.simulation.EngineRun()
            except Exception as e:
                logger.error(f"Simulation failed: {e}")
                raise
        else:
            if not self.aspen:
                raise RuntimeError("No Aspen Plus file is open")
            try:
                # Run simulation with engine 2 (recommended for automation)
                self.aspen.Engine.Run2()
            except Exception as e:
                logger.error(f"Simulation failed: {e}")
                raise

        status = self._check_run_status()
        self.last_run_status = status
        logger.info(f"Simulation completed ({status})")
        return status

    def _check_run_status(self) -> str:
        """Map the run status code to "ok"/"warnings", raise for anything else."""
        node = self.aspen.Tree.FindNode(RUN_STATUS_NODE)
        code = None if node is None else node.Value
        if code == RUN_STATUS_OK:
            return "ok"
        if code == RUN_STATUS_WARNINGS:
            return "warnings"
        hint = (
            "See the Control Panel or the run's history (.his) file for the messages; "
            "values read with get_value may be unconverged or incomplete."
        )
        if code == RUN_STATUS_ERRORS:
            message = f"Aspen Plus run completed with errors (run status {code}). {hint}"
        elif code is None:
            message = f"Aspen Plus run produced no run status (no results available). {hint}"
        else:
            message = (
                f"Aspen Plus run did not complete normally (run status {code}; "
                f"{RUN_STATUS_OK} = normal, {RUN_STATUS_WARNINGS} = warnings only). {hint}"
            )
        logger.error(message)
        raise RuntimeError(message)

    def _find_node(self, path: str) -> Any:
        """FindNode returns None for an unknown path; turn that into a clear error
        (instead of "'NoneType' object has no attribute 'Value'")."""
        node = self.aspen.Tree.FindNode(path)
        if node is None:
            raise LookupError(
                f"Node path not found: {path}. Check block/stream names and the path "
                "(e.g. \\Data\\Streams\\<name>\\Output\\TEMP_OUT\\MIXED)"
            )
        return node

    def get_value(self, path: str) -> Any:
        """
        Get a value from the simulation using a node path.

        Args:
            path: Node path (e.g., r"\\Data\\Streams\\S1\\Output\\TEMP_OUT\\MIXED")

        Returns:
            Value at the specified path
        """
        if not self.aspen:
            raise RuntimeError("No Aspen Plus file is open")

        try:
            return self._find_node(path).Value
        except Exception as e:
            logger.error(f"Failed to get value at {path}: {e}")
            raise

    def set_value(self, path: str, value: Any) -> bool:
        """
        Set a value in the simulation using a node path.

        Args:
            path: Node path
            value: Value to set

        Returns:
            bool: True if value set successfully
        """
        if not self.aspen:
            raise RuntimeError("No Aspen Plus file is open")

        try:
            node = self._find_node(path)
            node.Value = value
            logger.info(f"Set value at {path} to {value}")
            return True
        except Exception as e:
            logger.error(f"Failed to set value at {path}: {e}")
            raise

    # Enhanced methods using aspen_interface library
    def get_enhanced_interface(self):
        """
        Get the enhanced Simulation interface.

        Returns:
            Simulation object if available, None otherwise
        """
        return self.simulation

    def place_block(self, block_name: str, equipment_type: str) -> bool:
        """
        Place a new block in the flowsheet (enhanced interface only).

        Args:
            block_name: Name for the block
            equipment_type: Type of equipment (e.g., "Mixer", "Heater", "Flash2")

        Returns:
            bool: True if block placed successfully
        """
        if not self.simulation:
            raise RuntimeError("Enhanced interface not available. Open file with use_enhanced=True")

        try:
            with _isolated_vendored_call():
                self.simulation.BlockPlace(block_name, equipment_type)
            logger.info(f"Placed block {block_name} of type {equipment_type}")
            return True
        except Exception as e:
            logger.error(f"Failed to place block: {e}")
            raise

    def delete_block(self, block_name: str) -> bool:
        """
        Delete a block from the flowsheet (enhanced interface only).

        Args:
            block_name: Name of the block to delete

        Returns:
            bool: True if block deleted successfully
        """
        if not self.simulation:
            raise RuntimeError("Enhanced interface not available. Open file with use_enhanced=True")

        try:
            with _isolated_vendored_call():
                self.simulation.BlockDelete(block_name)
            logger.info(f"Deleted block {block_name}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete block: {e}")
            raise

    def place_stream(self, stream_name: str, stream_type: str = "MATERIAL") -> bool:
        """
        Place a new stream in the flowsheet (enhanced interface only).

        Args:
            stream_name: Name for the stream
            stream_type: Type of stream (e.g., "MATERIAL", "HEAT", "WORK")

        Returns:
            bool: True if stream placed successfully
        """
        if not self.simulation:
            raise RuntimeError("Enhanced interface not available. Open file with use_enhanced=True")

        try:
            with _isolated_vendored_call():
                self.simulation.StreamPlace(stream_name, stream_type)
            logger.info(f"Placed stream {stream_name} of type {stream_type}")
            return True
        except Exception as e:
            logger.error(f"Failed to place stream: {e}")
            raise

    def _check_port(self, block_name: str, port_name: str) -> None:
        """Clear errors for an unknown block or port, listing the block's ports
        (the library would fail with "'NoneType' object has no attribute 'Elements'")."""
        tree = self.aspen.Tree
        if tree.FindNode(f"\\Data\\Blocks\\{block_name}") is None:
            raise LookupError(f"Block not found: {block_name}")
        if tree.FindNode(f"\\Data\\Blocks\\{block_name}\\Ports\\{port_name}") is None:
            ports = tree.FindNode(f"\\Data\\Blocks\\{block_name}\\Ports")
            names = [] if ports is None else [e.Name for e in ports.Elements]
            raise LookupError(
                f"Port not found on block {block_name}: {port_name}. "
                f"Available ports: {', '.join(names) if names else '(none listed)'}"
            )

    def connect_stream(self, block_name: str, stream_name: str, port_name: str) -> bool:
        """
        Connect a stream to a block port (enhanced interface only).

        Args:
            block_name: Name of the block
            stream_name: Name of the stream
            port_name: Name of the port on the block

        Returns:
            bool: True if connection successful
        """
        if not self.simulation:
            raise RuntimeError("Enhanced interface not available. Open file with use_enhanced=True")

        self._check_port(block_name, port_name)
        try:
            with _isolated_vendored_call():
                self.simulation.StreamConnect(block_name, stream_name, port_name)
            logger.info(f"Connected stream {stream_name} to {block_name}.{port_name}")
            return True
        except Exception as e:
            logger.error(f"Failed to connect stream: {e}")
            raise

    def save_simulation(self, filename: Optional[str] = None) -> bool:
        """
        Save the simulation (enhanced interface only).

        Args:
            filename: Optional new filename. If None, saves to current file.

        Returns:
            bool: True if save successful
        """
        if not self.simulation:
            raise RuntimeError("Enhanced interface not available. Open file with use_enhanced=True")

        try:
            if filename:
                with _isolated_vendored_call():
                    self.simulation.SaveAs(filename)
                logger.info(f"Saved simulation as {filename}")
            else:
                with _isolated_vendored_call():
                    self.simulation.Save()
                logger.info("Saved simulation")
            return True
        except Exception as e:
            logger.error(f"Failed to save simulation: {e}")
            raise
