"""Linux HAMMER signer tests. INERT ONLY: a throwaway Ed25519 key is generated in a
temp dir per test and signs only an echo.test.inert.v1 payload -- never the
certforge.production-e2e.v1 attestation schema, never a live observation."""
import base64, importlib.util, os, pathlib, shutil, subprocess, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hammer_sign", ROOT / "hammer_sign_maximalist_e2e_v2.py")
sign = importlib.util.module_from_spec(spec); spec.loader.exec_module(sign)

def throwaway_key(directory, mode=0o600):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    path = pathlib.Path(directory) / "throwaway-test-key.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                       serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    path.chmod(mode)
    return path

class InertSigning(unittest.TestCase):
    def test_throwaway_signs_inert_payload_and_verifies(self):
        with tempfile.TemporaryDirectory() as d:
            key_path = throwaway_key(d)
            payload = {"schema_version": "echo.test.inert.v1", "purpose": "linux-signer-test"}
            envelope, key_id = sign.sign_attestation(dict(payload), key_path)
            self.assertTrue(key_id.startswith("ed25519:"))
            self.assertEqual(envelope["payload"]["schema_version"], "echo.test.inert.v1")
            self.assertNotEqual(envelope["payload"]["schema_version"], sign.ATTESTATION_SCHEMA)
            from cryptography.hazmat.primitives import serialization
            public = serialization.load_pem_public_key(envelope["public_key_pem"].encode())
            public.verify(base64.b64decode(envelope["signature_b64"]),
                          sign.canonical_json(envelope["payload"]).encode())  # raises if bad

    def test_expected_key_id_mismatch_refuses_before_signing(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(sign.AttestationError):
                sign.sign_attestation({"schema_version": "echo.test.inert.v1"},
                                      throwaway_key(d), "ed25519:" + "0" * 32)

    @unittest.skipUnless(os.name == "posix", "posix perms")
    def test_open_key_permissions_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(sign.AttestationError):
                sign.load_collector_key(throwaway_key(d, mode=0o644))

    def test_missing_key_refused(self):
        with self.assertRaises(sign.AttestationError):
            sign.load_collector_key(pathlib.Path("/nonexistent/collector-key.pem"))

class SignRecertWrapper(unittest.TestCase):
    def run_wrapper(self, d, args, key=None):
        d = pathlib.Path(d)
        shutil.copy(ROOT / "hammer_sign_maximalist_e2e_v2.py", d)
        shutil.copy(ROOT / "sign_recert.sh", d)
        env = dict(os.environ, RECERT_KEY=str(key or d / "absent.pem"))
        return subprocess.run(["bash", str(d / "sign_recert.sh"), *args],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_check_missing_key_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_wrapper(d, ["--check"])
            self.assertEqual(r.returncode, 1)
            self.assertIn("collector_key_missing", r.stdout)

    def test_check_throwaway_ready_no_signing(self):
        with tempfile.TemporaryDirectory() as d:
            key = throwaway_key(d)
            key_id = sign.collector_key_id(sign.load_collector_key(key))
            r = self.run_wrapper(d, ["--check", key_id], key=key)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("HAMMER_SIGNER_READY", r.stdout)
            self.assertNotIn("HAMMER_ATTESTATION_OK", r.stdout)
            bad = self.run_wrapper(d, ["--check", "ed25519:" + "0" * 32], key=key)
            self.assertEqual(bad.returncode, 1)

    def test_bad_shapes_refused(self):
        with tempfile.TemporaryDirectory() as d:
            key = throwaway_key(d)
            for args in (["../escape", "a" * 40, "b" * 64, "c" * 64],
                         ["weekly-1", "nothex", "b" * 64, "c" * 64],
                         ["weekly-1", "a" * 40, "b" * 63, "c" * 64],
                         ["weekly-1;id", "a" * 40, "b" * 64, "c" * 64]):
                r = self.run_wrapper(d, args, key=key)
                self.assertEqual(r.returncode, 1, args)
                self.assertIn("HAMMER_ATTESTATION_FAIL", r.stdout)

    def test_missing_observation_refused(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_wrapper(d, ["weekly-test", "a" * 40, "b" * 64, "c" * 64],
                                 key=throwaway_key(d))
            self.assertEqual(r.returncode, 1)
            self.assertIn("observation_missing", r.stdout)

class NoWindowsPaths(unittest.TestCase):
    def test_weekly_and_wrapper_linux_only(self):
        weekly = (ROOT / "recert_weekly.sh").read_text()
        wrapper = (ROOT / "sign_recert.sh").read_text()
        signer = (ROOT / "hammer_sign_maximalist_e2e_v2.py").read_text()
        for text in (weekly, wrapper):
            self.assertNotIn("/c/ECHO_OMEGA_PRIME", text)
            self.assertNotIn("HAMMER_SCP", text)
        self.assertNotIn("COMPUTERNAME", signer)
        self.assertIn("/home/hammer/echo/certforge/maximalist-recert", weekly)
        # Signer readiness gate must precede the metered journey invocation.
        self.assertLess(weekly.index("HAMMER_SIGNER_READY"),
                        weekly.index("maximalist_e2e_observe.py --config"))

if __name__ == "__main__":
    unittest.main()
