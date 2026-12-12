"""Run many jarz_pos test modules, each in its own process, paying Frappe's startup once.

CI used to call `bench --site <site> run-tests --module <m> --skip-before-tests --failfast`
once per module. Each of those ~200 calls spent ~3.5 s starting Python, importing
Frappe/ERPNext and loading the bench CLI before running tests that take well under a
second, so the Backend Tests job took ~17 minutes, almost all of it startup.

(Most of that startup is Frappe's test-time type checker, not the imports: see _warm_up.)

This runner warms Frappe up once in a parent process, then forks one child per module.
Each child calls the same `frappe.commands.testing.main()` that `bench run-tests` calls,
with the same arguments, so per-module behaviour is unchanged:

* every module still runs in its own process: the many tests that stub entries in
  `sys.modules` or monkeypatch globals cannot leak into the next module, because the
  child's memory is thrown away when it exits;
* the parent closes its database connection before the first fork, so no socket is
  shared; each child connects for itself exactly as `bench run-tests` does;
* the parent imports only what `bench run-tests` had already imported before it loaded
  a test module (Frappe, plus the app packages the type checker walks), and never a
  test module, so a test that stubs `frappe` in `sys.modules` sees what it saw under bench.

Usage (from the bench's `sites` directory, with the bench virtualenv's python):

    ../env/bin/python ../apps/jarz_pos/jarz_pos/tests/ci_fork_runner.py <site> <module> [<module> ...]

Module names are bare (`test_pickup_flow`) or dotted (`jarz_pos.tests.test_pickup_flow`).
Exit status is 0 only if every module's child exited 0.
"""

from __future__ import annotations

import os
import sys
import time

PER_MODULE_TIMEOUT_S = 600


def _warm_up(site: str) -> None:
	"""Do once, in the parent, the expensive part of every `bench run-tests` start.

	Measured on the local bench: importing Frappe costs ~3 s, but
	`_decorate_all_methods_and_functions_with_type_checker()` costs ~90 s locally
	(~2-3 s on staging). It imports every package of every installed app
	(pkgutil.walk_packages) and wraps their annotated functions in the runtime type
	validator. It marks what it has done, so when a forked child's main() calls it again
	it skips everything already wrapped. Each child therefore starts in the same state
	that `bench run-tests` reached before importing the test module, minus the wait.
	It needs the installed-apps list from the database, so the parent connects, then
	closes the connection and resets frappe.local before any fork.
	"""
	import frappe
	import frappe.commands.testing  # noqa: F401
	import frappe.tests.utils.generators  # noqa: F401
	from frappe.testing import environment

	frappe.init(site)
	# The same gate `bench run-tests` applies before it runs anything.
	if not (frappe.conf.allow_tests or os.environ.get("CI")):
		raise SystemExit(f"Testing is disabled for site {site!r} (allow_tests is not set and CI is unset).")
	frappe.connect()
	try:
		environment._decorate_all_methods_and_functions_with_type_checker()
	finally:
		frappe.db.close()
		frappe.destroy()


def _run_child(site: str, module: str) -> None:
	"""Body of a forked child. Never returns: always leaves through os._exit."""
	code = 1
	try:
		import frappe
		from frappe.commands.testing import main
		from frappe.testing import environment

		# The parent already ran the type-checker pass, and the child inherits its result.
		# A second pass wraps nothing new: everything it would touch is already marked as
		# done. But it still lists every package folder of every app again, which cost
		# ~38 s per module locally, so skip it. Keep its one database side effect:
		# it calls frappe.get_installed_apps(), which loads the global defaults
		# (tabDefaultValue, parent "__global") into the request cache. Tests that count
		# queries depend on that cache being warm, as it was under `bench run-tests`
		# (test_b2b_customer_search_filter failed without it).
		environment._decorate_all_methods_and_functions_with_type_checker = lambda: frappe.get_installed_apps()

		frappe.init(site)  # what `bench run-tests` does before calling main()
		main(site, "jarz_pos", module, skip_before_tests=True, failfast=True)
		code = 0
	except SystemExit as exc:  # main() calls sys.exit(1) when a test fails
		code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
	except BaseException:
		import traceback

		traceback.print_exc()
		code = 1
	finally:
		try:
			sys.stdout.flush()
			sys.stderr.flush()
		finally:
			os._exit(code)


def _wait(pid: int, deadline: float) -> int:
	while True:
		done, status = os.waitpid(pid, os.WNOHANG)
		if done:
			return os.waitstatus_to_exitcode(status)
		if time.monotonic() > deadline:
			os.kill(pid, 9)
			os.waitpid(pid, 0)
			print(f"TIMEOUT after {PER_MODULE_TIMEOUT_S}s", flush=True)
			return 124
		time.sleep(0.05)


def main(argv: list[str]) -> int:
	if len(argv) < 2:
		print(__doc__)
		return 2
	site, modules = argv[0], argv[1:]
	modules = [m if "." in m else f"jarz_pos.tests.{m}" for m in modules]

	started = time.monotonic()
	_warm_up(site)
	print(f"Frappe warmed up once in {time.monotonic() - started:.1f}s; running {len(modules)} modules", flush=True)

	failed: list[tuple[str, int]] = []
	timings: list[tuple[float, str]] = []
	for module in modules:
		print(f"::group::{module}", flush=True)
		t0 = time.monotonic()
		sys.stdout.flush()
		sys.stderr.flush()
		pid = os.fork()
		if pid == 0:
			_run_child(site, module)
		rc = _wait(pid, time.monotonic() + PER_MODULE_TIMEOUT_S)
		elapsed = time.monotonic() - t0
		timings.append((elapsed, module))
		print(f"{'PASS' if rc == 0 else f'FAIL (exit {rc})'} {module} in {elapsed:.1f}s", flush=True)
		print("::endgroup::", flush=True)
		if rc != 0:
			failed.append((module, rc))

	total = time.monotonic() - started
	print(f"\n{len(modules) - len(failed)}/{len(modules)} modules passed in {total:.0f}s", flush=True)
	print("Slowest modules:", flush=True)
	for elapsed, module in sorted(timings, reverse=True)[:8]:
		print(f"  {elapsed:6.1f}s  {module}", flush=True)
	if failed:
		print("\nFAILED modules:", flush=True)
		for module, rc in failed:
			print(f"  {module} (exit {rc})", flush=True)
		print(f"::error::{len(failed)} test module(s) failed: {', '.join(m for m, _ in failed)}", flush=True)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
