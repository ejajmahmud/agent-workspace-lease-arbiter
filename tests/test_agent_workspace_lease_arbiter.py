import contextlib
import io
import json
import os
import tempfile
import unittest
from agent_workspace_lease_arbiter import (
    LeaseArbiter,
    LeaseMode,
    LeaseRequest,
    ResourceTarget,
)
from agent_workspace_lease_arbiter.cli import main


class TestAgentWorkspaceLeaseArbiter(unittest.TestCase):
    def test_disjoint_symbol_ranges_in_same_file_do_not_conflict(self):
        arb = LeaseArbiter()
        d1 = arb.acquire("agent-1", ResourceTarget("src/app.py", start_line=1, end_line=30), LeaseMode.WRITE)
        d2 = arb.acquire("agent-2", ResourceTarget("src/app.py", start_line=40, end_line=80), LeaseMode.WRITE)
        self.assertTrue(d1.granted)
        self.assertTrue(d2.granted)

    def test_shared_read_allows_multiple_but_write_conflicts(self):
        arb = LeaseArbiter()
        r1 = arb.acquire("reader-1", ResourceTarget("src/**/*.py"), LeaseMode.READ)
        r2 = arb.acquire("reader-2", ResourceTarget("src/core.py"), LeaseMode.READ)
        w1 = arb.acquire("writer-1", ResourceTarget("src/core.py"), LeaseMode.WRITE)
        self.assertTrue(r1.granted)
        self.assertTrue(r2.granted)
        self.assertFalse(w1.granted)
        self.assertEqual(len(w1.conflicts), 2)

    def test_glob_vs_symbol_range_conflict_detection(self):
        arb = LeaseArbiter()
        arb.acquire("agent-a", ResourceTarget("src/api/*.py"), LeaseMode.WRITE)
        d_bad = arb.acquire("agent-b", ResourceTarget("src/api/routes.py", start_line=10, end_line=20), LeaseMode.READ)
        self.assertFalse(d_bad.granted)
        self.assertEqual(d_bad.conflicts[0].blocking_agent_id, "agent-a")

    def test_ttl_expiry_and_renewal(self):
        arb = LeaseArbiter(initial_time_s=100.0, default_ttl_s=10.0)
        d1 = arb.acquire("agent-1", ResourceTarget("src/a.py"), LeaseMode.WRITE)
        lid = d1.leases[0].lease_id
        arb.advance_clock(6.0)
        arb.renew(lid, "agent-1", ttl_s=15.0)
        arb.advance_clock(10.0)
        self.assertEqual(len(arb.active_leases()), 1)
        arb.advance_clock(6.0)
        self.assertEqual(len(arb.active_leases()), 0)

    def test_atomic_batch_all_or_nothing_and_cycle_detection(self):
        arb = LeaseArbiter()
        arb.acquire("a1", ResourceTarget("file_a.py"), LeaseMode.WRITE)
        arb.acquire("a2", ResourceTarget("file_b.py"), LeaseMode.WRITE)

        # Atomic batch fails completely if one resource conflicts (no partial lock leak)
        batch = arb.acquire_batch("a1", [
            LeaseRequest(ResourceTarget("file_c.py"), LeaseMode.WRITE),
            LeaseRequest(ResourceTarget("file_b.py"), LeaseMode.WRITE),
        ])
        self.assertFalse(batch.granted)
        self.assertEqual(len(arb.active_leases()), 2)

        cycles = arb.detect_wait_for_cycles({
            "a1": [LeaseRequest(ResourceTarget("file_b.py"), LeaseMode.WRITE)],
            "a2": [LeaseRequest(ResourceTarget("file_a.py"), LeaseMode.WRITE)],
        })
        self.assertEqual(len(cycles), 1)
        self.assertEqual(set(cycles[0]), {"a1", "a2"})

    def test_cli_demo_and_ops_script(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main([])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(len(data["activeLeases"]), 2)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            json.dump([
                {"op": "acquire", "agent_id": "x", "targets": [{"path": "a.py", "mode": "WRITE"}], "ttl_s": 5},
                {"op": "advance", "delta_s": 6},
            ], fh)
            path = fh.name
        try:
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = main(["--ops", path])
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["activeLeases"], [])
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
