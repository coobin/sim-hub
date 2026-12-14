import ipaddress
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch, mock_open

from tools import sip_usb


class UsbRoutes(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(
            slot="1-1.4",
            host="10.254.10.2",
            pbx="10.1.0.3",
            source="5062",
            port="16280",
            peers=ipaddress.IPv4Network("10.0.0.0/8"),
            rtp="18000:18019",
            module_rtp=sip_usb.MODULE_RTP,
        )

    def test_only_usb_neighbor_and_configured_sip_port(self):
        arp = (
            "header\n"
            "10.94.22.5 0x1 0x2 aa * testusb\n"
            "10.94.22.6 0x1 0x2 bb * eth0\n"
            "10.94.22.7 0x1 0x0 cc * testusb\n"
        )
        entries = "".join(
            f"ipv4 2 udp 17 {ttl} src=10.94.22.{last} dst=10.254.10.2 "
            f"sport=5062 dport={port} packets=1\n"
            for last, port, ttl in (
                (5, 16280, 20),
                (6, 16280, 179),
                (7, 16280, 170),
                (8, 16280, 150),
            )
        )
        with patch.object(sip_usb.Path, "read_text", return_value=arp):
            with patch("builtins.open", mock_open(read_data=entries)):
                self.assertEqual(sip_usb.peer_for(self.cfg, "testusb"), "10.94.22.5")
            with patch(
                "builtins.open", mock_open(read_data=entries.replace("16280", "5060"))
            ):
                self.assertIsNone(sip_usb.peer_for(self.cfg, "testusb"))

    def test_old_qualify_cannot_reclaim_the_new_modem_route(self):
        old, new = "10.94.22.5", "10.94.22.6"
        arp = "header\n" + "".join(f"{ip} 0x1 0x2 aa * testusb\n" for ip in (old, new))

        def flow(ip, ttl, received, sent):
            return (
                f"ipv4 2 udp 17 {ttl} src={ip} dst=10.254.10.2 "
                f"sport=5062 dport=16280 packets={received} bytes=999 "
                f"src=10.1.0.3 dst={ip} sport=16280 dport=5062 packets={sent}\n"
            )

        counts = {}

        def select(current, entries):
            with (
                patch.object(sip_usb.Path, "read_text", return_value=arp),
                patch("builtins.open", mock_open(read_data=entries)),
            ):
                return sip_usb.peer_for(self.cfg, "testusb", counts, current)

        self.assertEqual(select(None, flow(old, 100, 98, 62)), old)
        self.assertEqual(select(old, flow(old, 179, 98, 63) + flow(new, 29, 1, 0)), new)
        self.assertEqual(
            select(new, flow(old, 168, 98, 63) + flow(new, 166, 8, 8)), new
        )
        self.assertEqual(
            select(new, flow(old, 179, 98, 64) + flow(new, 164, 8, 8)), new
        )
        self.assertEqual(select(new, flow(old, 20, 99, 64) + flow(new, 160, 8, 8)), old)

    def test_dont_shadow_lan_route(self):
        with patch.object(sip_usb, "run") as run:
            run.return_value.stdout = '[{"dst":"10.1.0.0/24","dev":"eth0"}]'
            with self.assertRaises(RuntimeError):
                sip_usb.route(self.cfg, "testusb", "10.1.0.6", True)
            self.assertEqual(run.call_count, 1)

    def test_before_learning_peer_only_sip_is_mapped(self):
        with patch.object(sip_usb, "run") as run:
            run.return_value.returncode = 1
            sip_usb.rule(self.cfg, "testusb", True)
            rules = [" ".join(c.args) for c in run.call_args_list if "-I" in c.args]
            self.assertEqual(len(rules), 1)
            self.assertTrue(all("testusb" in r and "-p udp" in r for r in rules))
            self.assertIn("--dport 16280", rules[0])

    def test_rotating_rtp_ports_are_scoped_to_the_learned_peer(self):
        first, last = map(int, self.cfg.module_rtp.split(":"))
        for base in (40000, 40002, 40004, 65534, 1024):
            self.assertTrue(first <= base < base + 1 <= last, base)
        with patch.object(sip_usb, "run") as run:
            run.return_value.returncode = 1
            sip_usb.rule(self.cfg, "testusb", True, "10.94.22.5")
            rules = [" ".join(c.args) for c in run.call_args_list if "-I" in c.args]
            self.assertEqual(len(rules), 2)
            self.assertIn("-i testusb -s 10.94.22.5 -d 10.254.10.2", rules[0])
            self.assertIn("--sport 1024:65535 --dport 18000:18019", rules[0])
            self.assertIn("DNAT --to-destination 10.1.0.3", rules[0])
            self.assertIn("-o testusb -s 10.1.0.3 -d 10.94.22.5", rules[1])
            self.assertIn("--sport 18000:18019 --dport 1024:65535", rules[1])
            self.assertIn("SNAT --to-source 10.254.10.2", rules[1])

    def test_peer_change_and_stop_remove_previous_media_rules(self):
        a, b = "10.94.22.5", "10.94.22.6"
        args = (self.cfg, "testusb")
        with (
            patch.object(sip_usb, "usb_net", return_value="testusb"),
            patch.object(sip_usb, "peer_for", side_effect=[a, b, SystemExit]),
            patch.object(sip_usb.time, "sleep"),
            patch.object(sip_usb, "route") as route,
            patch.object(sip_usb, "rule") as rule,
            self.assertRaises(SystemExit),
        ):
            sip_usb.serve(self.cfg)
        self.assertEqual(
            rule.call_args_list,
            [
                call(*args, True),
                call(*args, True, a),
                call(*args, False, a),
                call(*args, True, b),
                call(*args, False, b),
                call(*args, False),
            ],
        )
        route.assert_has_calls([call(*args, a, False), call(*args, b, False)])
