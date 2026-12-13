import unittest
from unittest.mock import patch
import fou_manager as f


def config(**kwargs):
    c = dict(name="1", role="iran", local="192.0.2.1", remote="198.51.100.2",
             port=5555, network="10.77.0.0/30", mtu=0, ufw=False)
    c.update(kwargs)
    return c


class FouTest(unittest.TestCase):
    def test_roles(self):
        self.assertEqual(f.addresses(f.validate(config())), ("10.77.0.1", "10.77.0.2"))
        self.assertEqual(f.addresses(f.validate(config(role="foreign"))), ("10.77.0.2", "10.77.0.1"))

    def test_bad_values(self):
        for kwargs in (dict(name="../x"), dict(port=0), dict(port=True), dict(mtu=500),
                       dict(network="10.77.0.1/30"), dict(network="192.0.2.0/30"),
                       dict(remote="192.0.2.1"), dict(role="x")):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                f.validate(config(**kwargs))

    def test_conflicts(self):
        for other in (config(name="2"), config(name="2", port=5556),
                      config(name="2", port=5556, remote="198.51.100.3")):
            with self.assertRaises(ValueError):
                f.check_conflicts(config(), [other])
        f.check_conflicts(config(), [config(name="2", port=5556,
                          remote="198.51.100.3", network="10.77.1.0/30")])

    def test_encapsulation(self):
        args = f.link_args(config())
        self.assertIn("ipip", args)
        self.assertEqual(args[args.index("encap") + 1], "fou")
        self.assertEqual(args[args.index("encap-dport") + 1], "5555")
        self.assertIn("encap-csum", args)
        self.assertEqual(f.port_args(config())[-2:], ("peer_port", "5555"))

    @patch.object(f, "configs", return_value=[])
    @patch.object(f, "get_link", side_effect=[None, {"mtu": 1500}])
    @patch.object(f, "ipjson")
    def test_auto_mtu(self, ipjson, get_link, configs):
        ipjson.side_effect = [
            [{"ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.0.2.1", "prefixlen": 24}]}],
            [{"dst": "default"}], [{"dev": "eth0"}]]
        self.assertEqual(f.preflight(config()), 1472)

    @patch.object(f, "configs", return_value=[])
    @patch.object(f, "get_link", return_value={"mtu": 1500})
    def test_foreign_interface_protected(self, get_link, configs):
        with self.assertRaises(RuntimeError):
            f.preflight(config())

    @patch.object(f, "get_link", return_value={"ifalias": "other"})
    @patch.object(f, "run")
    def test_cleanup_refuses_unowned_device(self, run, get_link):
        with self.assertRaises(RuntimeError):
            f.cleanup(config(), {"link": True})
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
