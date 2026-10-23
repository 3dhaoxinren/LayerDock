import math
import unittest

from marsdesk.printer_controls import capabilities, history, rename_device, set_timelapse, telemetry
from marsdesk.sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError


class Client:
    connected = True

    def __init__(self, version="V3.0.0", camera=1):
        self.info = PrinterInfo("192.168.20.21", "device", "board", version,
            {"CameraStatus": camera, "Capabilities": ["VIDEO_STREAM", "PRINT_CONTROL"]}, {})
        self.calls = []
        self.reply = None
        self.ids = [f"task-{n}" for n in range(35)]

    def send_command(self, command, data, timeout):
        self.calls.append((command, data))
        body = {"Ack": 0}
        if command == 320:
            body["HistoryData"] = self.ids
        if command == 321:
            body["HistoryDetailList"] = [{"TaskId": i, "TaskName": "/local/中文.goo",
                "BeginTime": 1792481035, "EndTime": 1792491323, "TaskStatus": 1,
                "AlreadyPrintLayer": 1222, "ErrorStatusReason": 0,
                "TimeLapseVideoStatus": 4, "Thumbnail": "http://unsafe/private",
                "SliceInformation": {"total_layer_numbers": 1222, "volume": 10.5}}
                for i in reversed(data["Id"])]
        response = {"Data": {"Cmd": command, "MainboardID": "board", "Data": body}}
        return self.reply(command, response) if self.reply else response


class PrinterControlsTests(unittest.TestCase):
    def test_capability_guards(self):
        self.assertFalse(any(capabilities(Client("V1.0.0").info).values()))
        self.assertFalse(capabilities(Client(camera=0).info)["timelapse"])
        self.assertTrue(capabilities(Client(camera=0).info)["history"])
        client = Client(); client.info.attributes["Capabilities"] = []
        self.assertFalse(capabilities(client.info)["camera"])
        with self.assertRaises(SDCPUnsupportedError): set_timelapse(client, True)
        self.assertFalse(client.calls)

    def test_valid_rename_and_toggle_payloads(self):
        client = Client()
        self.assertEqual(rename_device(client, "  新机器  "), "新机器")
        self.assertIs(set_timelapse(client, False), False)
        self.assertEqual(client.calls, [(192, {"Name": "新机器"}), (387, {"Enable": 0})])

    def test_invalid_names_and_toggle_types_never_send(self):
        client = Client()
        for name in [None, "", " \t", "a\n", "a\x00b", "a" * 33, "🐟" * 17, "a\u202eb"]:
            with self.subTest(name=name), self.assertRaises(SDCPError): rename_device(client, name)
        for value in [0, 1, "false", None]:
            with self.subTest(value=value), self.assertRaises(SDCPError): set_timelapse(client, value)
        self.assertFalse(client.calls)

    def test_wrong_or_ambiguous_ack_never_succeeds(self):
        for ack in [None, False, True, 1, "1", 0.0]:
            client = Client()
            def reply(command, response):
                response["Data"]["Data"]["Ack"] = ack
                return response
            client.reply = reply
            with self.subTest(ack=ack), self.assertRaises(SDCPError): rename_device(client, "new")
            self.assertEqual(len(client.calls), 1)

    def test_wrong_command_or_board_rejected(self):
        for field, value in [("Cmd", 0), ("Cmd", True), ("MainboardID", "other")]:
            client = Client()
            def reply(command, response):
                response["Data"][field] = value
                return response
            client.reply = reply
            with self.subTest(field=field), self.assertRaises(SDCPError): set_timelapse(client, True)

    def test_disconnected_or_v1_never_send(self):
        for client in [Client("V1.0.0"), Client()]:
            client.connected = False
            with self.assertRaises(SDCPError): history(client)
            self.assertFalse(client.calls)

    def test_history_batches_order_plain_fields_and_limit(self):
        client = Client()
        rows = history(client, 23)
        self.assertEqual([row["id"] for row in rows], client.ids[:23])
        self.assertEqual([len(data["Id"]) for command, data in client.calls if command == 321], [10, 10, 3])
        self.assertEqual(rows[0]["name"], "中文.goo")
        self.assertEqual(rows[0]["status_label"], "已完成")
        self.assertEqual(rows[0]["timelapse_label"], "生成失败")
        self.assertNotIn("Thumbnail", rows[0])
        self.assertNotIn("SliceInformation", rows[0])
        self.assertEqual({cmd for cmd, _ in client.calls}, {320, 321})

    def test_history_bad_limit_or_ids(self):
        for limit in [True, 0, 101, 1.5]:
            with self.subTest(limit=limit), self.assertRaises(SDCPError): history(Client(), limit)
        for ids in [["bad\n"], [None], {}, ["task"] * 10001]:
            client = Client(); client.ids = ids
            with self.subTest(ids=str(ids)[:40]), self.assertRaises(SDCPError): history(client)
            self.assertEqual(len(client.calls), 1)

    def test_history_rejects_unrequested_and_duplicate_detail(self):
        for task_id in ["other", "task-0"]:
            client = Client()
            def reply(command, response):
                if command == 321:
                    response["Data"]["Data"]["HistoryDetailList"][0]["TaskId"] = task_id
                return response
            client.reply = reply
            with self.subTest(task_id=task_id), self.assertRaises(SDCPError): history(client, 2)

    def test_sensor_values_are_declared_finite_and_bounded(self):
        client = Client(); client.info.attributes.update(ReleaseFilmMax=60000,
            RemainingMemory=4600233984, DevicesStatus={"TankStatus": 0, "LCDStatus": 1, "Unknown": 1})
        sensors = telemetry(client.info, {"TempOfUVLED": 30.5, "TempOfTank": math.nan,
            "HeatStatus": False, "ReleaseFilm": 14338})
        self.assertEqual(sensors["uv_temperature"], 30.5)
        self.assertNotIn("tank_temperature", sensors)
        self.assertNotIn("heat_status", sensors)
        self.assertEqual(sensors["devices"], {"TankStatus": 0, "LCDStatus": 1})


if __name__ == "__main__":
    unittest.main()
