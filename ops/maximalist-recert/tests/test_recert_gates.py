import importlib.util, os, pathlib, stat, subprocess, sys, tempfile, unittest
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("observe", ROOT/"maximalist_e2e_observe.py")
observe = importlib.util.module_from_spec(spec); spec.loader.exec_module(observe)

class JourneyGate(unittest.TestCase):
    def test_stale_sha_blocks(self):
        self.assertFalse(observe.journey_gate(True, ["runtime_app_release_sha_readback"]))
    def test_tree_drift_blocks(self):
        self.assertFalse(observe.journey_gate(True, ["deployed_app_tree_drift"]))
    def test_clean_allows(self):
        self.assertTrue(observe.journey_gate(True, []))
    def test_unready_and_truthy_block(self):
        for v in (False, None, "True", 1): self.assertFalse(observe.journey_gate(v, []))
    def test_preflight_forces_off(self):
        self.assertFalse(observe.journey_gate(True, [], preflight=True))

def run_roster(health_json):
    with tempfile.TemporaryDirectory() as d:
        d=pathlib.Path(d)
        stubs={"curl":f"#!/bin/sh\ncat <<'J'\n{health_json}\nJ\n",
               "systemctl":"#!/bin/sh\nexit 0\n","sleep":"#!/bin/sh\nexit 0\n"}
        for n,s in stubs.items():
            p=d/n; p.write_text(s); p.chmod(0o755)
        env=dict(os.environ, PATH=f"{d}:{os.environ['PATH']}")
        return subprocess.run(["bash",str(ROOT/"roster_reload.sh")],env=env,capture_output=True,text=True,timeout=60)

class RosterReload(unittest.TestCase):
    def test_ready_exits_0(self):
        self.assertEqual(0, run_roster('{"active_runs":0,"ready":true}').returncode)
    def test_restarted_unready_nonzero(self):
        r=run_roster('{"active_runs":0,"ready":false}'); self.assertEqual(1,r.returncode,r.stderr)
    def test_busy_distinct_nonzero(self):
        r=run_roster('{"active_runs":2,"ready":true}'); self.assertEqual(75,r.returncode,r.stderr)

if __name__=="__main__": unittest.main()
