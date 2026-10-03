"""Offline checks for the protocol layer — no inverter needed.
    python -m unittest discover tests"""
import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import axpert  # noqa: E402


def frame(body):
    return body + axpert.crc16(body) + b"\r"


class Crc(unittest.TestCase):
    def test_known_commands(self):
        # checksums observed working against a real VM III
        for cmd, crc in [("QPI", "beac"), ("QPIGS", "b7a9"), ("QMOD", "49c1"),
                         ("QPIRI", "f854"), ("QPIWS", "b4da"), ("QED20270816", "c520")]:
            self.assertEqual(axpert.crc16(cmd.encode()).hex(), crc, cmd)

    def test_reply_crc_covers_the_parenthesis(self):
        # the inverter's well-known error reply is "(NAKss"
        self.assertEqual(axpert.crc16(b"(NAK"), b"ss")

    def test_control_bytes_are_bumped(self):
        for data in (b"QPIGS", b"QDI", b"QBMS", b"QFLAG", b"QMN", b"QT"):
            for byte in axpert.crc16(data):
                self.assertNotIn(byte, (0x28, 0x0A, 0x0D))


class Replies(unittest.TestCase):
    def test_good_reply(self):
        self.assertEqual(axpert.verify_reply(frame(b"(230.0 50.0")), "230.0 50.0")

    def test_corrupted_reply_is_dropped(self):
        bad = bytearray(frame(b"(230.0 50.0"))
        bad[3] ^= 1
        self.assertIsNone(axpert.verify_reply(bytes(bad)))

    def test_nak_is_none(self):
        self.assertIsNone(axpert.verify_reply(frame(b"(NAK")))


class Parsing(unittest.TestCase):
    QPIGS_24 = ("000.0 00.0 230.0 49.9 0183 0082 003 372 53.30 000 099 0050 00.2 061.0 "
                "00.00 00002 00010000 00 00 00009 011 0 00 0000")

    def test_qpigs_24_fields(self):
        p = axpert.parse(axpert.QPIGS, self.QPIGS_24)
        self.assertEqual(p["ac_out_w"]["value"], "0082")
        self.assertEqual(p["battery_capacity"]["value"], "099")
        self.assertEqual(p["feed_to_grid_power"]["value"], "0000")
        self.assertFalse(any(k.startswith("unmapped") for k in p))

    def test_extra_fields_are_kept_not_dropped(self):
        p = axpert.parse(axpert.QPIGS, self.QPIGS_24 + " 7 8")
        self.assertEqual(p["unmapped_25"]["value"], "7")

    def test_warning_bits(self):
        names = [w["name"] for w in axpert.parse_warnings("000001" + "0" * 30)]
        self.assertEqual(names, ["Line fail"])

    def test_flags(self):
        f = axpert.parse_flags("EakxyzDbdjuv")
        self.assertTrue(f["Buzzer"])
        self.assertFalse(f["Power saving"])
        self.assertFalse(f["Overload restart"])


if __name__ == "__main__":
    unittest.main()
