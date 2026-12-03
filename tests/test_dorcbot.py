import unittest
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from dorcbot.hamqth_spots import HamQTHSpotStore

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


class HamQTHCacheTestCase(CacheTestCase):
    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = patch.object(dorcbot, "hamqth_spots",
                               HamQTHSpotStore(Path(self.directory.name) / "spots.sqlite3"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def response(self, spots):
        return Mock(json=Mock(return_value={"spots": spots}),
                    raise_for_status=Mock())


class TestHamQTHBackground(HamQTHCacheTestCase):
    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_batch_boundaries_and_dedup(self, fetch):
        fetch.return_value = self.response([])
        for count in (30, 31, 60, 61):
            with self.subTest(count=count):
                fetch.reset_mock()
                calls = [f"K{i}AAA" for i in range(count)]
                dorcbot.fetch_hamqth_spots(calls + [calls[0]])
                batches = [c.args[1]["calls"].split(",") for c in fetch.call_args_list]
                self.assertEqual(len(batches), (count + 29) // 30)
                self.assertTrue(all(len(batch) <= 30 for batch in batches))
                self.assertEqual(sorted(sum(batches, [])), sorted(calls))

    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_latest_persists_and_out_of_order(self, fetch):
        spot = {"dxcall": "AG7SU", "time": recent(4), "freq": "7074"}
        older = {"dxcall": "AG7SU/P", "time": recent(90), "freq": "9999"}
        fetch.return_value = self.response([spot, older])
        dorcbot.fetch_hamqth_spots(["AG7SU"])
        fetch.return_value = self.response([older])
        dorcbot.fetch_hamqth_spots(["AG7SU"])
        restarted = HamQTHSpotStore(dorcbot.hamqth_spots.path)
        rows = restarted.latest(["AG7SU"], time.time() - 3600)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1]["freq"], "7074")

    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_full_batch_requeries_missing(self, fetch):
        first = {"dxcall": "K0AAA", "time": recent(1)}
        second = {"dxcall": "K1AAA", "time": recent(20)}
        fetch.side_effect = [self.response([first] * 200),
                             self.response([second])]
        dorcbot.fetch_hamqth_spots(["K0AAA", "K1AAA"])
        self.assertEqual(fetch.call_args_list[1].args[1]["calls"], "K1AAA")
        self.assertEqual(len(dorcbot.hamqth_spots.latest(
            {"K0AAA", "K1AAA"}, time.time() - 3600)), 2)

    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_failed_batch_does_not_clear_existing_spots(self, fetch):
        fetch.return_value = self.response([
            {"dxcall": "K9AAA", "time": recent(3)}])
        dorcbot.fetch_hamqth_spots(["K9AAA"])
        fetch.side_effect = dorcbot.requests.Timeout()
        dorcbot.fetch_hamqth_spots(["K9AAA"])
        self.assertIn("failed", dorcbot.hamqth_spots.status())
        self.assertEqual(len(dorcbot.hamqth_spots.latest(
            ["K9AAA"], time.time() - 3600)), 1)

    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_saturated_batches_are_bounded(self, fetch):
        # An upstream feed dominated by other stations must not run forever.
        fetch.return_value = self.response([
            {"dxcall": "N0ZZZ", "time": recent(1)}] * 200)
        dorcbot.fetch_hamqth_spots([f"K{i}AAA" for i in range(30)])
        self.assertEqual(fetch.call_count, 6)
        self.assertIn("full batch", dorcbot.hamqth_spots.status())

    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_partial_failure_warns_but_keeps_success(self, fetch):
        fetch.side_effect = [dorcbot.requests.Timeout(),
                             self.response([{"dxcall": "K9AAA", "time": recent(1)}])]
        dorcbot.fetch_hamqth_spots([f"K{i}AAA" for i in range(31)])
        self.assertIn("failed", dorcbot.hamqth_spots.status())
        self.assertEqual(len(dorcbot.hamqth_spots.latest(
            ["K9AAA"], time.time() - 3600)), 1)

    @patch("dorcbot.dorcbot.fetch_spots_http")
    def test_old_spots_are_pruned_and_future_rejected(self, fetch):
        fetch.return_value = self.response([
            {"dxcall": "AG7SU", "time": recent(25 * 60)},
            {"dxcall": "AG7SU", "time": (
                datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}])
        dorcbot.fetch_hamqth_spots(["AG7SU"])
        self.assertEqual(dorcbot.hamqth_spots.latest(
            ["AG7SU"], time.time() - 86400), [])


class TestHamQTHWatcher(unittest.IsolatedAsyncioTestCase):
    async def test_new_callsigns_trigger_immediate_background_fetch(self):
        fake_client = Mock()
        fake_client.wait_until_ready = AsyncMock()
        fake_client.is_closed.side_effect = [False, False, True]
        watched = {"AG7SU"}
        collected = []

        def fetch(due):
            collected.append(due)
            if len(collected) == 1:
                watched.add("N7ABC")
                dorcbot.hamqth_watch_changed.set()
            return 1, 0

        async def inline_thread(function, *args):
            return function(*args)

        async def skip_sleep(awaitable, timeout):
            # No wall-clock sleeps or live API requests during the test.
            awaitable.close()
            raise dorcbot.asyncio.TimeoutError()

        with patch.object(dorcbot, "client", fake_client), \
             patch.object(dorcbot, "hamqth_watched_calls", watched), \
             patch.object(dorcbot, "fetch_hamqth_spots", side_effect=fetch), \
             patch.object(dorcbot.asyncio, "to_thread", new=inline_thread), \
             patch.object(dorcbot.asyncio, "wait_for", new=skip_sleep):
            await dorcbot.hamqth_spot_watch()
        self.assertEqual(collected, [["AG7SU"], ["N7ABC"]])
        dorcbot.hamqth_watch_changed.clear()


class testSpots(HamQTHCacheTestCase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(dorcbot.reporter, "enabled", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def store(self, call, minutes=5, **fields):
        spot = {"dxcall": call, "time": recent(minutes), **fields}
        stamp = dorcbot.spot_timestamp(spot).timestamp()
        dorcbot.hamqth_spots.save([(call.split("/")[0], stamp, spot)], 1, 0)

    @patch("dorcbot.dorcbot.requests.get", side_effect=AssertionError("Unexpected network request"))
    @patch("dorcbot.dorcbot.cached_json", side_effect=AssertionError("Unexpected cache request"))
    @patch("dorcbot.dorcbot.fetch_spots_http", side_effect=AssertionError("Unexpected HamQTH request"))
    def test_spots_is_offline(self, http, cache, requests_get):
        self.store("AF7SO", freq="14.074", mode="FT8", spotter="AG7SU")
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            response = dorcbot.get_spots(dorcbot.Payload(), "5",
                                        {"AF7SO": "Member AF7SO"})
        self.assertIn("Member AF7SO", response.content)
        self.assertIn("last 5h", response.content)
        self.assertEqual(response.pages, [])
        http.assert_not_called()
        cache.assert_not_called()
        requests_get.assert_not_called()

    def test_spots_latest_and_sort_and_window(self):
        self.store("K0AAA", minutes=90, freq="14074")
        self.store("K9AAA", minutes=10, freq="7074")
        self.store("K1AAA", minutes=24 * 60 + 1)
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "5", {
                "K0AAA": "Member0", "K9AAA": "Member9", "K1AAA": "Member1"})
        self.assertLess(result.content.index("Member9"), result.content.index("Member0"))
        self.assertNotIn("Member1", result.content)

    def test_spots_pages(self):
        names = {f"K{i}AAA": "Long member name " + str(i) for i in range(61)}
        reports = [(call, dorcbot.spot_timestamp(
            {"time": recent(1)}).timestamp(),
            {"dxcall": call, "time": recent(1)}) for call in names]
        dorcbot.hamqth_spots.save(reports, 3, 0)
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "5", names)
        self.assertTrue(result.pages)
        all_pages = [result.content, *result.pages]
        self.assertTrue(all(len(page.encode("utf-16-le")) // 2 <= 1850
                            for page in all_pages))
        self.assertEqual(sum(page.count("Long member name") for page in all_pages), 61)

    def test_pskr_merges_newest_despite_hamqth_failure(self):
        self.store("AG7SU", minutes=20, freq="7000")
        dorcbot.hamqth_spots.save([], 0, 1)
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
        self.assertIn("failed", " ".join([result.content, *result.pages]))

    def test_pskr_credit_stays_in_single_spots_reply(self):
        self.store("AG7SU")
        with patch.object(dorcbot.reporter, "enabled", True), \
             patch.object(dorcbot.reporter, "latest", return_value=[]), \
             patch.object(dorcbot.reporter, "status", return_value=None), \
             patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "1",
                                      {"AG7SU": "Tyler AG7SU"})
        self.assertIn(dorcbot.PSKR_CREDIT, result.content)
        self.assertIn("Tyler AG7SU", result.content)
        self.assertEqual(result.pages, [])

    def test_pskr_credit_on_last_page_without_extra_followup(self):
        names = {f"K{i}AAA": "Long member name " + str(i) for i in range(61)}
        reports = [(call, dorcbot.spot_timestamp(
            {"time": recent(1)}).timestamp(),
            {"dxcall": call, "time": recent(1)}) for call in names]
        dorcbot.hamqth_spots.save(reports, 3, 0)
        with patch.object(dorcbot.reporter, "enabled", True), \
             patch.object(dorcbot.reporter, "latest", return_value=[]), \
             patch.object(dorcbot.reporter, "status", return_value=None), \
             patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "1", names)
        all_pages = [result.content, *result.pages]
        self.assertGreater(len(all_pages), 1)
        self.assertEqual(sum(dorcbot.PSKR_CREDIT in page for page in all_pages), 1)
        self.assertTrue(all(len(page.encode("utf-16-le")) // 2 <= 1850
                            for page in all_pages))

    def test_alternate_callsign_spot_uses_member_display_name(self):
        self.store("N7ABC", minutes=3)
        names = {"AG7SU": "Tyler AG7SU/N7ABC", "N7ABC": "Tyler AG7SU/N7ABC"}
        with patch.object(dorcbot, "DORC_CALLSIGNS", []):
            result = dorcbot.get_spots(dorcbot.Payload(), "1", names)
        self.assertIn("N7ABC", result.content)
        self.assertIn("Tyler AG7SU/N7ABC", result.content)
        self.assertEqual(result.pages, [])

    def test_spots_uses_cache_after_collector_restart(self):
        self.store("AG7SU", minutes=6, mode="CW", freq="7020")
        reopened = HamQTHSpotStore(dorcbot.hamqth_spots.path)
        with patch.object(dorcbot, "hamqth_spots", reopened), \
             patch.object(dorcbot, "DORC_CALLSIGNS", ["AG7SU"]):
            result = dorcbot.get_spots(dorcbot.Payload(), "1")
        self.assertIn("CW", result.content)
        self.assertIn("7020", result.content)

    def test_spots_before_initial_background_refresh(self):
        with patch.object(dorcbot, "DORC_CALLSIGNS", ["AG7SU"]):
            result = dorcbot.get_spots(dorcbot.Payload())
        self.assertIn("warming up", result.content)
        self.assertIn("No recent spots", result.content)


class TestNicknameCallsigns(unittest.TestCase):
    def test_supported_nickname_formats(self):
        examples = {
            "Tyler AG7SU": ["AG7SU"],
            "Tyler-AG7SU": ["AG7SU"],
            "Tyler::AG7SU": ["AG7SU"],
            "Tyler~!@#$%^&*AG7SU": ["AG7SU"],
            "Tyler__AG7SU": ["AG7SU"],
            "Tyler[AG7SU]": ["AG7SU"],
            "Tyler📻AG7SU": ["AG7SU"],
            "Tyler••AG7SU": ["AG7SU"],
            "Tyler... AG7SU": ["AG7SU"],
            "Tyler AG7SU/N7ABC": ["AG7SU", "N7ABC"],
            "Tyler::AG7SU/N7ABC": ["AG7SU", "N7ABC"],
            "Tyler-AG7SU/N7ABC": ["AG7SU", "N7ABC"],
            "Mary-Jane AG7SU/N7ABC": ["AG7SU", "N7ABC"],
            "Tyler ag7su/n7abc": ["AG7SU", "N7ABC"],
            "AG7SU": ["AG7SU"],
            "AG7SU/N7ABC": ["AG7SU", "N7ABC"],
            "Tyler AG7SU/AG7SU": ["AG7SU"],
            "Tyler AG7SU/P": ["AG7SU"],
            "Tyler": [],
            "Tyler CALLSIGN/ALT_CALLSIGN": [],
            "Tyler AG7SUgarbage": [],
            "Tyler 12345": [],
        }
        for display_name, expected in examples.items():
            with self.subTest(display_name=display_name):
                user = Mock(display_name=display_name)
                self.assertEqual(dorcbot.nickname_callsigns(user), expected)
                self.assertEqual(dorcbot.nickname_callsign(user),
                                 expected[0] if expected else None)


class TestMemberCallsigns(unittest.IsolatedAsyncioTestCase):
    async def test_aliases_populate_spots_and_watch_list(self):
        members = [
            Mock(id=1, bot=False, display_name="Tyler-AG7SU/N7ABC"),
            Mock(id=2, bot=False, display_name="Alice K7XYZ"),
            Mock(id=3, bot=True, display_name="Bot N0BOT"),
        ]
        async def fetch_members():
            for member in members:
                yield member
        guild = Mock(id=123, fetch_members=Mock(side_effect=lambda limit: fetch_members()))
        with patch.object(dorcbot.callsign_store, "list_for_guild", return_value={}):
            names = await dorcbot.collect_member_callsigns(guild)
        self.assertEqual(names, {"AG7SU": "Tyler-AG7SU/N7ABC",
                                 "N7ABC": "Tyler-AG7SU/N7ABC",
                                 "K7XYZ": "Alice K7XYZ"})

    async def test_registration_overrides_nickname_aliases(self):
        async def fetch_members():
            yield Mock(id=1, bot=False, display_name="Tyler AG7SU/N7ABC")
        guild = Mock(id=123, fetch_members=Mock(side_effect=lambda limit: fetch_members()))
        with patch.object(dorcbot.callsign_store, "list_for_guild",
                          return_value={1: "W7XYZ"}):
            names = await dorcbot.collect_member_callsigns(guild)
        self.assertEqual(names, {"W7XYZ": "Tyler AG7SU/N7ABC"})


class TestReceptionRoster(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        dorcbot.reception_roster_changed.clear()

    def tearDown(self):
        dorcbot.reception_roster_changed.clear()

    async def test_refresh_merges_guild_calls_and_preserves_on_failure(self):
        first, second = Mock(id=1), Mock(id=2)
        fake_client = Mock(guilds=[first, second])
        fake_client.get_guild.side_effect = lambda gid: first if gid == 1 else second
        with patch.object(dorcbot, "client", fake_client), \
             patch.object(dorcbot, "DORC_CALLSIGNS", ["W1AW"]), \
             patch.object(dorcbot, "collect_member_callsigns",
                          new_callable=AsyncMock) as collect, \
             patch.object(dorcbot.reporter, "set_calls") as watch:
            collect.side_effect = [{"AG7SU": "Tyler"}, RuntimeError("Discord offline")]
            state = await dorcbot.refresh_reception_roster({2: {"N7ABC": "Alice"}})
            self.assertEqual(state, {1: {"AG7SU": "Tyler"}, 2: {"N7ABC": "Alice"}})
            watch.assert_called_once_with({"W1AW", "AG7SU", "N7ABC"})
            self.assertEqual(dorcbot.guild_roster_errors, {2})
            self.assertEqual(dorcbot.guild_calls_snapshot[2], {"N7ABC": "Alice"})

    async def test_member_events_prompt_refresh(self):
        before = Mock(display_name="Tyler AG7SU")
        after = Mock(display_name="Tyler :: AG7SU")
        await dorcbot.on_member_update(before, before)
        self.assertFalse(dorcbot.reception_roster_changed.is_set())
        await dorcbot.on_member_update(before, after)
        self.assertTrue(dorcbot.reception_roster_changed.is_set())
        for handler in (dorcbot.on_member_join, dorcbot.on_member_remove,
                        dorcbot.on_guild_join, dorcbot.on_guild_remove):
            dorcbot.reception_roster_changed.clear()
            await handler(Mock())
            self.assertTrue(dorcbot.reception_roster_changed.is_set())

    async def test_spots_uses_cached_roster_without_member_fetch(self):
        interaction = Mock(guild=Mock(id=42), guild_id=42)
        calls = {"AG7SU": "Tyler", "N7ABC": "Alice"}
        with patch.object(dorcbot, "guild_calls_snapshot", {42: calls}), \
             patch.object(dorcbot, "acknowledge_lookup",
                          new_callable=AsyncMock, return_value=True), \
             patch.object(dorcbot, "collect_member_callsigns",
                          new_callable=AsyncMock) as collect, \
             patch.object(dorcbot, "send_command_result",
                          new_callable=AsyncMock) as send:
            await dorcbot.slash_spots.callback(interaction)
            collect.assert_not_awaited()
            send.assert_awaited_once_with(
                interaction, dorcbot.get_spots, "1", calls)

    async def test_spots_before_roster_loaded_requests_refresh(self):
        interaction = Mock(guild=Mock(id=42), guild_id=42)
        with patch.object(dorcbot, "guild_calls_snapshot", {}), \
             patch.object(dorcbot, "acknowledge_lookup",
                          new_callable=AsyncMock, return_value=True), \
             patch.object(dorcbot, "edit_lookup_response",
                          new_callable=AsyncMock) as edit, \
             patch.object(dorcbot, "send_command_result",
                          new_callable=AsyncMock) as send:
            await dorcbot.slash_spots.callback(interaction)
            self.assertTrue(dorcbot.reception_roster_changed.is_set())
            edit.assert_awaited_once()
            send.assert_not_awaited()

    async def test_spots_explains_roster_fetch_failure(self):
        interaction = Mock(guild=Mock(id=42), guild_id=42)
        with patch.object(dorcbot, "guild_calls_snapshot", {}), \
             patch.object(dorcbot, "guild_roster_errors", {42}), \
             patch.object(dorcbot, "acknowledge_lookup",
                          new_callable=AsyncMock, return_value=True), \
             patch.object(dorcbot, "edit_lookup_response",
                          new_callable=AsyncMock) as edit:
            await dorcbot.slash_spots.callback(interaction)
            self.assertIn("Guild Members intent",
                          edit.await_args.kwargs["content"])

    async def test_registered_callsign_updates_prompt_refresh(self):
        interaction = Mock(guild_id=1, user=Mock(id=2))
        interaction.response.send_message = AsyncMock()
        with patch.object(dorcbot.callsign_store, "set") as save, \
             patch.object(dorcbot.callsign_store, "remove", return_value=True) as remove:
            await dorcbot.callsign_set.callback(interaction, "ag7su")
            save.assert_called_once_with(1, 2, "AG7SU")
            self.assertTrue(dorcbot.reception_roster_changed.is_set())
            dorcbot.reception_roster_changed.clear()
            await dorcbot.callsign_clear.callback(interaction)
            remove.assert_called_once_with(1, 2)
            self.assertTrue(dorcbot.reception_roster_changed.is_set())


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

    async def test_single_page_spots_has_no_followup(self):
        interaction = self.interaction()
        interaction.followup.send = AsyncMock()
        lookup = Mock(return_value=dorcbot.Payload(
            content="Spots table\n\n" + dorcbot.PSKR_CREDIT))
        await dorcbot.send_command_result(interaction, lookup)
        interaction.edit_original_response.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()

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
