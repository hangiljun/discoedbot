import ast
import asyncio
import os
from pathlib import Path
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord


class TradeSafetyTests(unittest.IsolatedAsyncioTestCase):
    def load_scope(self, **extra):
        path = Path(__file__).with_name("bot.py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if
                 isinstance(node, ast.Assign) and any(
                     isinstance(t, ast.Name) and t.id.startswith("TRADE_SAFETY_")
                     for t in node.targets) or
                 isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                 node.name in ("trade_safety_task", "next_trade_safety_send")]
        scope = dict(__file__=str(path), os=os, discord=discord,
                     datetime=datetime, timezone=timezone, timedelta=timedelta, **extra)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
        return scope

    def test_daily_schedule_and_midnight_rollover(self):
        scope = self.load_scope()
        next_send = scope["next_trade_safety_send"]
        kst = timezone(timedelta(hours=9))
        for hour, expected in [(0, 5), (5, 10), (10, 12), (12, 14),
                               (14, 16), (16, 18), (18, 20), (20, 22)]:
            now = datetime(2026, 12, 26, hour, tzinfo=kst)
            self.assertEqual(next_send(now), now.replace(hour=expected))
        self.assertEqual(next_send(datetime(2026, 12, 26, 22, tzinfo=kst)),
                         datetime(2026, 12, 27, tzinfo=kst))
        self.assertEqual(next_send(datetime(2026, 12, 26, 0, 30, tzinfo=timezone.utc)),
                         datetime(2026, 12, 26, 10, tzinfo=kst))

    async def test_image_repeats_after_two_hours_and_recovers_from_send_failure(self):
        error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "test")
        channel = SimpleNamespace(send=AsyncMock(side_effect=[error, None]))
        bot = SimpleNamespace(wait_until_ready=AsyncMock(),
                              is_closed=Mock(side_effect=[False, False, False, False, True]),
                              get_channel=Mock(return_value=None),
                              fetch_channel=AsyncMock(return_value=channel))
        sleep = AsyncMock()
        log = Mock()
        scope = self.load_scope(bot=bot, asyncio=SimpleNamespace(sleep=sleep), log_http_error=log)
        scope["datetime"] = SimpleNamespace(now=Mock(return_value=datetime(
            2026, 12, 26, 12, tzinfo=timezone(timedelta(hours=9)))))
        await scope["trade_safety_task"]()
        self.assertEqual(channel.send.await_count, 2)
        self.assertEqual(sleep.await_args_list[0].args, (7200,))
        self.assertEqual(sleep.await_args_list[1].args, (7200,))
        bot.fetch_channel.assert_awaited_with(1118494847179960340)
        log.assert_called_once_with("trade_safety_image:1118494847179960340", error)
        self.assertIsNot(channel.send.await_args_list[0].kwargs["file"],
                         channel.send.await_args_list[1].kwargs["file"])

    def test_world_groups_follow_six_and_twelve_hour_schedules(self):
        scope = self.load_scope()
        schedules = scope["TRADE_SAFETY_SCHEDULES"]
        self.assertEqual(len(schedules), 10)
        kst = timezone(timedelta(hours=9))
        for channel_id in (1082016291617001502, 1082016795310956675,
                           1082016810901196890, 1082017109690830969,
                           1082017206755410062, 1082134678162649118):
            self.assertEqual(schedules[channel_id], (0, 6, 12, 18))
        for channel_id in (1082017648860221540, 1083767692323979334, 1082017256583737405):
            self.assertEqual(schedules[channel_id], (0, 12))
        for hours in ((0, 6, 12, 18), (0, 12)):
            for hour in range(24):
                now = datetime(2026, 12, 26, hour, 30, tzinfo=kst)
                actual = scope["next_trade_safety_send"](now, hours)
                candidates = [datetime(2026, 12, 26, h, tzinfo=kst) for h in hours]
                candidates.append(datetime(2026, 12, 27, tzinfo=kst))
                self.assertEqual(actual, min(t for t in candidates if t > now))


if __name__ == "__main__":
    unittest.main()
