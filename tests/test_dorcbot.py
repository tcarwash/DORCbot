import unittest
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.append("./dorcbot")
import dorcbot.dorcbot as dorcbot


class CacheTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = patch.object(dorcbot, "_data_cache", dorcbot.DataCache(Path(directory.name) / "cache.sqlite3"))
        patcher.start()
        self.addCleanup(patcher.stop)


def recent(minutes=0):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


class testSpots(CacheTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(dorcbot.reporter, "enabled", False)
        patcher.start()
        self.addCleanup(patcher.stop)


    @patch("dorcbot.dorcbot.requests.get")
    def test_spots(self, mock_get):
        payload = dorcbot.Payload()
        resp = {"spots": [
            {"dxcall": "AF7SO", "freq": "14.074", "mode": "FT8",
             "spotter": "AG7SU", "time": recent(5)}
        ]}
        mock_get.return_value.json.return_value = resp
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            spots = dorcbot.get_spots(payload, "5", {"AF7SO": "Member AF7SO"}).content

        self.assertIn("Member AF7SO", spots)
        self.assertIn("last 5h", spots)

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
        old = {"dxcall": "K0AAA", "time": recent(90), "freq": "14074"}
        new = {"dxcall": "K9AAA", "time": recent(10), "freq": "7074"}
        duplicate = {"dxcall": "K0AAA/P", "time": recent(120), "freq": "9999"}
        outside = {"dxcall": "K1AAA", "time": recent(301)}
        lookup.side_effect = [{"spots": [old, duplicate, outside]}, {"spots": [new]}]
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "5", {f"K{i}AAA": f"Member{i}" for i in range(31)})
        self.assertLess(result.content.index("Member9"), result.content.index("Member0"))
        self.assertEqual(result.content.count("Member0"), 1)
        self.assertNotIn("9999", result.content)
        self.assertNotIn("K1AAA", result.content)

    @patch("dorcbot.dorcbot.cached_json")
    def test_full_batch_requeries_missing(self, lookup):
        lookup.side_effect = [{"spots": [{"dxcall": "K0AAA", "time": recent(1)}] * 200},
                              {"spots": [{"dxcall": "K1AAA", "time": recent(20)}]}]
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "5", {"K0AAA": "One", "K1AAA": "Two"})
        self.assertIn("Two", result.content)
        self.assertEqual(lookup.call_args_list[1].args[2]["calls"], "K1AAA")

    @patch("dorcbot.dorcbot.cached_json")
    def test_spots_pages(self, lookup):
        def fetch(key, url, params, **kwargs):
            return {"spots": [{"dxcall": call, "time": recent(1)} for call in params["calls"].split(",")]}
        lookup.side_effect = fetch
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "5", {f"K{i}AAA": "Long member name " + str(i) for i in range(61)})
        self.assertTrue(result.pages)
        all_pages = [result.content, *result.pages]
        self.assertTrue(all(len(page) <= 1850 for page in all_pages))
        self.assertEqual(sum(page.count("Long member name") for page in all_pages), 61)

    @patch("dorcbot.dorcbot.cached_json")
    def test_spots_partial_failure(self, lookup):
        lookup.side_effect = [dorcbot.requests.Timeout(), {"spots": [{"dxcall": "K9AAA", "time": recent(1)}]}]
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), member_callsigns=[f"K{i}AAA" for i in range(31)])
        self.assertIn("K9AAA", result.content)
        self.assertIn("incomplete", " ".join(result.pages))

    @patch("dorcbot.dorcbot.cached_json")
    def test_pskr_merges_newest_and_survives_hamqth_failure(self, lookup):
        lookup.return_value = {"spots": [{"dxcall": "AG7SU", "time": recent(20), "freq": "7000"}]}
        report = {"dxcall": "AG7SU", "time": recent(5), "freq": "14075.528",
                  "mode": "FT8", "spotter": "W1AW", "source": "PSKR", "snr": -14}
        with patch.object(dorcbot.reporter, "enabled", True), \
             patch.object(dorcbot.reporter, "latest", return_value=[report]), \
             patch.object(dorcbot.reporter, "status", return_value=None), \
             patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "5", {"AG7SU": "Member"})
            self.assertIn("PSKR", result.content)
            self.assertIn("-14", result.content)
            self.assertNotIn("7000", result.content)
            lookup.side_effect = dorcbot.requests.Timeout()
            fallback = dorcbot.get_spots(dorcbot.Payload(), "5", {"AG7SU": "Member"})
            self.assertIn("PSKR", fallback.content)
            self.assertIn("incomplete", " ".join(fallback.pages))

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


class testSolar(CacheTestCase):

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


class testDXCC(CacheTestCase):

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


class testCalldata(CacheTestCase):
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
