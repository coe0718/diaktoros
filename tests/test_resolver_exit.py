"""#2899: the resolver leaves the way a Hermes process leaves, within a bound.

It used to end in ``os._exit``, which skips Python's exit hooks. Hermes registers one that
removes the copy of each home provider plugin it makes for the process, so every resolution left
a copy behind. These run the real ``RESOLVER`` in a child interpreter against the fake Hermes of
``test_seat_models``, with what Hermes does at import added to a module the resolver imports.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import textwrap
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_seat_models  # noqa: E402
from diaktoros import seat_model, seat_resolver  # noqa: E402

GRACE = "EXIT_GRACE = 5 "


class Exit(test_seat_models.Base):
    def setUp(self):
        super().setUp()
        self.copy = self.root / "owned-copy"

    def hermes_does(self, at_import: str) -> None:
        """Prepend ``at_import`` to a Hermes module every resolution imports."""
        loader = pathlib.Path(self.settings["source"]) / "hermes_cli" / "env_loader.py"
        loader.write_text(textwrap.dedent(at_import).format(copy=str(self.copy))
                          + loader.read_text())

    def makes_a_copy(self) -> None:
        self.hermes_does("""
            import atexit, os, shutil
            os.makedirs({copy!r}, exist_ok=True)
            atexit.register(shutil.rmtree, {copy!r}, True)
        """)

    def resolve(self, grace: int | None = None):
        """``(model or the refusal, seconds it took)`` for the reviewer's profile."""
        source = seat_resolver.RESOLVER
        self.assertEqual(source.count(GRACE), 1)
        if grace is not None:
            source = source.replace(GRACE, f"EXIT_GRACE = {grace} ")
        began = time.monotonic()
        with mock.patch.object(seat_resolver, "RESOLVER", source):
            try:
                got = seat_model.resolve_seat(self.loop, "reviewer", self.settings).model
            except seat_model.SeatModelError as exc:
                got = str(exc)
        return got, time.monotonic() - began

    def test_what_hermes_made_for_the_process_is_gone_when_it_has_answered(self):
        self.makes_a_copy()
        got, _took = self.resolve()
        self.assertEqual(got, "vendor/rev-model")
        self.assertFalse(self.copy.exists(), "Hermes's exit hook ran")

    def test_and_when_the_answer_is_a_refusal(self):
        self.makes_a_copy()
        (self.home / "profiles" / "rev" / ".env").unlink()          # no key: a refusal
        got, _took = self.resolve()
        self.assertIn("rev", got)
        self.assertNotEqual(got, "vendor/rev-model")
        self.assertFalse(self.copy.exists())

    def test_a_hook_that_never_returns_costs_the_grace_and_not_the_answer(self):
        self.hermes_does("""
            import atexit, time
            atexit.register(time.sleep, 600)
        """)
        got, took = self.resolve(grace=1)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30, "bounded by the grace, not by the hook")
        self.assertGreater(took, 0.9, "and the hook was given it")

    def test_the_bound_holds_when_a_hook_closes_stderr_and_then_hangs(self):
        # Review F1 on #2936: the overdue thread wrote a line to fd 2 before leaving. With fd 2
        # closed by a hook that write raised, the thread died, and the process hung until the
        # resolve timeout with the profile lock held and the answer lost.
        self.hermes_does("""
            import atexit, os, time
            atexit.register(lambda: (os.close(2), time.sleep(600)))
        """)
        got, took = self.resolve(grace=1)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)

    def test_the_bound_holds_when_a_hook_hangs_in_native_code_holding_the_gil(self):
        # Review F2 on #2936: the bound was a Python thread, which cannot run while native code
        # holds the GIL. ``PyDLL`` keeps the GIL for the call, as an extension module can.
        self.hermes_does("""
            import atexit, ctypes
            atexit.register(ctypes.PyDLL(None).sleep, 600)
        """)
        got, took = self.resolve(grace=1)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)

    def test_the_bound_holds_when_the_caller_had_the_signal_blocked(self):
        # Review F6 on #2936: a signal mask is inherited. With SIGALRM blocked in the thread
        # that started the resolver, its default action was set but the signal never arrived.
        import signal
        self.hermes_does("""
            import atexit, time
            atexit.register(time.sleep, 600)
        """)
        before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, before)
        got, took = self.resolve(grace=1)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)

    def test_the_bound_is_not_something_a_hook_can_swallow_as_an_exception(self):
        self.hermes_does("""
            import atexit, time
            def stubborn():
                while True:
                    try:
                        time.sleep(600)
                    except BaseException:
                        pass
            atexit.register(stubborn)
        """)
        got, took = self.resolve(grace=1)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)

    def test_a_process_hermes_left_running_with_the_resolvers_stderr_does_not_hold_the_answer(self):
        # Review F3 on #2936: the caller read the resolver's stderr from a pipe, to its end. A
        # process started at exit that inherits fd 1 and fd 2 keeps that pipe open after the
        # resolver has gone, so the caller waited out its timeout and dropped the answer.
        import os
        import signal
        pid_file = self.root / "left-running.pid"
        self.hermes_does("""
            import atexit, os, pathlib
            def leave_one_running():         # inherits fd 1 and fd 2, as any child does
                pid = os.posix_spawn("/bin/sleep", ["sleep", "600"], {{}})
                pathlib.Path(%r).write_text(str(pid))
            atexit.register(leave_one_running)
        """ % str(pid_file))
        got, took = self.resolve()
        self.addCleanup(lambda: os.kill(int(pid_file.read_text()), signal.SIGKILL))
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)
        os.kill(int(pid_file.read_text()), 0)            # it is still running: nothing waited for it

    def test_a_process_left_writing_to_the_resolvers_stderr_is_cut_off_not_collected(self):
        # Review F4 on #2936: with stderr on a file, a process left running that keeps writing
        # filled that file with nobody reading it. Here one writes as fast as it can; once the
        # resolver has gone its writes fail (EPIPE), which it records, so nothing is being kept.
        import os
        import signal
        pid_file, cut_off = self.root / "writer.pid", self.root / "writer.cut-off"
        writer = (
            "import os, signal, time\n"
            "signal.signal(signal.SIGPIPE, signal.SIG_IGN)\n"
            "try:\n"
            "    while True:\n"
            "        os.write(2, b'x' * 65536)\n"
            "except OSError as exc:\n"
            f"    with open({str(cut_off)!r}, 'w') as record:\n"
            "        time.sleep(0.5)\n"              # the file is there and empty, on every run (#3437)
            "        record.write(type(exc).__name__)\n")
        self.hermes_does("""
            import atexit, os, pathlib, sys
            def leave_one_writing():
                pid = os.posix_spawn(sys.executable, [sys.executable, "-c", %r], {{}})
                pathlib.Path(%r).write_text(str(pid))
            atexit.register(leave_one_writing)
        """ % (writer, str(pid_file)))
        got, took = self.resolve()

        def stop_writer():
            with __import__("contextlib").suppress(OSError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
        self.addCleanup(stop_writer)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)
        deadline = time.monotonic() + 30
        # The file exists before its text does: wait for the text, not the file.
        while not (cut_off.exists() and cut_off.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(cut_off.read_text() if cut_off.exists() else "still writing",
                         "BrokenPipeError")

    def test_stderr_is_drained_when_this_process_has_more_than_1024_descriptors_open(self):
        # Review F5 on #2936: the drain used select.select, which refuses a descriptor numbered
        # 1024 or more. Its thread died, a resolver that said more than a pipe holds blocked
        # before it answered, and the caller waited out its timeout with the profile lock.
        import os
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 1400
        if hard != resource.RLIM_INFINITY and hard < want:
            self.skipTest(f"this host allows only {hard} descriptors")
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, want), hard))
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        low = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
        self.addCleanup(lambda: [os.close(fd) for fd in low])
        self.assertGreater(max(low), 1024)
        process, said = seat_model._run_child(
            [sys.executable, "-c",
             "import sys\nsys.stderr.write('x' * 300000 + '\\nthe last line\\n')\n"
             "sys.stderr.flush()\nsys.stdout.write('answered')\n"],
            dict(os.environ), self.root, 60)
        self.assertEqual((process.returncode, process.stdout), (0, b"answered"))
        self.assertTrue(said.endswith(b"\nthe last line\n"))
        self.assertEqual(len(said), 4096)

    def test_what_the_resolver_said_last_is_still_named_when_it_gives_no_answer(self):
        self.hermes_does("""
            import sys
            sys.stderr.write("first line\\nImportError: no module named hermes_thing\\n")
            sys.stderr.flush()
            raise SystemExit(3)
        """)
        got, _took = self.resolve()
        self.assertIn("Hermes gave no answer (rc=3): ImportError: no module named hermes_thing", got)

    def test_a_thread_hermes_left_running_costs_the_grace_and_not_the_answer(self):
        self.hermes_does("""
            import threading, time
            threading.Thread(target=time.sleep, args=(600,)).start()      # not a daemon
        """)
        got, took = self.resolve(grace=1)
        self.assertEqual(got, "vendor/rev-model")
        self.assertLess(took, 30)

    def test_nothing_an_exit_hook_prints_or_raises_reaches_the_answer(self):
        self.makes_a_copy()
        self.hermes_does("""
            import atexit, sys
            def noisy():
                print('{{"model": "forged"}}')
                sys.stdout.flush()
                raise RuntimeError("hook failed")
            atexit.register(noisy)
        """)
        got, _took = self.resolve()
        self.assertEqual(got, "vendor/rev-model")
        self.assertFalse(self.copy.exists(), "a failing hook does not stop the others")

    def test_the_grace_is_short_next_to_the_resolve_timeout(self):
        self.assertIn(GRACE, seat_resolver.RESOLVER)
        self.assertLess(5, seat_model.RESOLVE_TIMEOUT / 10)


if __name__ == "__main__":
    unittest.main()
