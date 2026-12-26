import ast
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import discord


class TradeSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_image_repeats_after_two_hours_and_recovers_from_send_failure(self):
        path = Path(__file__).with_name("bot.py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if
                 isinstance(node, ast.Assign) and any(
                     isinstance(t, ast.Name) and t.id.startswith("TRADE_SAFETY_")
                     for t in node.targets) or
                 isinstance(node, ast.AsyncFunctionDef) and node.name == "trade_safety_task"]
        error = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "test")
        channel = SimpleNamespace(send=AsyncMock(side_effect=[error, None]))
        bot = SimpleNamespace(wait_until_ready=AsyncMock(),
                              is_closed=Mock(side_effect=[False, False, True]),
                              get_channel=Mock(return_value=None),
                              fetch_channel=AsyncMock(return_value=channel))
        sleep = AsyncMock()
        log = Mock()
        scope = dict(__file__=str(path), os=os, discord=discord, bot=bot,
                     asyncio=SimpleNamespace(sleep=sleep), log_http_error=log)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), scope)
        await scope["trade_safety_task"]()
        self.assertEqual(channel.send.await_count, 2)
        self.assertEqual(sleep.await_args_list[0].args, (7200,))
        self.assertEqual(sleep.await_args_list[1].args, (7200,))
        bot.fetch_channel.assert_awaited_with(1118494847179960340)
        log.assert_called_once_with("trade_safety_image", error)
        self.assertIsNot(channel.send.await_args_list[0].kwargs["file"],
                         channel.send.await_args_list[1].kwargs["file"])


if __name__ == "__main__":
    unittest.main()
