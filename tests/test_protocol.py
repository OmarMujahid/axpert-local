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


class Vm1OneKilowatt(unittest.TestCase):
    """RCT Axpert VM1 1K 12V, firmware 00009.52 / 00003.39.

    Captured over USB HID (0665:5161) with no AC input, so the unit is in
    battery mode and inverting.  QPIGS is the 21-field variant (no
    feed-to-grid extension), and QPIRI reports '-' for max parallel units.
    """

    QPIGS_21 = ("001.0 00.0 228.0 50.0 0000 0000 000 397 13.28 000 084 0043 "
                "0000 000.0 13.29 00001 10010000 00 03 00000 000")
    QPIRI_1K = ("230.0 04.3 230.0 50.0 04.3 1000 1000 12.0 11.5 11.4 13.8 13.8 "
                "2 10 20 1 0 2 - 01 1 0 14.0 0 0")

    def test_qpigs_21_fields(self):
        p = axpert.parse(axpert.QPIGS, self.QPIGS_21)
        self.assertEqual(p["grid_voltage"]["value"], "001.0")
        self.assertEqual(p["ac_out_voltage"]["value"], "228.0")
        self.assertEqual(p["battery_voltage"]["value"], "13.28")
        self.assertEqual(p["battery_capacity"]["value"], "084")
        self.assertEqual(p["heatsink_temp"]["value"], "0043")
        self.assertEqual(p["status_bits"]["value"], "10010000")
        self.assertFalse(any(k.startswith("unmapped") for k in p))

    def test_qpigs_status_bits(self):
        bits = axpert.parse_status_bits("10010000", axpert.STATUS_BITS)
        on = {b["key"] for b in bits if b["on"]}
        self.assertEqual(on, {"sbu_priority_version", "load_on"})

    def test_qpiri_1k_ratings(self):
        p = axpert.parse(axpert.QPIRI, self.QPIRI_1K)
        self.assertEqual(p["ac_out_rating_va"]["value"], "1000")
        self.assertEqual(p["ac_out_rating_w"]["value"], "1000")
        self.assertEqual(p["battery_rating_voltage"]["value"], "12.0")
        self.assertEqual(p["battery_type"]["pretty"], "User-defined")
        self.assertEqual(p["max_ac_charge_current"]["value"], "10")
        self.assertEqual(p["max_charge_current"]["value"], "20")
        self.assertEqual(p["parallel_max_num"]["value"], "-")

    def test_qflag(self):
        f = axpert.parse_flags("EaxyzDbjkuv")
        self.assertTrue(f["Buzzer"])
        self.assertTrue(f["LCD backlight"])
        self.assertTrue(f["Alarm on primary source interrupt"])
        self.assertTrue(f["Fault code record"])
        self.assertFalse(f["Overload bypass"])
        self.assertFalse(f["Power saving"])
        self.assertFalse(f["Overload restart"])

    def test_qpiws_line_fail(self):
        names = [w["name"] for w in axpert.parse_warnings("000001" + "0" * 30)]
        self.assertEqual(names, ["Line fail"])

    def test_qmod_battery(self):
        self.assertEqual(axpert.MODES["B"], "Battery")


if __name__ == "__main__":
    unittest.main()
