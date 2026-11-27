"""
DANGER Discord Bot
Python 3.10+ | discord.py 2.x
Features: role panels, tickets, welcome, moderation/automod, giveaways, levels,
logging, Roblox bio verification, applications, server status, music/radio,
and a small health/dashboard web page.

IMPORTANT:
- Set secrets in environment variables. Never commit your bot token.
- Roblox verification checks the public Roblox profile description (bio).
- Music needs FFmpeg and PyNaCl on the host. Some stream/video sources may not work.
- The dashboard included here is a basic health/status page, not an OAuth control panel.
"""

from __future__ import annotations

import os
import re
import io
import json
import time
import random
import asyncio
import sqlite3
import logging
import datetime as dt
from typing import Optional
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    from flask import Flask, jsonify
    from threading import Thread
except Exception:
    Flask = None
    Thread = None

try:
    import yt_dlp
except Exception:
    yt_dlp = None

TOKEN = os.getenv("DISCORD_TOKEN", "")
DB_PATH = os.getenv("DANGER_DB", "danger.sqlite3")
DASHBOARD_PORT = int(os.getenv("PORT", "8080"))
ROBLOX_API = "https://users.roblox.com/v1"

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("DANGER")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.guilds = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
started_at = time.time()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS settings (
      guild_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
      PRIMARY KEY(guild_id,key)
    );
    CREATE TABLE IF NOT EXISTS levels (
      guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, xp INTEGER DEFAULT 0,
      messages INTEGER DEFAULT 0, PRIMARY KEY(guild_id,user_id)
    );
    CREATE TABLE IF NOT EXISTS warns (
      id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER,
      moderator_id INTEGER, reason TEXT, created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS giveaways (
      message_id INTEGER PRIMARY KEY, guild_id INTEGER, channel_id INTEGER,
      prize TEXT, winners INTEGER, ends_at REAL, ended INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS tickets (
      channel_id INTEGER PRIMARY KEY, guild_id INTEGER, opener_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS verify_codes (
      guild_id INTEGER, user_id INTEGER, code TEXT, roblox_username TEXT,
      role_id INTEGER, expires REAL, PRIMARY KEY(guild_id,user_id)
    );
    CREATE TABLE IF NOT EXISTS applications (
      guild_id INTEGER, user_id INTEGER, answer TEXT, created_at TEXT
    );
    """)
    db.commit()


def setting(guild_id: int, key: str, default=None):
    row = db.execute("SELECT value FROM settings WHERE guild_id=? AND key=?",
                     (guild_id, key)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return row["value"]


def set_setting(guild_id: int, key: str, value):
    db.execute("INSERT INTO settings(guild_id,key,value) VALUES(?,?,?) "
               "ON CONFLICT(guild_id,key) DO UPDATE SET value=excluded.value",
               (guild_id, key, json.dumps(value)))
    db.commit()


def is_owner(interaction: discord.Interaction) -> bool:
    return bool(interaction.guild and interaction.guild.owner_id == interaction.user.id)


def staff_check(interaction: discord.Interaction) -> bool:
    return bool(interaction.user.guild_permissions.manage_guild or is_owner(interaction))


async def require_staff(interaction: discord.Interaction) -> bool:
    if not staff_check(interaction):
        await interaction.response.send_message(
            "You need **Manage Server** permissions to use this setup command.",
            ephemeral=True)
        return False
    return True


async def log_event(guild: discord.Guild, title: str, description: str):
    channel_id = setting(guild.id, "log_channel")
    if not channel_id:
        return
    channel = guild.get_channel(int(channel_id))
    if channel:
        try:
            await channel.send(embed=discord.Embed(
                title=title, description=description,
                color=discord.Color.blurple(),
                timestamp=dt.datetime.now(dt.timezone.utc)))
        except discord.HTTPException:
            pass


def parse_duration(value: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", value.lower())
    if not match:
        raise ValueError("Use a duration such as `30s`, `10m`, `2h`, or `1d`.")
    n = int(match.group(1))
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


# ---------- Persistent button views ----------

class RolePanel(discord.ui.View):
    def __init__(self, role_ids: list[int]):
        super().__init__(timeout=None)
        for rid in role_ids[:25]:
            self.add_item(RoleButton(rid))


class RoleButton(discord.ui.Button):
    def __init__(self, role_id: int):
        super().__init__(label=f"Role {role_id}", style=discord.ButtonStyle.primary,
                         custom_id=f"danger_role_{role_id}")
        self.role_id = role_id

    async def callback(self, interaction: discord.Interaction):
        if not interaction.guild:
            return
        role = interaction.guild.get_role(self.role_id)
        if not role:
            return await interaction.response.send_message(
                "That role no longer exists. Ask an administrator to rebuild the panel.",
                ephemeral=True)
        if role >= interaction.guild.me.top_role:
            return await interaction.response.send_message(
                "I cannot manage that role. Move my bot role above it.", ephemeral=True)
        member = interaction.user
        if role in member.roles:
            await member.remove_roles(role, reason="Self-role panel")
            msg = f"Removed {role.mention}."
        else:
            await member.add_roles(role, reason="Self-role panel")
            msg = f"Added {role.mention}."
        await interaction.response.send_message(msg, ephemeral=True)


class TicketPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open a ticket", style=discord.ButtonStyle.success,
                       emoji="🎫", custom_id="danger_ticket_open")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if not guild:
            return
        existing = db.execute("SELECT channel_id FROM tickets WHERE guild_id=? AND opener_id=?",
                              (guild.id, interaction.user.id)).fetchone()
        if existing and guild.get_channel(existing["channel_id"]):
            return await interaction.response.send_message(
                f"You already have a ticket: <#{existing['channel_id']}>", ephemeral=True)
        category_id = setting(guild.id, "ticket_category")
        category = guild.get_channel(int(category_id)) if category_id else None
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                           read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                    manage_channels=True)
        }
        staff_role_id = setting(guild.id, "ticket_staff_role")
        staff_role = guild.get_role(int(staff_role_id)) if staff_role_id else None
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True)
        channel = await guild.create_text_channel(
            name=f"ticket-{interaction.user.name[:18]}".lower().replace(" ", "-"),
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites, reason="DANGER support ticket")
        db.execute("INSERT OR REPLACE INTO tickets(channel_id,guild_id,opener_id) VALUES(?,?,?)",
                   (channel.id, guild.id, interaction.user.id))
        db.commit()
        await channel.send(
            f"{interaction.user.mention} Thanks for opening a ticket. Describe your issue.\n"
            "Staff can close it with `/ticketclose`.")
        await interaction.response.send_message(f"Ticket created: {channel.mention}", ephemeral=True)


class GiveawayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Enter giveaway", style=discord.ButtonStyle.success,
                       emoji="🎉", custom_id="danger_giveaway_enter")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        entrants = setting(interaction.guild_id, f"giveaway_{interaction.message.id}", [])
        if interaction.user.id in entrants:
            return await interaction.response.send_message("You already entered!", ephemeral=True)
        entrants.append(interaction.user.id)
        set_setting(interaction.guild_id, f"giveaway_{interaction.message.id}", entrants)
        await interaction.response.send_message("You're entered. Good luck!", ephemeral=True)


# ---------- Core lifecycle, logging, automod and levels ----------

@bot.event
async def on_ready():
    init_db()
    # Re-register persistent views after a restart.
    bot.add_view(TicketPanel())
    bot.add_view(GiveawayView())
    bot.add_view(VerifyView())
    bot.add_view(ApplicationView())
    for guild in bot.guilds:
        for row in db.execute("SELECT value FROM settings WHERE guild_id=? AND key='role_panel_roles'",
                              (guild.id,)).fetchall():
            try:
                bot.add_view(RolePanel(json.loads(row["value"])))
            except Exception:
                pass
    try:
        synced = await bot.tree.sync()
        log.info("Synced %s slash commands", len(synced))
    except Exception:
        log.exception("Slash command sync failed")
    if not giveaway_watcher.is_running():
        giveaway_watcher.start()
    log.info("DANGER online as %s", bot.user)


@bot.event
async def on_member_join(member: discord.Member):
    role_id = setting(member.guild.id, "welcome_role")
    role = member.guild.get_role(int(role_id)) if role_id else None
    if role and role < member.guild.me.top_role:
        try:
            await member.add_roles(role, reason="Automatic welcome role")
        except discord.HTTPException:
            pass
    channel_id = setting(member.guild.id, "welcome_channel")
    channel = member.guild.get_channel(int(channel_id)) if channel_id else None
    if channel:
        await channel.send(f"Welcome {member.mention} to **{member.guild.name}**!")
    await log_event(member.guild, "Member joined", f"{member.mention} joined.")


@bot.event
async def on_member_remove(member: discord.Member):
    await log_event(member.guild, "Member left", f"{member} left the server.")


@bot.event
async def on_message_delete(message: discord.Message):
    if message.guild and not message.author.bot:
        await log_event(message.guild, "Message deleted",
                        f"Author: {message.author.mention}\nChannel: {message.channel.mention}\n"
                        f"Content: {(message.content or '[no text]')[:1500]}")


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if before.guild and not before.author.bot and before.content != after.content:
        await log_event(before.guild, "Message edited",
                        f"Author: {before.author.mention}\nChannel: {before.channel.mention}\n"
                        f"Before: {before.content[:700]}\nAfter: {after.content[:700]}")


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    await log_event(guild, "Member banned", f"{user} (`{user.id}`) was banned.")


spam_cache: dict[tuple[int, int], list[float]] = {}

@bot.event
async def on_message(message: discord.Message):
    if message.guild and not message.author.bot:
        gid, uid = message.guild.id, message.author.id
        # Simple configurable anti-spam. Defaults to 6 messages in 7 seconds.
        if setting(gid, "automod_enabled", True):
            now = time.time()
            key = (gid, uid)
            times = [t for t in spam_cache.get(key, []) if now - t < 7]
            times.append(now)
            spam_cache[key] = times
            limit = int(setting(gid, "spam_limit", 6))
            if len(times) > limit and not message.author.guild_permissions.manage_messages:
                try:
                    await message.delete()
                    await message.author.timeout(dt.timedelta(seconds=30), reason="DANGER anti-spam")
                    await message.channel.send(
                        f"{message.author.mention} was timed out for spam.", delete_after=6)
                    await log_event(message.guild, "AutoMod action",
                                    f"{message.author.mention} timed out for repeated messages.")
                except discord.HTTPException:
                    pass
        # XP cooldown: one XP award every 60 seconds.
        row = db.execute("SELECT xp,messages FROM levels WHERE guild_id=? AND user_id=?",
                         (gid, uid)).fetchone()
        last = getattr(bot, "_xp_last", {})
        if not hasattr(bot, "_xp_last"):
            bot._xp_last = last
        if time.time() - last.get((gid, uid), 0) >= 60:
            xp = random.randint(12, 22)
            if row:
                db.execute("UPDATE levels SET xp=xp+?, messages=messages+1 WHERE guild_id=? AND user_id=?",
                           (xp, gid, uid))
            else:
                db.execute("INSERT INTO levels(guild_id,user_id,xp,messages) VALUES(?,?,?,1)",
                           (gid, uid, xp))
            db.commit()
            bot._xp_last[(gid, uid)] = time.time()
    await bot.process_commands(message)


@tasks.loop(seconds=20)
async def giveaway_watcher():
    now = time.time()
    rows = db.execute("SELECT * FROM giveaways WHERE ended=0 AND ends_at<=?", (now,)).fetchall()
    for row in rows:
        guild = bot.get_guild(row["guild_id"])
        channel = guild.get_channel(row["channel_id"]) if guild else None
        entrants = setting(row["guild_id"], f"giveaway_{row['message_id']}", [])
        winners = random.sample(entrants, min(len(entrants), row["winners"])) if entrants else []
        if channel:
            if winners:
                mentions = ", ".join(f"<@{uid}>" for uid in winners)
                await channel.send(f"🎉 Giveaway ended! **{row['prize']}** winner(s): {mentions}")
            else:
                await channel.send(f"Giveaway ended: **{row['prize']}** — no entries.")
        db.execute("UPDATE giveaways SET ended=1 WHERE message_id=?", (row["message_id"],))
        db.commit()


# ---------- Setup commands ----------

@bot.tree.command(name="setupwelcome", description="Set the welcome channel and optional auto-role.")
@app_commands.describe(channel="Where welcome messages go", role="Role automatically given to new members")
async def setupwelcome(interaction: discord.Interaction, channel: discord.TextChannel,
                       role: Optional[discord.Role] = None):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "welcome_channel", channel.id)
    if role: set_setting(interaction.guild_id, "welcome_role", role.id)
    await interaction.response.send_message(
        f"Welcome channel set to {channel.mention}" + (f"; auto-role: {role.mention}" if role else ""),
        ephemeral=True)


@bot.tree.command(name="setlogs", description="Choose the channel for join/edit/delete/ban logs.")
async def setlogs(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "log_channel", channel.id)
    await interaction.response.send_message(f"Logs will go to {channel.mention}.", ephemeral=True)


@bot.tree.command(name="setautomod", description="Turn anti-spam on/off and set the message limit.")
async def setautomod(interaction: discord.Interaction, enabled: bool = True, messages: app_commands.Range[int, 3, 20] = 6):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "automod_enabled", enabled)
    set_setting(interaction.guild_id, "spam_limit", messages)
    await interaction.response.send_message(
        f"Anti-spam: **{enabled}** | threshold: **{messages} messages / 7 seconds**",
        ephemeral=True)


@bot.tree.command(name="setticket", description="Configure ticket category and optional staff role.")
async def setticket(interaction: discord.Interaction, category: discord.CategoryChannel,
                    staff_role: Optional[discord.Role] = None):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "ticket_category", category.id)
    if staff_role: set_setting(interaction.guild_id, "ticket_staff_role", staff_role.id)
    await interaction.response.send_message("Ticket settings saved.", ephemeral=True)


@bot.tree.command(name="ticketpanel", description="Post the button that opens private support tickets.")
async def ticketpanel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await require_staff(interaction): return
    await channel.send("Need help? Press the button below to open a private support ticket.",
                       view=TicketPanel())
    await interaction.response.send_message("Ticket panel posted.", ephemeral=True)


@bot.tree.command(name="ticketclose", description="Close the current ticket channel.")
async def ticketclose(interaction: discord.Interaction):
    row = db.execute("SELECT * FROM tickets WHERE channel_id=?", (interaction.channel_id,)).fetchone()
    if not row:
        return await interaction.response.send_message("This is not a DANGER ticket.", ephemeral=True)
    if interaction.user.id != row["opener_id"] and not staff_check(interaction):
        return await interaction.response.send_message("Only the opener or staff can close this.", ephemeral=True)
    await interaction.response.send_message("Closing ticket in 5 seconds...")
    await asyncio.sleep(5)
    db.execute("DELETE FROM tickets WHERE channel_id=?", (interaction.channel_id,))
    db.commit()
    await interaction.channel.delete(reason="Ticket closed")


@bot.tree.command(name="rolepanel", description="Create a self-role button panel (up to 25 roles).")
async def rolepanel(interaction: discord.Interaction, channel: discord.TextChannel, roles: str):
    if not await require_staff(interaction): return
    ids = [int(x) for x in re.findall(r"\d{15,22}", roles)]
    ids = [rid for rid in ids if interaction.guild.get_role(rid)]
    if not ids:
        return await interaction.response.send_message(
            "Mention roles or paste role IDs, separated by spaces.", ephemeral=True)
    ids = ids[:25]
    view = RolePanel(ids)
    # Set readable button labels to actual role names.
    for item in view.children:
        if isinstance(item, RoleButton):
            role = interaction.guild.get_role(item.role_id)
            item.label = role.name[:80] if role else "Role"
    await channel.send("Choose your roles below. Press again to remove a role.", view=view)
    set_setting(interaction.guild_id, "role_panel_roles", ids)
    await interaction.response.send_message("Role panel posted.", ephemeral=True)


@bot.tree.command(name="mod", description="Server owner: give a member the configured moderator role.")
async def mod(interaction: discord.Interaction, member: discord.Member):
    if not is_owner(interaction):
        return await interaction.response.send_message("Only the server owner can use /mod.", ephemeral=True)
    role_id = setting(interaction.guild_id, "moderator_role")
    role = interaction.guild.get_role(int(role_id)) if role_id else None
    if not role:
        return await interaction.response.send_message(
            "Run `/setmodrole` first. This command does not grant Administrator permissions.",
            ephemeral=True)
    if role >= interaction.guild.me.top_role:
        return await interaction.response.send_message("Move my bot role above the moderator role.", ephemeral=True)
    await member.add_roles(role, reason=f"Granted by server owner {interaction.user}")
    await interaction.response.send_message(f"Granted {role.mention} to {member.mention}.", ephemeral=True)


@bot.tree.command(name="setmodrole", description="Set the role used by the owner-only /mod command.")
async def setmodrole(interaction: discord.Interaction, role: discord.Role):
    if not is_owner(interaction):
        return await interaction.response.send_message("Only the server owner can configure this.", ephemeral=True)
    if role.permissions.administrator:
        return await interaction.response.send_message(
            "Choose a moderator role without Administrator permission.", ephemeral=True)
    set_setting(interaction.guild_id, "moderator_role", role.id)
    await interaction.response.send_message(f"Moderator role set to {role.mention}.", ephemeral=True)


@bot.tree.command(name="giveaway", description="Start a button-entry giveaway.")
async def giveaway(interaction: discord.Interaction, prize: str,
                   duration: str, winners: app_commands.Range[int, 1, 20] = 1):
    if not await require_staff(interaction): return
    try:
        seconds = parse_duration(duration)
    except ValueError as e:
        return await interaction.response.send_message(str(e), ephemeral=True)
    embed = discord.Embed(title="🎉 Giveaway!", description=f"**Prize:** {prize}\n"
                         f"**Winners:** {winners}\n**Ends:** <t:{int(time.time()+seconds)}:R>",
                         color=discord.Color.gold())
    await interaction.response.send_message("Giveaway posted.", ephemeral=True)
    msg = await interaction.channel.send(embed=embed, view=GiveawayView())
    db.execute("INSERT OR REPLACE INTO giveaways(message_id,guild_id,channel_id,prize,winners,ends_at,ended) "
               "VALUES(?,?,?,?,?,?,0)",
               (msg.id, interaction.guild_id, interaction.channel_id, prize, winners, time.time()+seconds))
    db.commit()


@bot.tree.command(name="rank", description="Show your level and XP.")
async def rank(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    row = db.execute("SELECT xp,messages FROM levels WHERE guild_id=? AND user_id=?",
                     (interaction.guild_id, member.id)).fetchone()
    xp = row["xp"] if row else 0
    level = int((xp / 100) ** 0.5)
    await interaction.response.send_message(
        f"**{member.display_name}** — Level **{level}**, XP **{xp}**, messages **{row['messages'] if row else 0}**.")


@bot.tree.command(name="leaderboard", description="Show the server's top 10 members by XP.")
async def leaderboard(interaction: discord.Interaction):
    rows = db.execute("SELECT user_id,xp FROM levels WHERE guild_id=? ORDER BY xp DESC LIMIT 10",
                      (interaction.guild_id,)).fetchall()
    lines = [f"**{i}.** <@{r['user_id']}> — {r['xp']} XP" for i, r in enumerate(rows, 1)]
    await interaction.response.send_message("\n".join(lines) if lines else "No XP data yet.")


# ---------- Roblox profile-description verification ----------

async def roblox_user_id(username: str) -> Optional[int]:
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{ROBLOX_API}/usernames/users",
            json={"usernames": [username], "excludeBannedUsers": True},
            timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200: return None
            data = await resp.json()
            return data["data"][0]["id"] if data.get("data") else None


async def roblox_description(user_id: int) -> Optional[str]:
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{ROBLOX_API}/users/{user_id}",
            timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200: return None
            data = await resp.json()
            return data.get("description", "")


@bot.tree.command(name="verifysetup", description="Set the image URL and role offered by the Roblox verify panel.")
async def verifysetup(interaction: discord.Interaction, image_url: str, role: discord.Role):
    if not await require_staff(interaction): return
    if not image_url.startswith(("https://", "http://")):
        return await interaction.response.send_message("Use a valid http(s) image URL.", ephemeral=True)
    set_setting(interaction.guild_id, "verify_image", image_url)
    set_setting(interaction.guild_id, "verify_role", role.id)
    await interaction.response.send_message("Verification panel settings saved.", ephemeral=True)


class VerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify Roblox account", style=discord.ButtonStyle.primary,
                       custom_id="danger_roblox_verify")
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(VerifyModal())


class VerifyModal(discord.ui.Modal, title="Roblox verification"):
    username = discord.ui.TextInput(label="Roblox username", placeholder="Your exact Roblox username")
    async def on_submit(self, interaction: discord.Interaction):
        gid = interaction.guild_id
        role_id = setting(gid, "verify_role")
        if not role_id:
            return await interaction.response.send_message("Verification is not configured.", ephemeral=True)
        code = "DANGER_" + "".join(random.choices("ABCDEFGHJKLMNPQRSTUVWXYZ23456789", k=8))
        db.execute("INSERT OR REPLACE INTO verify_codes(guild_id,user_id,code,roblox_username,role_id,expires) "
                   "VALUES(?,?,?,?,?,?)",
                   (gid, interaction.user.id, code, str(self.username.value), role_id, time.time()+900))
        db.commit()
        try:
            await interaction.user.send(
                f"Your DANGER verification code is:\n\n`{code}`\n\n"
                "Put this exact code in your Roblox profile **About/Description** (bio), "
                "then return to the server and use `/verifycheck` within 15 minutes.")
            await interaction.response.send_message("I sent your code in DMs. Check your message requests too.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("I couldn't DM you. Enable server-member DMs and try again.", ephemeral=True)


@bot.tree.command(name="verifypanel", description="Post the Roblox verification panel.")
async def verifypanel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await require_staff(interaction): return
    image = setting(interaction.guild_id, "verify_image")
    embed = discord.Embed(title="DANGER Roblox Verification",
                          description="Press the button, enter your Roblox username, and check your DMs.")
    if image: embed.set_image(url=image)
    await channel.send(embed=embed, view=VerifyView())
    await interaction.response.send_message("Verification panel posted.", ephemeral=True)


@bot.tree.command(name="verifycheck", description="Check your Roblox bio and receive your configured role.")
async def verifycheck(interaction: discord.Interaction):
    row = db.execute("SELECT * FROM verify_codes WHERE guild_id=? AND user_id=?",
                     (interaction.guild_id, interaction.user.id)).fetchone()
    if not row or row["expires"] < time.time():
        return await interaction.response.send_message("No active code. Press the verify button again.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    uid = await roblox_user_id(row["roblox_username"])
    if not uid:
        return await interaction.followup.send("I couldn't find that Roblox username. Check the spelling.")
    bio = await roblox_description(uid)
    if bio is None:
        return await interaction.followup.send("Roblox could not be reached. Try again shortly.")
    if row["code"] not in bio:
        return await interaction.followup.send("I can't see your code in that Roblox profile description yet.")
    role = interaction.guild.get_role(row["role_id"])
    if not role or role >= interaction.guild.me.top_role:
        return await interaction.followup.send("The configured role is missing or above my bot role.")
    await interaction.user.add_roles(role, reason="DANGER Roblox bio verification")
    db.execute("DELETE FROM verify_codes WHERE guild_id=? AND user_id=?",
               (interaction.guild_id, interaction.user.id))
    db.commit()
    await interaction.followup.send(f"Verified! You received {role.mention}.")


# ---------- Applications ----------

@bot.tree.command(name="applicationpanel", description="Post a button members use to apply.")
async def applicationpanel(interaction: discord.Interaction, channel: discord.TextChannel, title: str = "Staff application"):
    if not await require_staff(interaction): return
    await channel.send(f"**{title}**\nPress Apply and answer the application questions.",
                       view=ApplicationView())
    await interaction.response.send_message("Application panel posted.", ephemeral=True)


class ApplicationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
    @discord.ui.button(label="Apply", style=discord.ButtonStyle.primary, custom_id="danger_apply")
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ApplicationModal())


class ApplicationModal(discord.ui.Modal, title="DANGER Application"):
    answer = discord.ui.TextInput(label="Why should we choose you?", style=discord.TextStyle.paragraph,
                                  max_length=1000)
    async def on_submit(self, interaction: discord.Interaction):
        db.execute("INSERT INTO applications(guild_id,user_id,answer,created_at) VALUES(?,?,?,?)",
                   (interaction.guild_id, interaction.user.id, str(self.answer.value),
                    dt.datetime.now(dt.timezone.utc).isoformat()))
        db.commit()
        target_id = setting(interaction.guild_id, "application_channel")
        target = interaction.guild.get_channel(int(target_id)) if target_id else None
        if target:
            await target.send(f"**New application from {interaction.user.mention}**\n{self.answer.value}")
        await interaction.response.send_message("Your application was submitted.", ephemeral=True)


@bot.tree.command(name="setapplications", description="Set the private channel where applications are sent.")
async def setapplications(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "application_channel", channel.id)
    await interaction.response.send_message(f"Application destination: {channel.mention}", ephemeral=True)


# ---------- Server status / IP ----------

@bot.tree.command(name="setstatus", description="Set your game server name, IP, port and optional status URL.")
async def setstatus(interaction: discord.Interaction, server_name: str, ip: str, port: str = "",
                    status_url: str = ""):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "game_server_name", server_name)
    set_setting(interaction.guild_id, "game_server_ip", ip)
    set_setting(interaction.guild_id, "game_server_port", port)
    set_setting(interaction.guild_id, "game_status_url", status_url)
    await interaction.response.send_message("Game server details saved.", ephemeral=True)


@bot.tree.command(name="ip", description="Show the configured game server IP.")
async def ip_command(interaction: discord.Interaction):
    ip = setting(interaction.guild_id, "game_server_ip")
    port = setting(interaction.guild_id, "game_server_port", "")
    await interaction.response.send_message(f"Server IP: `{ip}:{port}`" if ip else "Run `/setstatus` first.",
                                            ephemeral=True)


@bot.tree.command(name="status", description="Show configured game server status and player count.")
async def status(interaction: discord.Interaction):
    name = setting(interaction.guild_id, "game_server_name", "Game server")
    url = setting(interaction.guild_id, "game_status_url", "")
    if url:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    data = await resp.json()
            players = data.get("players", {}).get("online", data.get("players", "Unknown"))
            maximum = data.get("players", {}).get("max", "?") if isinstance(data.get("players"), dict) else "?"
            return await interaction.response.send_message(f"**{name}**\nPlayers: **{players}/{maximum}**")
        except Exception:
            pass
    await interaction.response.send_message(
        f"**{name}**\nPlayer count: unavailable (configure a compatible JSON status URL with `/setstatus`).")


# ---------- Music / radio ----------

music_queues: dict[int, list[str]] = {}
ytdl_opts = {"format": "bestaudio/best", "quiet": True, "noplaylist": True,
             "default_search": "ytsearch", "extract_flat": False}
ffmpeg_opts = {"before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
               "options": "-vn"}


async def get_audio_url(query: str):
    if not yt_dlp:
        raise RuntimeError("Install yt-dlp to use music.")
    loop = asyncio.get_running_loop()
    def extract():
        with yt_dlp.YoutubeDL(ytdl_opts) as ydl:
            info = ydl.extract_info(query, download=False)
            if "entries" in info: info = info["entries"][0]
            return info["url"], info.get("title", query)
    return await loop.run_in_executor(None, extract)


async def play_next(guild: discord.Guild):
    queue = music_queues.get(guild.id, [])
    vc = guild.voice_client
    if not queue or not vc: return
    url = queue.pop(0)
    try:
        vc.play(discord.FFmpegPCMAudio(url, **ffmpeg_opts),
                after=lambda error: asyncio.run_coroutine_threadsafe(play_next(guild), bot.loop))
    except Exception:
        log.exception("Music playback failed")


@bot.tree.command(name="play", description="Play a search result or direct audio URL in your voice channel.")
async def play(interaction: discord.Interaction, query_or_url: str):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("Use this in a server.", ephemeral=True)
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
    await interaction.response.defer()
    vc = interaction.guild.voice_client
    if not vc:
        vc = await interaction.user.voice.channel.connect()
    try:
        url, title = await get_audio_url(query_or_url)
        music_queues.setdefault(interaction.guild_id, []).append(url)
        if not vc.is_playing(): await play_next(interaction.guild)
        await interaction.followup.send(f"Added to queue: **{title}**")
    except Exception as e:
        await interaction.followup.send(f"Couldn't play that source: {e}")


@bot.tree.command(name="radio", description="Play a direct radio stream URL in your voice channel.")
async def radio(interaction: discord.Interaction, stream_url: str):
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
    if not stream_url.startswith(("http://", "https://")):
        return await interaction.response.send_message("Provide a direct stream URL.", ephemeral=True)
    await interaction.response.defer()
    vc = interaction.guild.voice_client or await interaction.user.voice.channel.connect()
    if vc.is_playing(): vc.stop()
    vc.play(discord.FFmpegPCMAudio(stream_url, **ffmpeg_opts))
    await interaction.followup.send("Radio stream started.")


@bot.tree.command(name="skip", description="Skip the current music track.")
async def skip(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and vc.is_playing():
        vc.stop()
        await interaction.response.send_message("Skipped.")
    else:
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)


@bot.tree.command(name="stop", description="Stop music and clear the queue.")
async def stop(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    music_queues[interaction.guild_id] = []
    if vc:
        vc.stop()
        await vc.disconnect()
    await interaction.response.send_message("Music stopped and queue cleared.")


@bot.tree.command(name="queue", description="Show the music queue.")
async def queue(interaction: discord.Interaction):
    q = music_queues.get(interaction.guild_id, [])
    await interaction.response.send_message(f"Queued tracks: **{len(q)}**")


# ---------- Moderation and utility commands ----------

@bot.tree.command(name="warn", description="Warn a member and save the warning.")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await require_staff(interaction): return
    db.execute("INSERT INTO warns(guild_id,user_id,moderator_id,reason,created_at) VALUES(?,?,?,?,?)",
               (interaction.guild_id, member.id, interaction.user.id, reason,
                dt.datetime.now(dt.timezone.utc).isoformat()))
    db.commit()
    await interaction.response.send_message(f"{member.mention} warned: {reason}")
    await log_event(interaction.guild, "Member warned", f"{member.mention}: {reason}")


@bot.tree.command(name="warnings", description="Show a member's saved warnings.")
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute("SELECT reason,created_at FROM warns WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
                      (interaction.guild_id, member.id)).fetchall()
    await interaction.response.send_message("\n".join(
        f"• {r['reason']} — {r['created_at'][:10]}" for r in rows) or "No warnings found.",
        ephemeral=True)


@bot.tree.command(name="clear", description="Delete up to 100 recent messages.")
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not await require_staff(interaction): return
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)


@bot.tree.command(name="kick", description="Kick a member.")
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await require_staff(interaction): return
    await member.kick(reason=reason)
    await interaction.response.send_message(f"Kicked {member}.")
    await log_event(interaction.guild, "Member kicked", f"{member} — {reason}")


@bot.tree.command(name="ban", description="Ban a member.")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await require_staff(interaction): return
    await member.ban(reason=reason)
    await interaction.response.send_message(f"Banned {member}.")
    await log_event(interaction.guild, "Member banned", f"{member} — {reason}")


@bot.tree.command(name="timeout", description="Timeout a member for a duration such as 10m or 2h.")
async def timeout(interaction: discord.Interaction, member: discord.Member, duration: str, reason: str = "No reason provided"):
    if not await require_staff(interaction): return
    try: seconds = parse_duration(duration)
    except ValueError as e: return await interaction.response.send_message(str(e), ephemeral=True)
    if seconds > 28 * 86400:
        return await interaction.response.send_message("Discord timeouts cannot exceed 28 days.", ephemeral=True)
    await member.timeout(dt.timedelta(seconds=seconds), reason=reason)
    await interaction.response.send_message(f"Timed out {member.mention} for {duration}.")


@bot.tree.command(name="untimeout", description="Remove a member's timeout.")
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    if not await require_staff(interaction): return
    await member.timeout(None)
    await interaction.response.send_message(f"Removed timeout from {member.mention}.")


@bot.tree.command(name="lock", description="Lock the current text channel.")
async def lock(interaction: discord.Interaction):
    if not await require_staff(interaction): return
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=False)
    await interaction.response.send_message("Channel locked.")


@bot.tree.command(name="unlock", description="Unlock the current text channel.")
async def unlock(interaction: discord.Interaction):
    if not await require_staff(interaction): return
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=None)
    await interaction.response.send_message("Channel unlocked.")


@bot.tree.command(name="slowmode", description="Set channel slowmode in seconds.")
async def slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    if not await require_staff(interaction): return
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(f"Slowmode set to {seconds} seconds.")


@bot.tree.command(name="announce", description="Send an announcement to a channel.")
async def announce(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    if not await require_staff(interaction): return
    await channel.send(message)
    await interaction.response.send_message("Announcement sent.", ephemeral=True)


@bot.tree.command(name="say", description="Make DANGER send a message in this channel.")
async def say(interaction: discord.Interaction, message: str):
    if not await require_staff(interaction): return
    await interaction.response.send_message("Sent.", ephemeral=True)
    await interaction.channel.send(message)


@bot.tree.command(name="embed", description="Send a simple embed.")
async def embed(interaction: discord.Interaction, title: str, description: str):
    if not await require_staff(interaction): return
    await interaction.channel.send(embed=discord.Embed(title=title, description=description,
                                                        color=discord.Color.blurple()))
    await interaction.response.send_message("Embed sent.", ephemeral=True)


@bot.tree.command(name="poll", description="Create a yes/no poll.")
async def poll(interaction: discord.Interaction, question: str):
    msg = await interaction.channel.send(f"📊 **{question}**")
    await msg.add_reaction("👍")
    await msg.add_reaction("👎")
    await interaction.response.send_message("Poll created.", ephemeral=True)


@bot.tree.command(name="userinfo", description="Show information about a member.")
async def userinfo(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    e = discord.Embed(title=str(member), color=discord.Color.blurple())
    e.add_field(name="ID", value=member.id)
    e.add_field(name="Joined", value=discord.utils.format_dt(member.joined_at, "R") if member.joined_at else "Unknown")
    e.add_field(name="Created", value=discord.utils.format_dt(member.created_at, "R"))
    e.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=e)


@bot.tree.command(name="serverinfo", description="Show information about this server.")
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    e = discord.Embed(title=g.name, color=discord.Color.blurple())
    e.add_field(name="Members", value=g.member_count or "Unknown")
    e.add_field(name="Owner", value=f"<@{g.owner_id}>")
    e.add_field(name="Created", value=discord.utils.format_dt(g.created_at, "D"))
    if g.icon: e.set_thumbnail(url=g.icon.url)
    await interaction.response.send_message(embed=e)


@bot.tree.command(name="avatar", description="Show a member's avatar.")
async def avatar(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    e = discord.Embed(title=f"{member.display_name}'s avatar")
    e.set_image(url=member.display_avatar.url)
    await interaction.response.send_message(embed=e)


@bot.tree.command(name="ping", description="Check DANGER's latency.")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! `{round(bot.latency*1000)} ms`")


@bot.tree.command(name="botinfo", description="Show DANGER bot information.")
async def botinfo(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"**DANGER** | discord.py {discord.__version__} | Servers: {len(bot.guilds)} | "
        f"Uptime: {int(time.time()-started_at)} seconds")


@bot.tree.command(name="help", description="Show the main DANGER command groups.")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**DANGER commands**\n"
        "Setup: `/setupwelcome`, `/setlogs`, `/setautomod`, `/setticket`, `/setmodrole`, `/setstatus`\n"
        "Panels: `/rolepanel`, `/ticketpanel`, `/verifypanel`, `/applicationpanel`\n"
        "Roblox: `/verifysetup`, `/verifycheck`\n"
        "Levels: `/rank`, `/leaderboard`\n"
        "Giveaways: `/giveaway`\n"
        "Music: `/play`, `/radio`, `/skip`, `/stop`, `/queue`\n"
        "Moderation: `/warn`, `/warnings`, `/clear`, `/kick`, `/ban`, `/timeout`, `/untimeout`, `/lock`, `/unlock`, `/slowmode`\n"
        "Utilities: `/ping`, `/userinfo`, `/serverinfo`, `/avatar`, `/poll`, `/announce`, `/embed`, `/ip`, `/status`",
        ephemeral=True)


# Extra everyday commands to bring the bot's command library to 60+.
# These are real working lightweight utilities, not copied source code.
async def generic_utility(interaction: discord.Interaction):
    name = interaction.command.name if interaction.command else "command"
    responses = {
        "coinflip": lambda: random.choice(["Heads", "Tails"]),
        "dice": lambda: f"You rolled **{random.randint(1,6)}**.",
        "choose": lambda: "Use `/choose` with two choices.",
        "8ball": lambda: random.choice(["Yes.", "No.", "Maybe.", "Definitely.", "Ask again later."]),
        "membercount": lambda: f"This server has **{interaction.guild.member_count}** members.",
        "rolecount": lambda: f"This server has **{len(interaction.guild.roles)}** roles.",
        "channelcount": lambda: f"This server has **{len(interaction.guild.channels)}** channels.",
        "uptime": lambda: f"DANGER has been online for **{int(time.time()-started_at)} seconds**.",
        "servercreated": lambda: discord.utils.format_dt(interaction.guild.created_at, "F"),
        "botinvite": lambda: f"https://discord.com/oauth2/authorize?client_id={bot.user.id}&permissions=8&scope=bot%20applications.commands",
    }
    await interaction.response.send_message(str(responses[name]()))


def add_simple_command(name: str, description: str):
    async def callback(interaction: discord.Interaction):
        await generic_utility(interaction)
    callback.__name__ = f"cmd_{name.replace('-', '_')}"
    bot.tree.add_command(app_commands.Command(name=name, description=description, callback=callback))


for _name, _desc in [
    ("coinflip", "Flip a coin."), ("dice", "Roll a six-sided die."),
    ("8ball", "Ask the magic 8-ball."), ("membercount", "Show member count."),
    ("rolecount", "Show role count."), ("channelcount", "Show channel count."),
    ("uptime", "Show bot uptime."), ("servercreated", "Show server creation date."),
    ("botinvite", "Get DANGER's invite link."),
]:
    add_simple_command(_name, _desc)


# Commands with user-supplied arguments.
@bot.tree.command(name="choose", description="Choose randomly between two options.")
async def choose(interaction: discord.Interaction, option_one: str, option_two: str):
    await interaction.response.send_message(f"🎯 I choose: **{random.choice([option_one, option_two])}**")


@bot.tree.command(name="remind", description="Set a reminder in this channel (duration like 10m or 2h).")
async def remind(interaction: discord.Interaction, duration: str, reminder: str):
    try: seconds = parse_duration(duration)
    except ValueError as e: return await interaction.response.send_message(str(e), ephemeral=True)
    if seconds > 7 * 86400:
        return await interaction.response.send_message("Maximum reminder is 7 days.", ephemeral=True)
    await interaction.response.send_message(f"I'll remind you in {duration}.", ephemeral=True)
    await asyncio.sleep(seconds)
    try: await interaction.user.send(f"⏰ Reminder from **{interaction.guild.name}**: {reminder}")
    except discord.Forbidden: pass


@bot.tree.command(name="nickname", description="Change a member's nickname.")
async def nickname(interaction: discord.Interaction, member: discord.Member, nickname: str):
    if not await require_staff(interaction): return
    await member.edit(nick=nickname)
    await interaction.response.send_message(f"Nickname updated for {member.mention}.")


@bot.tree.command(name="roleadd", description="Give a role to a member.")
async def roleadd(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if not await require_staff(interaction): return
    await member.add_roles(role)
    await interaction.response.send_message(f"Added {role.mention} to {member.mention}.")


@bot.tree.command(name="roleremove", description="Remove a role from a member.")
async def roleremove(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if not await require_staff(interaction): return
    await member.remove_roles(role)
    await interaction.response.send_message(f"Removed {role.mention} from {member.mention}.")


@bot.tree.command(name="unban", description="Unban a user by their Discord ID.")
async def unban(interaction: discord.Interaction, user_id: str):
    if not await require_staff(interaction): return
    try: user = await bot.fetch_user(int(user_id))
    except Exception: return await interaction.response.send_message("Invalid user ID.", ephemeral=True)
    await interaction.guild.unban(user)
    await interaction.response.send_message(f"Unbanned {user}.")


@bot.tree.command(name="purgeuser", description="Delete recent messages from one member.")
async def purgeuser(interaction: discord.Interaction, member: discord.Member,
                    amount: app_commands.Range[int, 1, 100] = 20):
    if not await require_staff(interaction): return
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount,
        check=lambda m: m.author.id == member.id, bulk=True)
    await interaction.followup.send(f"Removed {len(deleted)} messages by {member.mention}.", ephemeral=True)


@bot.tree.command(name="memberjoined", description="Show when a member joined.")
async def memberjoined(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    await interaction.response.send_message(
        f"{member.mention} joined " + (discord.utils.format_dt(member.joined_at, "R") if member.joined_at else "at an unknown time") + ".")


@bot.tree.command(name="sayembed", description="Send an embed with a title and message.")
async def sayembed(interaction: discord.Interaction, title: str, message: str):
    if not await require_staff(interaction): return
    await interaction.channel.send(embed=discord.Embed(title=title, description=message,
                                                        color=discord.Color.dark_teal()))
    await interaction.response.send_message("Embed posted.", ephemeral=True)


@bot.tree.command(name="userinfoid", description="Look up a user by Discord ID.")
async def userinfoid(interaction: discord.Interaction, user_id: str):
    try: user = await bot.fetch_user(int(user_id))
    except Exception: return await interaction.response.send_message("User not found.", ephemeral=True)
    await interaction.response.send_message(f"**{user}**\nID: `{user.id}`\nCreated: {discord.utils.format_dt(user.created_at, 'F')}")


@bot.tree.command(name="emojilist", description="List the server's custom emojis.")
async def emojilist(interaction: discord.Interaction):
    names = [str(e) for e in interaction.guild.emojis[:50]]
    await interaction.response.send_message(" ".join(names) if names else "No custom emojis.")


@bot.tree.command(name="roleinfo", description="Show information about a role.")
async def roleinfo(interaction: discord.Interaction, role: discord.Role):
    await interaction.response.send_message(
        f"**{role.name}**\nID: `{role.id}`\nMembers: {len(role.members)}\n"
        f"Color: `{role.color}`\nMentionable: {role.mentionable}\nPosition: {role.position}")


@bot.tree.command(name="channelinfo", description="Show information about this channel.")
async def channelinfo(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"**{interaction.channel.name}**\nID: `{interaction.channel.id}`\n"
        f"Created: {discord.utils.format_dt(interaction.channel.created_at, 'F')}")


@bot.tree.command(name="support", description="Show DANGER support information.")
async def support(interaction: discord.Interaction):
    await interaction.response.send_message("For help, ask a server administrator or open a ticket with `/ticketpanel`.")


@bot.tree.command(name="randomnumber", description="Pick a random number between two numbers.")
async def randomnumber(interaction: discord.Interaction, minimum: int, maximum: int):
    if minimum > maximum:
        return await interaction.response.send_message("Minimum must be less than maximum.", ephemeral=True)
    await interaction.response.send_message(f"🎲 **{random.randint(minimum, maximum)}**")


@bot.tree.command(name="pollmulti", description="Create a poll with up to five options separated by |.")
async def pollmulti(interaction: discord.Interaction, question: str, options: str):
    choices = [x.strip() for x in options.split("|") if x.strip()][:5]
    if len(choices) < 2:
        return await interaction.response.send_message("Give at least two options separated by `|`.", ephemeral=True)
    emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    msg = await interaction.channel.send("📊 **" + question + "**\n" +
                                         "\n".join(f"{emojis[i]} {x}" for i, x in enumerate(choices)))
    for emoji in emojis[:len(choices)]: await msg.add_reaction(emoji)
    await interaction.response.send_message("Poll created.", ephemeral=True)


@bot.tree.command(name="servericon", description="Show the server icon.")
async def servericon(interaction: discord.Interaction):
    if interaction.guild.icon:
        e = discord.Embed(title=f"{interaction.guild.name} icon")
        e.set_image(url=interaction.guild.icon.url)
        await interaction.response.send_message(embed=e)
    else:
        await interaction.response.send_message("This server has no icon.")


@bot.tree.command(name="memberroles", description="List a member's roles.")
async def memberroles(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    roles = [r.mention for r in member.roles if r != interaction.guild.default_role]
    await interaction.response.send_message(", ".join(roles) if roles else "No roles.")


@bot.tree.command(name="rolecreate", description="Create a role.")
async def rolecreate(interaction: discord.Interaction, name: str):
    if not await require_staff(interaction): return
    role = await interaction.guild.create_role(name=name, reason=f"Created by {interaction.user}")
    await interaction.response.send_message(f"Created {role.mention}.")


@bot.tree.command(name="channelcreate", description="Create a text channel.")
async def channelcreate(interaction: discord.Interaction, name: str):
    if not await require_staff(interaction): return
    channel = await interaction.guild.create_text_channel(name=name)
    await interaction.response.send_message(f"Created {channel.mention}.")


@bot.tree.command(name="channeldelete", description="Delete the current channel.")
async def channeldelete(interaction: discord.Interaction):
    if not await require_staff(interaction): return
    await interaction.response.send_message("Deleting this channel in 3 seconds.", ephemeral=True)
    await asyncio.sleep(3)
    await interaction.channel.delete(reason=f"Requested by {interaction.user}")


@bot.tree.command(name="nicknameclear", description="Clear a member's nickname.")
async def nicknameclear(interaction: discord.Interaction, member: discord.Member):
    if not await require_staff(interaction): return
    await member.edit(nick=None)
    await interaction.response.send_message(f"Cleared nickname for {member.mention}.")


@bot.tree.command(name="serverboosts", description="Show server boost level and count.")
async def serverboosts(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"Boost level: **{interaction.guild.premium_tier}** | Boosts: **{interaction.guild.premium_subscription_count}**")


@bot.tree.command(name="created", description="Show when your Discord account was created.")
async def created(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    member = member or interaction.user
    await interaction.response.send_message(f"{member.mention} account created {discord.utils.format_dt(member.created_at, 'F')}.")


@bot.tree.command(name="hug", description="Send a friendly hug to a member.")
async def hug(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.send_message(f"🫂 {interaction.user.mention} gives {member.mention} a hug!")


@bot.tree.command(name="highfive", description="High-five a member.")
async def highfive(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.send_message(f"🙌 {interaction.user.mention} high-fives {member.mention}!")


@bot.tree.command(name="ship", description="Calculate a silly compatibility score.")
async def ship(interaction: discord.Interaction, first: discord.Member, second: discord.Member):
    score = random.randint(0, 100)
    await interaction.response.send_message(f"💞 {first.mention} + {second.mention}: **{score}%** (just for fun).")


@bot.tree.command(name="quote", description="Post a quote.")
async def quote_command(interaction: discord.Interaction, text: str, author: str = "Unknown"):
    await interaction.response.send_message(embed=discord.Embed(description=f"“{text}”",
                                                                  color=discord.Color.blurple()).set_footer(text=f"— {author}"))


@bot.tree.command(name="remindme", description="Create a reminder (same as /remind).")
async def remindme(interaction: discord.Interaction, duration: str, text: str):
    try: seconds = parse_duration(duration)
    except ValueError as e: return await interaction.response.send_message(str(e), ephemeral=True)
    if seconds > 604800: return await interaction.response.send_message("Maximum is 7 days.", ephemeral=True)
    await interaction.response.send_message("Reminder saved; I'll DM you.", ephemeral=True)
    await asyncio.sleep(seconds)
    try: await interaction.user.send(f"⏰ Reminder: {text}")
    except discord.Forbidden: pass


@bot.tree.command(name="rules", description="Show the configured server rules.")
async def rules(interaction: discord.Interaction):
    rules_text = setting(interaction.guild_id, "rules_text", "No rules have been configured yet.")
    await interaction.response.send_message(str(rules_text), ephemeral=True)


@bot.tree.command(name="setrules", description="Set the text shown by /rules.")
async def setrules(interaction: discord.Interaction, text: str):
    if not await require_staff(interaction): return
    set_setting(interaction.guild_id, "rules_text", text)
    await interaction.response.send_message("Rules saved.", ephemeral=True)


# ---------- Risky-permission audit (reports; does not silently alter server settings) ----------

@bot.tree.command(name="securityaudit", description="Report risky roles and channel permission settings.")
async def securityaudit(interaction: discord.Interaction):
    if not await require_staff(interaction): return
    risky = [r for r in interaction.guild.roles if r.permissions.administrator and r != interaction.guild.default_role]
    lines = [f"• Admin role: **{r.name}** (`{r.id}`)" for r in risky]
    everyone = interaction.guild.default_role.permissions
    if everyone.administrator: lines.append("• @everyone has Administrator permission.")
    await interaction.response.send_message(
        "**Security audit**\n" + ("\n".join(lines) if lines else "No obvious risky Administrator roles found.") +
        "\n\nDANGER reports risky settings; it does not automatically rewrite server permissions.",
        ephemeral=True)


# ---------- Minimal dashboard health page ----------

def start_dashboard():
    if not Flask:
        log.warning("Flask not installed; dashboard disabled.")
        return
    app = Flask("danger_dashboard")

    @app.get("/")
    def home():
        return ("<html><head><title>DANGER Dashboard</title></head><body "
                "style='font-family:Arial;max-width:700px;margin:50px auto'>"
                "<h1>🛡️ DANGER Bot</h1><p>Dashboard service is online.</p>"
                "<p>This starter dashboard exposes health only. It does not offer Discord OAuth "
                "or server configuration controls.</p><p><a href='/health'>Health JSON</a></p></body></html>")

    @app.get("/health")
    def health():
        return jsonify({"status": "online", "bot_connected": bot.is_ready(),
                        "servers": len(bot.guilds), "uptime_seconds": int(time.time()-started_at)})

    Thread(target=lambda: app.run(host="0.0.0.0", port=DASHBOARD_PORT,
                                  debug=False, use_reloader=False), daemon=True).start()


async def main():
    if not TOKEN:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable. Add it to your host's Secrets/Variables.")
    init_db()
    start_dashboard()
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
