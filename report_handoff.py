"""Authenticated report transfer and authorized primary-panel retirement."""
import asyncio
import io
import json
from pathlib import Path

import discord

MAIN_ID = 1536183155336413205
STANDBY_ID = 1559396373626093619
GUILD_ID = 1079813015022612520
CONTROL_ID = 1491682242597097502
OFFER = 'REPORT_HANDOFF_V1'
ACK = 'REPORT_HANDOFF_READY_V1'


class ReportHandoff:
    def __init__(self, namespace, *, primary):
        self.ns = namespace
        self.primary = primary
        self.path = str(Path(namespace['REPORT_FILE']).with_name('report_handoff.json'))
        self.state = namespace['_load_json'](self.path)
        self.lock = asyncio.Lock()

    def save(self):
        self.ns['_save_json'](self.path, self.state)

    async def redirect(self, interaction):
        if not self.primary:
            return False
        info = self.state.get(str(interaction.channel_id))
        if not info:
            return False
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label='🚨 예비 봇 신고 패널로 이동', url=f'https://discord.com/channels/{GUILD_ID}/{interaction.channel_id}'))
        await self.ns['send_response'](interaction, '사기신고 접수는 업무수행 봇으로 이전했습니다.', view=view, ephemeral=True)
        return True

    async def start(self):
        control = self.ns['bot'].get_channel(CONTROL_ID)
        if not control:
            print('[REPORT_HANDOFF] control channel unavailable', flush=True)
            return
        if self.primary:
            panels = self.ns['report_panel_info']
            remaining = {k: v for k, v in panels.items() if k not in self.state}
            if not remaining:
                return
            payload = {'channels': remaining, 'reports': self.ns['load_reports']()}
            await control.send(f'<@{STANDBY_ID}> {OFFER}',
                file=discord.File(io.BytesIO(json.dumps(payload, ensure_ascii=False).encode()), filename='report-handoff.json'),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            print(f'[REPORT_HANDOFF] offered channels={len(remaining)} records={len(payload["reports"])}', flush=True)
        else:
            # Recover an offer delivered during deployment without requiring resending.
            async for message in control.history(limit=20):
                if message.author.id == MAIN_ID and OFFER in message.content:
                    await self.handle(message)
                    break

    async def handle(self, message):
        expected = STANDBY_ID if self.primary else MAIN_ID
        if message.author.id != expected or message.channel.id != CONTROL_ID or not message.guild or message.guild.id != GUILD_ID:
            return False
        marker = ACK if self.primary else OFFER
        if marker not in message.content:
            return False
        async with self.lock:
            if self.primary:
                payload = json.loads(message.content.split('\n', 1)[1])
            else:
                attachment = next((a for a in message.attachments if a.filename == 'report-handoff.json'), None)
                if attachment is None or attachment.size > 8_000_000:
                    return True
                payload = json.loads(await attachment.read())
            if self.primary:
                await self.finish(payload)
            else:
                await self.provision(payload, message.channel)
        return True

    async def provision(self, payload, control):
        ns = self.ns
        admin = ns['bot'].get_channel(ns['REPORT_ADMIN_CHANNEL_ID'])
        required = ('view_channel', 'send_messages', 'embed_links', 'read_message_history')
        if admin is None or not all(getattr(admin.permissions_for(admin.guild.me), p) for p in required):
            print('[REPORT_HANDOFF] blocked: report administrator channel permissions', flush=True)
            return
        reports = ns['load_reports']()
        for key, report in payload['reports'].items():
            reports.setdefault(key, report)
        ns['save_reports'](reports)
        ready = {}
        for cid, panel in payload['channels'].items():
            channel = ns['bot'].get_channel(int(cid))
            if channel is None or channel.guild.id != GUILD_ID:
                continue
            if not all(getattr(channel.permissions_for(channel.guild.me), p) for p in required):
                print(f'[REPORT_HANDOFF] blocked channel={cid}', flush=True)
                continue
            try:
                existing = ns['report_panel_info'].get(cid, {}).get('message_id')
                current = None
                if existing:
                    try:
                        current = await channel.fetch_message(existing)
                    except discord.NotFound:
                        pass
                if current is None:
                    async for candidate in channel.history(limit=50):
                        if candidate.author.id == STANDBY_ID and candidate.embeds and candidate.embeds[0].title == '🚨 사기 신고 민원':
                            current = candidate
                            break
                kind = panel.get('type', 'default')
                if current:
                    await current.edit(embed=ns['_make_report_embed'](kind), view=ns['ReportButtonView']())
                else:
                    current = await channel.send(embed=ns['_make_report_embed'](kind), view=ns['ReportButtonView'](), allowed_mentions=discord.AllowedMentions.none())
                ns['report_panel_info'][cid] = {'message_id': current.id, 'type': kind}
                ns['save_report_panel_info'](ns['report_panel_info'])
                ready[cid] = {'url': current.jump_url, 'message_id': current.id}
                print(f'[REPORT_HANDOFF_READY] channel={cid} message={current.id}', flush=True)
            except discord.HTTPException as error:
                ns['log_http_error']('report_handoff_provision', error)
        items = list(ready.items())
        for offset in range(0, len(items), 4):
            chunk = dict(items[offset:offset + 4])
            await control.send(f'<@{MAIN_ID}> {ACK}\n' + json.dumps({'channels': chunk}),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        print(f'[REPORT_HANDOFF] ready channels={len(ready)} records={len(reports)}', flush=True)

    async def finish(self, payload):
        ns = self.ns
        for cid, info in payload['channels'].items():
            if cid not in ns['report_panel_info']:
                continue
            expected_url = f'https://discord.com/channels/{GUILD_ID}/{cid}/{info["message_id"]}'
            if info.get('url') != expected_url:
                continue
            channel = ns['bot'].get_channel(int(cid))
            if not channel:
                continue
            # Verify the new button exists before stopping main intake in this channel.
            new = await channel.fetch_message(int(info['message_id']))
            if new.author.id != STANDBY_ID or not new.components:
                continue
            self.state[cid] = info
            self.save()
            task = ns['_report_repost_tasks'].get(int(cid))
            if task and not task.done():
                task.cancel()
            view = discord.ui.View(timeout=None)
            view.add_item(discord.ui.Button(label='🚨 사기 신고 민원 · 업무수행', url=expected_url))
            # User explicitly authorized deleting only the old primary report panels.
            async for old in channel.history(limit=100):
                if old.author.id == MAIN_ID and old.embeds and old.embeds[0].title == '🚨 사기 신고 민원':
                    await old.delete()
            print(f'[REPORT_HANDOFF_COMPLETE] channel={cid} standby_message={new.id}', flush=True)
