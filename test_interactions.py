"""Offline regression tests for expired interactions and partial approvals."""
import ast
import asyncio
import pathlib
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from bot_runtime import (ApprovalGuard, acknowledge, deferred_interaction,
                         log_http_error, send_response)
from test_bot_runtime import http_error, interaction


def expired_error(code=10062):
    return discord.NotFound(
        SimpleNamespace(status=404, reason='Not Found', headers={}),
        {'code': code, 'message': {10062: 'Unknown interaction', 10015: 'Unknown Webhook',
                                 10008: 'Unknown Message'}.get(code, 'Not Found')},
    )


def production_nodes(names, env):
    source = ast.parse(pathlib.Path(__file__).with_name('bot.py').read_text(encoding='utf-8'))
    nodes = [node for node in source.body
             if isinstance(node, (ast.ClassDef, ast.AsyncFunctionDef)) and node.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'bot.py', 'exec'), env)
    return env


class InteractionResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_ack_does_not_run_callback_or_send_followup(self):
        callback = AsyncMock()
        callback.__qualname__ = 'modal_submit'
        event = interaction()
        event.response.defer.side_effect = expired_error()
        await deferred_interaction(callback)(None, event)
        callback.assert_not_awaited()
        event.followup.send.assert_not_awaited()
        event.response.send_message.assert_not_awaited()

    async def test_deferred_response_uses_followup(self):
        event = interaction()
        self.assertTrue(await acknowledge(event, ephemeral=True))
        self.assertTrue(await send_response(event, 'result', ephemeral=True))
        event.followup.send.assert_awaited_once_with('result', ephemeral=True)
        event.response.send_message.assert_not_awaited()
        event.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)

    async def test_missing_webhook_is_not_retried(self):
        event = interaction()
        event.response.is_done.return_value = True
        event.followup.send.side_effect = expired_error(10015)
        self.assertFalse(await send_response(event, 'result', ephemeral=True))
        event.followup.send.assert_awaited_once()
        event.response.send_message.assert_not_awaited()
        event.channel.send.assert_not_awaited()

    async def test_expired_callback_does_not_trigger_error_notification(self):
        callback = AsyncMock(side_effect=expired_error())
        callback.__qualname__ = 'modal_submit'
        event = interaction()
        await deferred_interaction(callback)(None, event)
        event.followup.send.assert_not_awaited()

    async def test_unexpected_failure_reports_once_without_raising(self):
        callback = AsyncMock(side_effect=ValueError('test failure'))
        callback.__qualname__ = 'modal_submit'
        event = interaction()
        event.followup.send.side_effect = expired_error(10015)
        await deferred_interaction(callback)(None, event)
        event.followup.send.assert_awaited_once()


class AuthApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pending = {'a': {'user_id': 123, 'server': '메이플랜드',
                              'level': '100', 'nickname': 'test'}}
        self.member = SimpleNamespace(id=123, mention='@test', edit=AsyncMock(),
                                      add_roles=AsyncMock(), send=AsyncMock())
        self.guard = ApprovalGuard(pending_loader=lambda: self.pending)
        self.env = production_nodes({'AuthApproveView', '_disable_view'}, {
            'discord': discord, 're': re, 'auth_approval_guard': self.guard,
            'acknowledge': acknowledge, 'send_response': send_response,
            'log_http_error': log_http_error,
            'load_auth_pending': lambda: self.pending,
            'remove_auth_pending': lambda key: self.pending.pop(key, None),
            'save_daily_stats': Mock(), 'save_daily_auth_list': Mock(),
            'daily_auth_approve': 0, 'daily_auth_reject': 0, 'daily_auth_list': [],
            'update_server_role': AsyncMock(return_value=True), 'HANDS_AUTH_ROLE': 'auth',
        })
        self.view = self.env['AuthApproveView']('a')
        self.event = self.make_event()

    def make_event(self):
        event = interaction()
        event.guild = SimpleNamespace(get_member=lambda uid: self.member, roles=[])
        return event

    async def test_ack_precedes_slow_work_and_stats_survive_message_failure(self):
        async def edit(**kwargs):
            self.assertTrue(self.event.response.is_done())
        self.member.edit.side_effect = edit
        self.event.message.edit.side_effect = expired_error(10008)
        await self.view.approve(self.event)
        self.assertEqual(self.env['daily_auth_approve'], 1)
        self.assertEqual(len(self.env['daily_auth_list']), 1)
        self.env['save_daily_auth_list'].assert_called_once()
        self.assertNotIn('a', self.pending)
        self.event.channel.send.assert_awaited_once()
        self.event.response.defer.assert_awaited_once()

    async def test_dm_http_failure_does_not_undo_or_skip_completion(self):
        self.member.send.side_effect = http_error(500)
        await self.view.approve(self.event)
        self.assertNotIn('a', self.pending)
        self.assertEqual(len(self.env['daily_auth_list']), 1)
        self.assertTrue(all(child.disabled for child in self.view.children))
        self.event.channel.send.assert_awaited_once()

    async def test_role_failure_keeps_pending_and_does_not_count_approval(self):
        self.env['update_server_role'].return_value = False
        await self.view.approve(self.event)
        self.assertIn('a', self.pending)
        self.assertEqual(self.env['daily_auth_approve'], 0)
        self.assertEqual(self.env['daily_auth_list'], [])
        self.member.send.assert_not_awaited()
        self.event.message.edit.assert_not_awaited()

    async def test_missing_auth_role_keeps_pending(self):
        self.pending['a']['server'] = '루나'
        await self.view.approve(self.event)
        self.assertIn('a', self.pending)
        self.assertEqual(self.env['daily_auth_approve'], 0)

    async def test_auth_role_permission_failure_keeps_pending(self):
        self.pending['a']['server'] = '루나'
        self.event.guild.roles = [SimpleNamespace(name='auth')]
        self.member.add_roles.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason='Forbidden', headers={}), 'Missing Permissions')
        await self.view.approve(self.event)
        self.assertIn('a', self.pending)
        self.assertEqual(self.env['daily_auth_approve'], 0)
        self.member.send.assert_not_awaited()

    async def test_rejection_is_acknowledged_and_counted_only_once(self):
        async def send(*args, **kwargs):
            self.assertTrue(self.event.response.is_done())
        self.member.send.side_effect = send
        await self.view.reject(self.event)
        await self.view.reject(self.make_event())
        self.assertEqual(self.env['daily_auth_reject'], 1)
        self.member.send.assert_awaited_once()
        self.assertNotIn('a', self.pending)

    async def test_sequential_duplicate_and_restart_do_not_reapprove(self):
        await self.view.approve(self.event)
        # Simulate the fresh guard after process restart while an old button remains.
        self.guard.pending_loader = lambda: self.pending
        await self.view.approve(self.make_event())
        self.member.edit.assert_awaited_once()
        self.assertEqual(self.env['daily_auth_approve'], 1)
        self.assertEqual(len(self.env['daily_auth_list']), 1)

    async def test_concurrent_approve_and_reject_only_run_one_decision(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def edit(**kwargs):
            started.set()
            await release.wait()
        self.member.edit.side_effect = edit
        task = asyncio.create_task(self.view.approve(self.event))
        await started.wait()
        await self.view.reject(self.make_event())
        self.assertEqual(self.env['daily_auth_reject'], 0)
        release.set()
        await task
        self.assertEqual(self.env['daily_auth_approve'], 1)

    async def test_expired_approval_never_changes_user_or_stats(self):
        self.event.response.defer.side_effect = expired_error()
        await self.view.approve(self.event)
        self.member.edit.assert_not_awaited()
        self.assertIn('a', self.pending)
        self.assertEqual(self.env['daily_auth_approve'], 0)

    async def test_photo_notice_keeps_approval_available_and_defers_once(self):
        await self.view.no_photo(self.event)
        self.assertIn('a', self.pending)
        self.event.response.defer.assert_awaited_once()
        for child in self.view.children:
            self.assertEqual(child.disabled, child.custom_id.startswith('auth_no_photo_'))


class NicknameModalTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_change_acknowledges_before_rest_and_uses_followup(self):
        event = interaction()
        event.user = SimpleNamespace(id=123, display_name='old', mention='@test', edit=AsyncMock())
        async def edit(**kwargs):
            self.assertTrue(event.response.is_done())
        event.user.edit.side_effect = edit
        admin = SimpleNamespace(send=AsyncMock())
        env = production_nodes({'NicknameModal'}, {
            'discord': discord, 'deferred_interaction': deferred_interaction,
            'send_response': send_response, 'log_http_error': log_http_error,
            'get_weekly_count': lambda uid: 0, 'WEEKLY_LIMIT': 1,
            'nick_flow_data': {123: {'server': '루나'}},
            'bot': SimpleNamespace(get_channel=lambda cid: admin), 'ADMIN_CHANNEL_ID': 1,
            'SERVER_ROLES': {'루나': '루나'}, 'record_change': Mock(),
            'update_server_role': AsyncMock(return_value=True),
            'refresh_nickname_panel': AsyncMock(),
        })
        modal = SimpleNamespace(level=SimpleNamespace(value='100'),
                                new_nickname=SimpleNamespace(value='new'))
        await env['NicknameModal'].on_submit(modal, event)
        event.user.edit.assert_awaited_once_with(nick='루나/100/new')
        env['record_change'].assert_called_once()
        event.followup.send.assert_awaited_once()
        event.response.send_message.assert_not_awaited()

    async def test_modal_error_does_not_retry_expired_interaction(self):
        env = production_nodes({'NicknameModal'}, {
            'discord': discord, 'deferred_interaction': deferred_interaction,
            'send_response': send_response, 'log_http_error': log_http_error,
        })
        event = interaction()
        await env['NicknameModal'].on_error(None, event, expired_error())
        event.response.send_message.assert_not_awaited()
        event.followup.send.assert_not_awaited()


class SlowCallbackCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_slow_callbacks_abort_expired_events_before_side_effects(self):
        callbacks = {
            'ClassicAuthModal': ('on_submit',), 'AuthModal': ('on_submit',),
            'NicknameModal': ('on_submit',), 'ClassicNickModal': ('on_submit',),
            'ReportModal': ('on_submit',), 'TradeModal': ('on_submit',),
            'ReportAdminView': ('notify', 'remove_role', 'confirm'),
            'TradeView': ('dm_callback', 'complete_callback'),
        }
        env = production_nodes(set(callbacks), {
            'discord': discord, 'deferred_interaction': deferred_interaction,
        })
        for name, methods in callbacks.items():
            for method in methods:
                with self.subTest(callback=f'{name}.{method}'):
                    event = interaction()
                    event.response.defer.side_effect = expired_error()
                    await getattr(env[name], method)(object(), event)
                    event.response.defer.assert_awaited_once()
                    event.response.send_message.assert_not_awaited()
                    event.followup.send.assert_not_awaited()
                    event.channel.send.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
