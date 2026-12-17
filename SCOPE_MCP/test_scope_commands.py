"""无硬件回归测试：模拟 SCPI 响应，覆盖 MSO 4/5/6、MDO3000 及 server 层，不连接真实示波器。"""

import csv
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import scope_commands
import server
from scope_client import ScopeCommandError, ScopeConnectionError, TekScope, scope_lock


class ScopeClientTests(unittest.TestCase):
    def test_query_honors_response_length_limit(self):
        for limit, should_raise in ((8, True), (16, False)):
            with self.subTest(limit=limit):
                scope = TekScope("192.0.2.1")
                scope.sock = MagicMock()
                scope.sock.recv.return_value = b"1,2,3,4,5\n"
                if should_raise:
                    with self.assertRaises(ScopeCommandError):
                        scope.query("CURVE?", max_bytes=limit)
                else:
                    self.assertEqual(scope.query("CURVE?", max_bytes=limit), "1,2,3,4,5")
                scope.sock.sendall.assert_called_once_with(b"CURVE?\n")

    def test_query_raw_block_parses_binary_payload(self):
        scope = TekScope("192.0.2.1")
        scope.sock = MagicMock()
        payload = struct.pack("<3h", -100, 0, 250)
        header = f"#1{len(payload)}".encode("ascii")
        scope.sock.recv.side_effect = [header[:2], header[2:], payload, b"\n"]
        data = scope.query_raw_block("CURVE?")
        self.assertEqual(data, payload)
        scope.sock.sendall.assert_called_once_with(b"CURVE?\n")

    def test_scope_lock_is_reentrant_per_ip(self):
        with scope_lock("192.0.2.99"):
            with scope_lock("192.0.2.99"):
                pass


class ScopeCommandsTests(unittest.TestCase):
    def setUp(self):
        scope_patch = patch("scope_commands.TekScope")
        self.scope = scope_patch.start().return_value.__enter__.return_value
        self.addCleanup(scope_patch.stop)
        self.scope.check_error.return_value = []
        self.meas_list_sequence = None
        self.responses = {
            "*IDN?": "TEKTRONIX,MSO44,B000000,CF:91.1CT FV:2.12.8",
            "*OPC?": "1",
            "DISplay:GLObal:CH1:STATE?": "1",
            "DISplay:GLObal:CH2:STATE?": "1",
            "DISplay:GLObal:CH3:STATE?": "0",
            "DISplay:GLObal:CH4:STATE?": "0",
            "SELect:CH1?": "1",
            "SELect:CH2?": "1",
            "SELect:CH3?": "0",
            "SELect:CH4?": "0",
            "CH1:SCAle?": "1.0", "CH1:COUPling?": "DC", "CH1:POSition?": "0.0",
            "CH1:OFFSet?": "0.0", "CH1:BANdwidth?": "20.0E+6", "CH1:TERmination?": "1.0E+6",
            "CH1:INVert?": "0", "CH1:PROBe:GAIN?": "1.0", "CH1:LABel:NAMe?": '""',
            "CH1:LABel?": '""', "CH1:PROBe:ID:TYPe?": '"1X"', "CH1:PROBe:UNIts?": '"V"',
            "CH2:SCAle?": "0.5", "CH2:COUPling?": "DC", "CH2:POSition?": "1.0",
            "CH2:OFFSet?": "0.0", "CH2:BANdwidth?": "20.0E+6", "CH2:TERmination?": "1.0E+6",
            "CH2:INVert?": "0", "CH2:PROBe:GAIN?": "1.0", "CH2:LABel:NAMe?": '"SIG"',
            "CH2:LABel?": '"SIG"', "CH2:PROBe:ID:TYPe?": '"10X"', "CH2:PROBe:UNIts?": '"V"',
            "CH3:SCAle?": "5.0", "CH3:COUPling?": "AC", "CH3:POSition?": "0.0",
            "CH3:OFFSet?": "0.0", "CH3:BANdwidth?": "20.0E+6", "CH3:TERmination?": "1.0E+6",
            "CH3:INVert?": "0", "CH3:PROBe:GAIN?": "1.0", "CH3:LABel:NAMe?": '""',
            "CH3:LABel?": '""', "CH3:PROBe:ID:TYPe?": '"1X"', "CH3:PROBe:UNIts?": '"V"',
            "CH4:SCAle?": "5.0", "CH4:COUPling?": "DC", "CH4:POSition?": "0.0",
            "CH4:OFFSet?": "0.0", "CH4:BANdwidth?": "20.0E+6", "CH4:TERmination?": "1.0E+6",
            "CH4:INVert?": "0", "CH4:PROBe:GAIN?": "1.0", "CH4:LABel:NAMe?": '""',
            "CH4:LABel?": '""', "CH4:PROBe:ID:TYPe?": '"1X"', "CH4:PROBe:UNIts?": '"V"',
            "HORizontal:SCAle?": "0.001",
            "HORizontal:POSition?": "50.0",
            "HORizontal:RECOrdlength?": "1000",
            "HORizontal:MODE?": "AUTO",
            "HORizontal:MODE:SAMPLERate?": "1.0E+6",
            "HORizontal:SAMPLERate?": "1.0E+6",
            "HORizontal:DELay:MODe?": "0",
            "HORizontal:DELay:TIMe?": "0.0",
            "HORizontal:ROLL?": "0",
            "TRIGger:STATE?": "AUTO",
            "TRIGger:A:TYPe?": "EDGE",
            "TRIGger:A:EDGE:SOUrce?": "CH1",
            "TRIGger:A:EDGE:SLOpe?": "RISE",
            "TRIGger:A:EDGE:COUPling?": "DC",
            "TRIGger:A:MODe?": "AUTO",
            "TRIGger:A:HOLDoff:BY?": "TIME",
            "TRIGger:A:HOLDoff:TIMe?": "0.0",
            "TRIGger:A:LEVel:CH1?": "0.5",
            "TRIGger:A:LEVel:CH2?": "0.5",
            "TRIGger:A:LEVel:CH3?": "1.2",
            "ACQuire:STATE?": "1",
            "ACQuire:STOPAfter?": "RUNSTOP",
            "ACQuire:MODe?": "SAMPLE",
            "ACQuire:NUMAVg?": "16",
            "ACQuire:NUMACq?": "5",
            "MEASUrement:LIST?": "MEAS1",
            "MEASUrement:MEAS1:TYPe?": "MAXIMUM",
            "MEASUrement:MEAS1:SOUrce1?": "CH1",
            "MEASUrement:MEAS1:RESUlts:CURRentacq:MEAN?": "3.3",
            "MEASUrement:MEAS1:RESUlts:ALLAcqs:MEAN?": "3.3",
            "MEASUrement:MEAS1:RESUlts:ALLAcqs:MINimum?": "3.2",
            "MEASUrement:MEAS1:RESUlts:ALLAcqs:MAXimum?": "3.4",
            "MEASUrement:MEAS1:RESUlts:ALLAcqs:STDDev?": "0.05",
            "MEASUrement:MEAS1:RESUlts:ALLAcqs:POPUlation?": "10",
            "MATH:LIST?": "NONE",
            "BUS:LIST?": "NONE",
            "DISplay:WAVEView1:CURSor:CURSOR1:STATE?": "0",
        }

        def query_dispatch(command, **kwargs):
            if command == "MEASUrement:LIST?" and self.meas_list_sequence:
                return self.meas_list_sequence.pop(0)
            return self.responses[command]

        self.scope.query.side_effect = query_dispatch
        sleep_patch = patch("scope_commands.time.sleep")
        sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def test_idn(self):
        self.assertEqual(scope_commands.get_idn("192.0.2.1"), self.responses["*IDN?"])

    def test_mso_measurement_uses_temp_slot_and_deletes_it(self):
        self.meas_list_sequence = ["MEAS1", "MEAS1,MEAS2"]
        self.responses.update({
            "MEASUrement:MEAS2:RESUlts:CURRentacq:MEAN?": "1000.0",
            "MEASUrement:MEAS2:RESUlts:ALLAcqs:MEAN?": "1000.5",
            "MEASUrement:MEAS2:RESUlts:ALLAcqs:MINimum?": "999.0",
            "MEASUrement:MEAS2:RESUlts:ALLAcqs:MAXimum?": "1002.0",
            "MEASUrement:MEAS2:RESUlts:ALLAcqs:STDDev?": "0.5",
            "MEASUrement:MEAS2:RESUlts:ALLAcqs:POPUlation?": "4",
        })
        result = scope_commands.get_measurement("192.0.2.1", "ch1", "OVERshoot")
        self.assertEqual(result["channel"], "CH1")
        self.assertEqual(result["mapped_type"], "POVERSHOOT")
        self.assertEqual(result["value"], 1000.0)
        self.assertEqual(result["stats"]["population"], 4)
        self.scope.write.assert_any_call("MEASUrement:ADDMEAS POVERSHOOT")
        self.scope.write.assert_any_call("MEASUrement:MEAS2:SOUrce1 CH1")
        self.scope.write.assert_any_call('MEASUrement:DELete "MEAS2"')

    def test_mso_measurement_rejects_9e37_sentinel_and_cleans_up(self):
        self.meas_list_sequence = ["MEAS1", "MEAS1,MEAS2"]
        self.responses["MEASUrement:MEAS2:RESUlts:CURRentacq:MEAN?"] = "9.91E+37"
        with self.assertRaises(ScopeCommandError):
            scope_commands.get_measurement("192.0.2.1", "CH2", "FREQUENCY")
        self.scope.write.assert_any_call('MEASUrement:DELete "MEAS2"')

    def test_mso_measurement_rejects_invalid_enum_without_returning_stale_value(self):
        self.meas_list_sequence = ["MEAS1"]
        self.scope.check_error.return_value = ['141,"Invalid character data"']
        with self.assertRaises(ScopeCommandError):
            scope_commands.get_measurement("192.0.2.1", "CH2", "BADTYPE")

    def test_mso_channel_writes_extended_params_and_detects_silent_ignore(self):
        self.responses["CH3:COUPling?"] = "AC"  # 模拟 1MΩ 探头静默忽略 DCREJECT
        result = scope_commands.set_channel(
            "192.0.2.1", "ch3", enabled=True, scale=2.0, coupling="DCREJECT",
            position=-1.0, offset=0.5, bandwidth="20e6", termination=1e6,
            invert=True, label="VOUT", probe_gain=0.1,
        )
        self.scope.write.assert_any_call("DISplay:GLObal:CH3:STATE ON")
        self.scope.write.assert_any_call("CH3:SCAle 2.0")
        self.scope.write.assert_any_call("CH3:COUPling DCREJECT")
        self.scope.write.assert_any_call("CH3:OFFSet 0.5")
        self.scope.write.assert_any_call("CH3:BANdwidth 2e+07")
        self.scope.write.assert_any_call("CH3:TERmination 1e+06")
        self.scope.write.assert_any_call("CH3:INVert ON")
        self.scope.write.assert_any_call('CH3:LABel:NAMe "VOUT"')
        self.scope.write.assert_any_call("CH3:PROBe:GAIN 0.1")
        self.assertTrue(any("DCREJECT" in w for w in result["warnings"]))
        self.assertEqual(result["actual"]["coupling"], "AC")

    def test_mso_trigger_uses_per_channel_level_command(self):
        self.responses["TRIGger:A:EDGE:SOUrce?"] = "CH2"
        self.responses["TRIGger:A:LEVel:CH2?"] = "1.6"
        result = scope_commands.set_trigger(
            "192.0.2.1", source="CH2", level=1.5, mode="AUTO", slope="RISE",
            coupling="HFREJ", holdoff=1e-4,
        )
        self.scope.write.assert_any_call("TRIGger:A:TYPe EDGE")
        self.scope.write.assert_any_call("TRIGger:A:EDGE:SOUrce CH2")
        self.scope.write.assert_any_call("TRIGger:A:EDGE:SLOpe RISE")
        self.scope.write.assert_any_call("TRIGger:A:EDGE:COUPling HFREJ")
        self.scope.write.assert_any_call("TRIGger:A:LEVel:CH2 1.5")
        self.scope.write.assert_any_call("TRIGger:A:MODe AUTO")
        self.scope.write.assert_any_call("TRIGger:A:HOLDoff:BY TIME")
        self.scope.write.assert_any_call("TRIGger:A:HOLDoff:TIMe 0.0001")
        self.assertEqual(result["actual"]["level"], 1.6)
        self.assertTrue(any("1.6" in w for w in result["warnings"]))

    def test_mso_waveform_binary_pt_off_decimation_and_csv(self):
        self.responses.update({
            "HORizontal:RECOrdlength?": "5",
            "WFMOutpre:XINcr?": "0.001",
            "WFMOutpre:XZEro?": "0.0",
            "WFMOutpre:PT_Off?": "2",
            "WFMOutpre:YMUlt?": "0.5",
            "WFMOutpre:YZEro?": "1.0",
            "WFMOutpre:YOFf?": "2.0",
            "WFMOutpre:BYT_Nr?": "2",
            "WFMOutpre:BYT_Or?": "LSB",
            "WFMOutpre:NR_Pt?": "5",
        })
        self.scope.query_raw_block.return_value = struct.pack("<5h", 2, 4, 0, 6, 2)
        with tempfile.TemporaryDirectory() as tmp:
            csv_file = os.path.join(tmp, "out.csv")
            result = scope_commands.get_waveform(
                "192.0.2.1", channel="CH1", max_points=3, save_csv_path=csv_file
            )
            self.assertEqual(result["total_points"], 5)
            self.assertEqual(result["n_points"], 3)
            self.assertTrue(result["decimated"])
            self.assertEqual(result["byte_width"], 2)
            # t[i] = 0.0 + (i - 2) * 0.001 -> [-0.002, 0.0, +0.002]
            self.assertAlmostEqual(result["time"][0], -0.002)
            self.assertAlmostEqual(result["time"][1], 0.0)
            self.assertAlmostEqual(result["time"][2], 0.002)
            # voltages for raw [2, 4, 0, 6, 2] -> [1.0, 2.0, 0.0, 3.0, 1.0]
            self.assertEqual(result["stats"]["v_min"], 0.0)
            self.assertEqual(result["stats"]["v_max"], 3.0)
            self.assertEqual(result["stats"]["v_pp"], 3.0)
            with open(csv_file, "r", encoding="utf-8") as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 6)  # header + 5 full points

    def test_mso_waveform_disabled_channel_fails_fast(self):
        with self.assertRaises(ScopeCommandError) as ctx:
            scope_commands.get_waveform("192.0.2.1", channel="CH3")
        self.assertIn("未开启显示", str(ctx.exception))
        self.scope.query_raw_block.assert_not_called()

    def test_mdo_measurement_uses_immediate_commands(self):
        for model in ("MDO3012", "MDO3014", "MDO3022", "MDO3024", "MDO3032",
                      "MDO3034", "MDO3052", "MDO3054", "MDO3102", "MDO3104"):
            with self.subTest(model=model):
                self.scope.write.reset_mock()
                self.responses["*IDN?"] = f"TEKTRONIX, {model.lower()} ,B000000,FV:1.0"
                self.responses["MEASUrement:IMMed:VALue?"] = "3.3"
                result = scope_commands.get_measurement("192.0.2.1", "CH2", "RMS")
                self.assertEqual(result["value"], 3.3)
                self.scope.write.assert_any_call("MEASUrement:IMMed:SOUrce1 CH2")
                self.scope.write.assert_any_call("MEASUrement:IMMed:TYPe RMS")

    def test_mdo_measurement_names_match_manual(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3054,B000000,FV:1.0"
        self.responses["MEASUrement:IMMed:VALue?"] = "1.0"
        for requested, actual in (("RISetime", "RISE"), ("FALltime", "FALL"),
                                  ("OVERshoot", "POVERSHOOT"), ("NOVERSHOOT", "NOVERSHOOT")):
            with self.subTest(requested=requested):
                self.scope.write.reset_mock()
                result = scope_commands.get_measurement("192.0.2.1", meas_type=requested)
                self.scope.write.assert_any_call(f"MEASUrement:IMMed:TYPe {actual}")
                self.assertEqual(result["type"], requested)

    def test_mdo_invalid_measurement_sentinel_is_rejected(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3054,B000000,FV:1.0"
        self.responses["MEASUrement:IMMed:VALue?"] = "9.9E37"
        with self.assertRaises(ScopeCommandError):
            scope_commands.get_measurement("192.0.2.1")

    def test_mdo34_is_not_misidentified_as_mdo3000(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO34,B000000,FV:1.0"
        self.meas_list_sequence = ["MEAS1", "MEAS1,MEAS2"]
        self.responses["MEASUrement:MEAS2:RESUlts:CURRentacq:MEAN?"] = "1.0"
        self.responses["MEASUrement:MEAS2:RESUlts:ALLAcqs:MEAN?"] = "1.0"
        self.responses["MEASUrement:MEAS2:RESUlts:ALLAcqs:MINimum?"] = "1.0"
        self.responses["MEASUrement:MEAS2:RESUlts:ALLAcqs:MAXimum?"] = "1.0"
        self.responses["MEASUrement:MEAS2:RESUlts:ALLAcqs:STDDev?"] = "0.0"
        self.responses["MEASUrement:MEAS2:RESUlts:ALLAcqs:POPUlation?"] = "1"
        scope_commands.get_measurement("192.0.2.1", meas_type="RMS")
        self.scope.write.assert_any_call("MEASUrement:ADDMEAS RMS")
        self.assertNotIn(call("MEASUrement:IMMed:TYPe RMS"), self.scope.write.call_args_list)

    def test_mdo_non_numeric_measurement_is_preserved(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3054,B000000,FV:1.0"
        self.responses["MEASUrement:IMMed:VALue?"] = "***"
        self.assertEqual(scope_commands.get_measurement("192.0.2.1")["value"], "***")

    def test_mdo_level_only_rejects_non_analog_trigger_source(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3054,B000000,FV:1.0",
            "TRIGger:A:EDGE:SOUrce?": "D0",
        })
        with self.assertRaises(ValueError):
            scope_commands.set_trigger("192.0.2.1", level=0.5)
        self.scope.write.assert_not_called()

    def test_mdo_pulsewidth_trigger_uses_verified_syntax(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3014,B000000,FV:v1.24",
            "TRIGger:A:TYPe?": "PULSE",
            "TRIGger:A:PULsewidth:SOUrce?": "CH1",
            "TRIGger:A:PULsewidth:POLarity?": "POSITIVE",
            "TRIGger:A:PULsewidth:WHEn?": "LESSTHAN",
            "TRIGger:A:PULsewidth:WIDth?": "1.0E-6",
        })
        res = scope_commands.set_trigger(
            "192.0.2.1", source="CH1", level=1.0,
            pulse_polarity="POSITIVE", pulse_when="LESSTHAN", pulse_width=1e-6,
        )
        self.scope.write.assert_any_call("TRIGger:A:TYPe PULSe")
        self.scope.write.assert_any_call("TRIGger:A:PULsewidth:SOUrce CH1")
        self.scope.write.assert_any_call("TRIGger:A:PULsewidth:POLarity POSITIVE")
        self.scope.write.assert_any_call("TRIGger:A:PULsewidth:WHEn LESSTHAN")
        self.scope.write.assert_any_call("TRIGger:A:PULsewidth:WIDth 1e-06")
        self.scope.write.assert_any_call("TRIGger:A:LEVel:CH1 1.0")
        self.assertEqual(res["actual"]["pulse_when"], "LESSTHAN")

    def test_mdo_without_bus_option_skips_bus_queries(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3014,B000000,FV:v1.24",
            "*OPT?": "100MHz:100MHz bandwidth",
            "SELect:MATH?": "0",
            "CURSor:FUNCtion?": "OFF",
            "MEASUrement:MEAS1:STATE?": "0",
            "MEASUrement:MEAS2:STATE?": "0",
            "MEASUrement:MEAS3:STATE?": "0",
            "MEASUrement:MEAS4:STATE?": "0",
        })
        st = scope_commands.get_scope_status("192.0.2.1")
        self.assertEqual(st["bus_list"], [])
        bus = scope_commands.get_bus_info("192.0.2.1")
        self.assertEqual(bus["count"], 0)
        self.assertIn("未检测到协议总线", bus["note"])

    def test_mdo_math_fft_maps_dbm_to_db_and_clear_resets_stats(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3054,B000000,FV:1.0",
            "SELect:MATH?": "1",
            "MATH:TYPe?": "FFT",
            "MATH:DEFine?": '"FFT(CH1)"',
        })
        scope_commands.configure_math_fft(
            "192.0.2.1", action="set", source1="CH1", window="HANNING", mag_unit="DBM"
        )
        self.scope.write.assert_any_call("MATH:SPECTral:MAG DB")

        self.scope.write.reset_mock()
        scope_commands.run_acquisition("192.0.2.1", "clear")
        self.scope.write.assert_any_call("MEASUrement:STATIstics:COUNt RESEt")

    def test_large_record_length_is_bounded_safely(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3054,B000000,FV:1.0",
            "HORizontal:RECOrdlength?": "10000000",
            "WFMOutpre:XINcr?": "1e-6", "WFMOutpre:XZEro?": "0.0", "WFMOutpre:PT_Off?": "0",
            "WFMOutpre:YMUlt?": "0.1", "WFMOutpre:YZEro?": "0.0", "WFMOutpre:YOFf?": "0.0",
            "WFMOutpre:BYT_Nr?": "2", "WFMOutpre:BYT_Or?": "LSB", "WFMOutpre:NR_Pt?": "2",
        })
        self.scope.query_raw_block.return_value = struct.pack("<2h", 1, 2)
        res = scope_commands.get_waveform("192.0.2.1", channel="CH1", max_points=100)
        self.assertTrue(res["truncated_by_limit"])
        self.scope.write.assert_any_call("DATa:STOP 2000000")

    def test_malformed_idn_is_rejected_before_writing(self):
        self.responses["*IDN?"] = "invalid response"
        with self.assertRaises(ScopeCommandError):
            scope_commands.set_channel("192.0.2.1", "CH1", enabled=True)
        self.scope.write.assert_not_called()

    def test_mdo_channel_uses_select(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3054,B000000,FV:1.0"
        result = scope_commands.set_channel("192.0.2.1", "CH3", enabled=True, coupling="dcreject")
        self.scope.write.assert_any_call("SELect:CH3 ON")
        self.scope.write.assert_any_call("CH3:COUPling DCREJECT")
        self.assertEqual(result["applied"], {"enabled": True, "coupling": "DCREJECT"})

    def test_gnd_coupling_is_rejected_before_writing(self):
        for model in ("MDO3054", "MSO44"):
            with self.subTest(model=model):
                self.responses["*IDN?"] = f"TEKTRONIX,{model},B000000,FV:1.0"
                with self.assertRaises(ValueError):
                    scope_commands.set_channel("192.0.2.1", "CH1", enabled=True, coupling="GND")
        self.scope.write.assert_not_called()

    def test_mdo_two_channel_models_reject_ch3_and_ch4(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3012,B000000,FV:1.0"
        for operation in (
            lambda: scope_commands.set_channel("192.0.2.1", "CH3", enabled=True),
            lambda: scope_commands.get_waveform("192.0.2.1", "CH4"),
            lambda: scope_commands.get_measurement("192.0.2.1", "CH3"),
            lambda: scope_commands.set_trigger("192.0.2.1", source="CH4", level=1.0),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                operation()
        self.scope.write.assert_not_called()

    def test_mdo_level_only_uses_current_trigger_source(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3054,B000000,FV:1.0",
            "TRIGger:A:EDGE:SOUrce?": "CH2",
        })
        scope_commands.set_trigger("192.0.2.1", level=0.5)
        self.scope.write.assert_any_call("TRIGger:A:LEVel:CH2 0.5")

    def test_mdo_waveform_ascii_mode_and_pt_off_zero(self):
        self.responses.update({
            "*IDN?": "TEKTRONIX,MDO3054,B000000,FV:1.0",
            "HORizontal:RECOrdlength?": "3",
            "WFMOutpre:XINcr?": "0.001",
            "WFMOutpre:XZEro?": "0.1",
            "WFMOutpre:PT_Off?": "0",
            "WFMOutpre:YMUlt?": "0.5",
            "WFMOutpre:YZEro?": "1.0",
            "WFMOutpre:YOFf?": "2.0",
            "WFMOutpre:BYT_Nr?": "2",
            "WFMOutpre:BYT_Or?": "LSB",
            "WFMOutpre:NR_Pt?": "3",
            "CURVE?": "2,4,0",
        })
        result = scope_commands.get_waveform("192.0.2.1", max_points=1000, encoding="ascii")
        self.assertEqual(result["voltage"], [1.0, 2.0, 0.0])
        self.assertAlmostEqual(result["time"][0], 0.1)
        self.assertAlmostEqual(result["time"][2], 0.102)

    def test_acquisition_actions_and_wait_single(self):
        self.responses["ACQuire:STATE?"] = "0"
        self.responses["TRIGger:STATE?"] = "SAVE"
        res = scope_commands.run_acquisition(
            "192.0.2.1", "single", acquire_mode="HIRES", wait_timeout=2.0
        )
        self.scope.write.assert_any_call("ACQuire:MODe HIRES")
        self.scope.write.assert_any_call("ACQuire:STOPAfter SEQuence")
        self.scope.write.assert_any_call("ACQuire:STATE ON")
        self.assertTrue(res["triggered"])

        self.scope.write.reset_mock()
        scope_commands.run_acquisition("192.0.2.1", "force")
        self.scope.write.assert_any_call("TRIGger FORCe")

    def test_horizontal_extended_and_warning_in_auto_mode(self):
        res = scope_commands.set_horizontal(
            "192.0.2.1", scale=0.001, position=50, sample_rate=5e6, roll_mode="OFF"
        )
        self.scope.write.assert_any_call("HORizontal:SCAle 0.001")
        self.scope.write.assert_any_call("HORizontal:POSition 50.0")
        self.scope.write.assert_any_call("HORizontal:MODE:SAMPLERate 5000000.0")
        self.scope.write.assert_any_call("HORizontal:ROLL OFF")
        self.assertTrue(any("AUTO" in w for w in res["warnings"]))

    def test_get_scope_status_aggregates_all_sections(self):
        status = scope_commands.get_scope_status("192.0.2.1")
        self.assertEqual(status["model"], "MSO44")
        self.assertEqual(set(status["channels"].keys()), {"CH1", "CH2", "CH3", "CH4"})
        self.assertEqual(len(status["panel_measurements"]), 1)
        self.assertEqual(status["horizontal"]["scale"], 0.001)
        self.assertEqual(status["trigger"]["source"], "CH1")

    def test_manage_setup_default_requires_confirm(self):
        with self.assertRaises(ValueError):
            scope_commands.manage_setup("192.0.2.1", "default", confirm=False)
        scope_commands.manage_setup("192.0.2.1", "default", confirm=True)
        self.scope.write.assert_any_call("FACtory")

    def test_scpi_command_rejects_multiline(self):
        with self.assertRaises(ValueError):
            scope_commands.scpi_command("192.0.2.1", "*IDN?\n*RST")

    def test_invalid_arguments_do_not_write(self):
        for operation in (
            lambda: scope_commands.get_measurement("192.0.2.1", meas_type="RMS;*RST"),
            lambda: scope_commands.get_waveform("192.0.2.1", max_points=0),
            lambda: scope_commands.get_waveform("192.0.2.1", channel="CH9"),
            lambda: scope_commands.set_channel("192.0.2.1", "CH1", enabled="ON"),
            lambda: scope_commands.set_channel("192.0.2.1", "CH1", scale=-1),
            lambda: scope_commands.set_horizontal("192.0.2.1", position=150),
        ):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                operation()
        self.scope.write.assert_not_called()


class ServerToolTests(unittest.TestCase):
    def test_get_idn_error_returns_string_not_dict(self):
        with patch("server.scope_commands.get_idn", side_effect=ScopeConnectionError("timeout")):
            res = server.get_idn("192.0.2.1")
        self.assertIsInstance(res, str)
        self.assertIn("连接失败", res)

    def test_manage_scopes_add_list_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "scopes.json")
            with patch.object(server, "CONFIG_PATH", cfg):
                res_add = server.manage_scopes("add", ip="192.0.2.10", alias="LabMSO44")
                self.assertEqual(len(res_add["scopes"]), 1)
                listed = server.list_scopes()
                self.assertEqual(listed, ["192.0.2.10 (LabMSO44)"])
                res_rm = server.manage_scopes("remove", ip="192.0.2.10")
                self.assertEqual(res_rm["removed"], 1)
                with open(cfg, "r", encoding="utf-8") as f:
                    self.assertEqual(json.load(f), {"scopes": []})


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        visa_patch = patch("scope_commands.pyvisa.ResourceManager")
        self.manager = visa_patch.start().return_value
        self.addCleanup(visa_patch.stop)
        self.instrument = self.manager.open_resource.return_value
        self.responses = {
            "*IDN?": "TEKTRONIX,MSO44,B000000,CF:91.1CT FV:1.0",
            "SAVE:IMAGe:FILEName?": '"original.png"',
            "SAVE:IMAGe:FILEFormat?": "BMP",
            "*OPC?": "1",
        }
        self.instrument.query.side_effect = lambda command: self.responses[command]
        self.png = scope_commands._PNG_HEADER + b"test image" + scope_commands._PNG_END
        self.instrument.read_raw.return_value = self.png + b"\n"
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.path = Path(temp_dir.name) / "screen.png"

    def test_mso_screenshot(self):
        result = scope_commands.get_screenshot("192.0.2.1", str(self.path))
        self.assertEqual(result, str(self.path))
        self.assertEqual(self.path.read_bytes(), self.png)
        self.instrument.write.assert_any_call("SAVE:IMAGe")
        self.instrument.write.assert_any_call('SAVE:IMAGe:FILEName "original.png"')
        self.instrument.close.assert_called_once()
        self.manager.close.assert_called_once()

    def test_mdo_screenshot_uses_hardcopy_and_restores_format(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3054,B000000,FV:1.0"
        scope_commands.get_screenshot("192.0.2.1", str(self.path))
        self.assertEqual(self.path.read_bytes(), self.png)
        self.assertEqual(self.instrument.write.call_args_list, [
            call("HEADer OFF"), call("SAVE:IMAGe:FILEFormat PNG"),
            call("HARDCopy STARt"), call("SAVE:IMAGe:FILEFormat BMP"),
        ])

    def test_incomplete_png_is_rejected(self):
        self.instrument.read_raw.return_value = scope_commands._PNG_HEADER + b"truncated"
        with self.assertRaises(ScopeCommandError):
            scope_commands.get_screenshot("192.0.2.1", str(self.path))
        self.assertFalse(self.path.exists())
        self.instrument.close.assert_called_once()
        self.manager.close.assert_called_once()

    def test_mdo_screenshot_read_failure_restores_format(self):
        self.responses["*IDN?"] = "TEKTRONIX,MDO3054,B000000,FV:1.0"
        self.instrument.read_raw.side_effect = scope_commands.pyvisa.errors.VisaIOError(-1073807339)
        with self.assertRaises(ScopeConnectionError):
            scope_commands.get_screenshot("192.0.2.1", str(self.path))
        self.instrument.write.assert_called_with("SAVE:IMAGe:FILEFormat BMP")
        self.instrument.close.assert_called_once()
        self.manager.close.assert_called_once()
        self.assertFalse(self.path.exists())

    def test_screenshot_stops_if_opc_is_not_confirmed(self):
        for model in ("MDO3054", "MSO44"):
            with self.subTest(model=model):
                self.instrument.read_raw.reset_mock()
                self.responses["*IDN?"] = f"TEKTRONIX,{model},B000000,FV:1.0"
                self.responses["*OPC?"] = "0"
                with self.assertRaises(ScopeCommandError):
                    scope_commands.get_screenshot("192.0.2.1", str(self.path))
                self.instrument.read_raw.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_unknown_idn_does_not_delete_remote_files(self):
        self.responses["*IDN?"] = "invalid"
        with self.assertRaises(ScopeCommandError):
            scope_commands.get_screenshot("192.0.2.1", str(self.path))
        self.instrument.write.assert_not_called()
        self.instrument.close.assert_called_once()
        self.manager.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
