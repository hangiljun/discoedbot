import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import discord
from report_handoff import ReportHandoff, MAIN_ID, STANDBY_ID, GUILD_ID, CONTROL_ID


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    def handoff(self, primary=False):
        ns = {'REPORT_FILE': '/data/reports.json', '_load_json': lambda _: {},
              '_save_json': Mock(), 'send_response': AsyncMock()}
        return ReportHandoff(ns, primary=primary)

    async def test_completed_migration_does_not_read_or_write_chat_on_start(self):
        for primary in (True, False):
            handoff = self.handoff(primary)
            # No bot/chat dependency is supplied: start must not access Discord.
            await handoff.start()
            handoff.ns['_save_json'].assert_not_called()

    async def test_rejects_other_bot_and_other_channel(self):
        handoff = self.handoff()
        for author, channel in ((123, CONTROL_ID), (MAIN_ID, 123)):
            event = SimpleNamespace(author=SimpleNamespace(id=author), channel=SimpleNamespace(id=channel),
                                    guild=SimpleNamespace(id=GUILD_ID))
            self.assertFalse(await handoff.handle(event))

    async def test_redirect_only_after_standby_ready(self):
        handoff = self.handoff(True)
        event = SimpleNamespace(channel_id=100)
        self.assertFalse(await handoff.redirect(event))
        handoff.state['100'] = {'url': 'https://discord.com/channels/1/100/2'}
        self.assertTrue(await handoff.redirect(event))
        handoff.ns['send_response'].assert_awaited_once()

    async def test_missing_admin_access_prevents_takeover(self):
        handoff = self.handoff()
        handoff.ns['bot'] = SimpleNamespace(get_channel=lambda _: None)
        handoff.ns['REPORT_ADMIN_CHANNEL_ID'] = 1
        control = SimpleNamespace(send=AsyncMock())
        await handoff.provision({'channels': {}, 'reports': {}}, control)
        control.send.assert_not_awaited()

    async def test_verified_successor_stops_main_and_deletes_authorized_old_panel(self):
        handoff = self.handoff(True)
        cid = '100'
        old = SimpleNamespace(author=SimpleNamespace(id=MAIN_ID), embeds=[discord.Embed(title='🚨 사기 신고 민원')], edit=AsyncMock(), delete=AsyncMock())
        new = SimpleNamespace(id=200, author=SimpleNamespace(id=STANDBY_ID), components=[1])
        async def history(**kw):
            yield old
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=new), history=history)
        handoff.ns.update(bot=SimpleNamespace(get_channel=lambda _: channel), report_panel_info={cid: {}}, _report_repost_tasks={})
        url = f'https://discord.com/channels/{GUILD_ID}/{cid}/200'
        await handoff.finish({'channels': {cid: {'url': url, 'message_id': 200}}})
        self.assertIn(cid, handoff.state)
        old.delete.assert_awaited_once()
        old.edit.assert_not_awaited()

    async def test_missing_new_buttons_keeps_main_running(self):
        handoff = self.handoff(True)
        new = SimpleNamespace(author=SimpleNamespace(id=STANDBY_ID), components=[])
        channel = SimpleNamespace(fetch_message=AsyncMock(return_value=new))
        handoff.ns.update(bot=SimpleNamespace(get_channel=lambda _: channel), report_panel_info={'100': {}})
        await handoff.finish({'channels': {'100': {'url': f'https://discord.com/channels/{GUILD_ID}/100/200', 'message_id': 200}}})
        self.assertFalse(handoff.state)
