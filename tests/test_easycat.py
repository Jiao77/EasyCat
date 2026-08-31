import importlib.util
import pathlib
import socket
import unittest


MODULE_PATH = pathlib.Path(__file__).parents[1] / "easycat.py"
SPEC = importlib.util.spec_from_file_location("easycat", MODULE_PATH)
tb = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(tb)


class EasyCatTests(unittest.TestCase):
    def test_checksum_parser(self):
        value = "a" * 64
        self.assertEqual(tb.parse_checksums(f"{value}  tailcat_x.tar.gz\n"), {"tailcat_x.tar.gz": value})

    def test_asset_names(self):
        self.assertEqual(tb.asset_name("v0.2.0", "linux-armv7"), "tailcat_0.2.0_linux_armv7.tar.gz")
        self.assertEqual(tb.asset_name("v0.2.0", "windows-amd64"), "tailcat_0.2.0_windows_amd64.zip")

    def test_token_regex(self):
        token = "tc" + "Ab_09-" * 10
        self.assertEqual(tb.TOKEN_RE.search(f"address: {token}").group(1), token)

    def test_missing_command_has_actionable_error(self):
        with self.assertRaises(tb.LifelineError) as caught:
            tb.run_checked(["definitely-not-an-easycat-command"])
        self.assertEqual(caught.exception.code, "E201")
        self.assertTrue(caught.exception.hint)

    def test_busy_bridge_port_has_actionable_error(self):
        occupied = socket.socket()
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        try:
            with self.assertRaises(tb.LifelineError) as caught:
                tb.LocalBridge("tailcat", "tc" + "x" * 40, "127.0.0.1", port, 11010)
            self.assertEqual(caught.exception.code, "E301")
        finally:
            occupied.close()


if __name__ == "__main__":
    unittest.main()
