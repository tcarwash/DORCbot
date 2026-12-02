import unittest
import sys
from unittest.mock import AsyncMock, Mock, patch

sys.path.append("./dorcbot")
import dorcbot.dorcbot as dorcbot


class testSpots(unittest.TestCase):
    def setUp(self):
        dorcbot._data_cache.clear()

    @patch("dorcbot.dorcbot.requests.get")
    def test_spots(self, mock_get):
        payload = dorcbot.Payload()
        resp = {"spots": [
            {"dxcall": "AF7SO", "freq": "14.074", "mode": "FT8",
             "spotter": "AG7SU", "time": "Wed, 09 Jun 2021 01:25:21 GMT"}
        ]}
        mock_get.return_value.json.return_value = resp
        with patch.object(dorcbot, "DORC_CALLSIGNS", ["AG7SU"]):
            spots = dorcbot.get_spots(payload).content

        self.assertRegex(spots, "^Recent spots.+\n\nCall.+\n.+\nAF7SO.+GMT$")

    @patch("dorcbot.dorcbot.cached_json")
    def test_spots_batch_boundaries(self, lookup):
        for count in (30, 31, 60, 61):
            with self.subTest(count=count), patch.object(dorcbot, "DORC_CALLSIGNS", ["K0AAA"]):
                lookup.reset_mock()
                lookup.return_value = {"spots": []}
                calls = [f"K{i}AAA" for i in range(count)]
                dorcbot.get_spots(dorcbot.Payload(), member_callsigns=calls + ["k0aaa"])
                batches = [c.args[2]["calls"].split(",") for c in lookup.call_args_list]
                self.assertEqual(len(batches), (count + 29) // 30)
                self.assertTrue(all(len(batch) <= 30 for batch in batches))
                self.assertEqual(sorted(sum(batches, [])), sorted(calls))

    @patch("dorcbot.dorcbot.cached_json")
    def test_spots_merge_and_sort(self, lookup):
        old = {"dxcall": "OLD", "time": "Wed, 09 Jun 2021 01:25:21 GMT"}
        new = {"dxcall": "NEW", "time": "Thu, 10 Jun 2021 01:25:21 GMT"}
        lookup.side_effect = [{"spots": [old]}, {"spots": [new, old]}]
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), member_callsigns=[f"K{i}AAA" for i in range(31)])
        self.assertLess(result.content.index("NEW"), result.content.index("OLD"))
        self.assertEqual(result.content.count("OLD"), 1)

    @patch("dorcbot.dorcbot.cached_json")
    def test_spots_partial_failure(self, lookup):
        lookup.side_effect = [dorcbot.requests.Timeout(), {"spots": [{"dxcall": "AG7SU"}]}]
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), member_callsigns=[f"K{i}AAA" for i in range(31)])
        self.assertIn("AG7SU", result.content)
        self.assertIn("incomplete", result.content)

    @patch("dorcbot.dorcbot.cached_json", side_effect=dorcbot.requests.Timeout())
    def test_spots_all_failed(self, lookup):
        with patch.object(dorcbot, "DORC_CALLSIGNS", ["AG7SU"]):
            result = dorcbot.get_spots(dorcbot.Payload())
        self.assertIn("lookup failed", result.embed.description)


class TestLookupInteractions(unittest.IsolatedAsyncioTestCase):
    def interaction(self, acknowledged=False):
        interaction = Mock()
        interaction.created_at = dorcbot.discord.utils.utcnow()
        interaction.response.is_done.return_value = acknowledged
        interaction.response.defer = AsyncMock()
        interaction.response.send_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        return interaction

    def not_found(self, code):
        response = Mock(status=404, reason="Not Found")
        return dorcbot.discord.NotFound(response, {"code": code, "message": "Not found"})

    async def test_defers_before_lookup(self):
        interaction = self.interaction()

        def lookup(payload, query):
            interaction.response.defer.assert_awaited_once_with(thinking=True)
            payload.content = "solar data"
            return payload

        await dorcbot.send_command_result(interaction, lookup)
        interaction.edit_original_response.assert_awaited_once_with(content="```solar data```")
        interaction.response.send_message.assert_not_awaited()

    async def test_already_deferred(self):
        interaction = self.interaction(acknowledged=True)
        lookup = Mock(return_value=dorcbot.Payload(content="spots"))
        await dorcbot.send_command_result(interaction, lookup)
        interaction.response.defer.assert_not_awaited()
        interaction.edit_original_response.assert_awaited_once()

    async def test_expired_acknowledgement_skips_lookup(self):
        interaction = self.interaction()
        interaction.response.defer.side_effect = self.not_found(10062)
        lookup = Mock()
        await dorcbot.send_command_result(interaction, lookup)
        lookup.assert_not_called()
        interaction.edit_original_response.assert_not_awaited()
        interaction.response.send_message.assert_not_awaited()

    async def test_failed_lookup_edits_deferred_response(self):
        interaction = self.interaction()
        lookup = Mock(side_effect=RuntimeError("test error"))
        lookup.__name__ = "lookup"
        await dorcbot.send_command_result(interaction, lookup)
        interaction.edit_original_response.assert_awaited_once_with(
            content="That lookup failed. Please try again in a moment.", embeds=[])
        interaction.response.send_message.assert_not_awaited()

    async def test_expired_edit_does_not_retry(self):
        interaction = self.interaction()
        interaction.edit_original_response.side_effect = self.not_found(10015)
        lookup = Mock(return_value=dorcbot.Payload(content="solar"))
        await dorcbot.send_command_result(interaction, lookup)
        interaction.edit_original_response.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()


class testSolar(unittest.TestCase):
    def setUp(self):
        dorcbot._data_cache.clear()

    @patch("dorcbot.dorcbot.requests.get")
    def test_solar(self, mock_get):
        payload = dorcbot.Payload()
        mock_get.side_effect = [
            Mock(json=Mock(return_value=[{"time_tag": "2026-10-22", "flux": 75}])),
            Mock(json=Mock(return_value=[["time_tag", "Kp"], ["2026-10-22", "0.9"]])),
        ]
        solar = dorcbot.get_solar(payload).content

        self.assertIn("Current solar data", solar)
        self.assertIn("Solar radio flux (10.7 cm)", solar)
        self.assertIn("75", solar)
        self.assertIn("Planetary K index", solar)
        self.assertIn("0.9", solar)


class testDXCC(unittest.TestCase):
    def setUp(self):
        dorcbot._data_cache.clear()

    @patch("dorcbot.dorcbot.requests.get")
    def test_dxcc_func(self, mock_get):

        mock_get.return_value.json.return_value = {
            "entity": {"adif": 291, "name": "United States", "continent": "NA"}
        }
        dxcc = dorcbot.dxcc("ag7su")

        self.assertEqual(dxcc["dxcc"], 291)

    @patch("dorcbot.dorcbot.requests.get")
    def test_dxcc(self, mock_get):
        payload = dorcbot.Payload()
        mock_get.return_value.json.return_value = {
            "entity": {"adif": 291, "name": "United States", "continent": "NA"}
        }
        dxcc = dorcbot.get_dxcc(payload, "ag7su").content

        self.assertRegex(dxcc, "^DXCC.+")


class testCalldata(unittest.TestCase):
    @patch("dorcbot.dorcbot.requests.get")
    def test_calldata_func(self, mock_get):
        response = mock_get.return_value
        response.status_code = 200
        response.json.return_value = {
            "callsign": "AG7SU", "aliases": "", "name": "Test Operator",
            "nick": "Test", "country": "United States",
            "region": {"usState": "Oregon"}, "location": {"grid": "CN85"},
        }
        with patch.object(dorcbot, "HAMQTH_CALLSIGN", "AG7SU"), \
             patch.object(dorcbot, "HAMQTH_PASSWORD", "secret"), \
             patch.object(dorcbot, "hamqth_token", return_value="token"):
            calldata = dorcbot.calldata("ag7su")

        self.assertEqual(calldata["call"], "AG7SU")

    @patch("dorcbot.dorcbot.requests.get")
    def test_calldata(self, mock_get):
        payload = dorcbot.Payload()
        response = mock_get.return_value
        response.status_code = 200
        response.json.return_value = {
            "callsign": "AG7SU", "name": "Test Operator",
            "country": "United States", "location": {"grid": "CN85"},
        }
        with patch.object(dorcbot, "HAMQTH_CALLSIGN", "AG7SU"), \
             patch.object(dorcbot, "HAMQTH_PASSWORD", "secret"), \
             patch.object(dorcbot, "hamqth_token", return_value="token"):
            calldata = dorcbot.get_calldata(payload, "ag7su").content

        self.assertRegex(calldata, "^Data.+")


class testOtherCommands(unittest.TestCase):
    def test_help(self):
        payload = dorcbot.Payload()
        mock_cmdmap = patch.object(
            dorcbot,
            "commandmap",
            {
                "!spots": [
                    dorcbot.get_spots,
                    "Get the 3 most recent spots of DORC members",
                ]
            },
        )
        with mock_cmdmap:
            out = dorcbot.get_help(payload, "").content

        self.assertRegex(out, r".*/spots.*")


if __name__ == "__main__":
    unittest.main()
