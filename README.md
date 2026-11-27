# DANGER Discord Bot

A GitHub-ready Python Discord bot starter with slash commands and SQLite persistence.

## Included systems

- Self-role button panel: `/rolepanel`
- Welcome messages and auto-role: `/setupwelcome`
- Join/leave, message edit/delete, and ban logs: `/setlogs`
- Basic anti-spam: `/setautomod`
- Private support tickets: `/setticket`, `/ticketpanel`, `/ticketclose`
- Giveaways with button entries: `/giveaway`
- Chat XP, `/rank`, `/leaderboard`
- Roblox bio verification: `/verifysetup`, `/verifypanel`, `/verifycheck`
- Applications: `/setapplications`, `/applicationpanel`
- Game server details: `/setstatus`, `/status`, `/ip`
- Music/radio: `/play`, `/radio`, `/skip`, `/stop`, `/queue`
- Moderation, utility, fun, and security-audit commands
- Basic web health page at `/` and JSON health at `/health`

## Requirements

- Python 3.10 or newer
- A Discord application and bot token
- For music: FFmpeg installed on the host, plus PyNaCl and yt-dlp (included in requirements)

## Discord Developer Portal setup

1. Open https://discord.com/developers/applications
2. Create an application named **DANGER** and add a Bot.
3. Reset/copy the bot token.
4. Under **Bot > Privileged Gateway Intents**, enable:
   - Server Members Intent
   - Message Content Intent
5. Invite the bot with the `bot` and `applications.commands` scopes.
6. Grant only the permissions it needs. Typical permissions: View Channels, Send Messages,
   Embed Links, Read Message History, Manage Messages, Manage Roles, Manage Channels,
   Moderate Members, Kick Members, Ban Members, Connect, Speak.
7. Put the bot's highest role above the roles it must assign/manage.

## GitHub upload

Upload these files to the root of your repository:

- `main.py`
- `requirements.txt`
- `.env.example`
- `README.md`
- `.gitignore`

Do not upload `.env`, your bot token, or the SQLite database.

## Run locally

```bash
python -m pip install -r requirements.txt
```

Set the token as an environment variable.

macOS/Linux:
```bash
export DISCORD_TOKEN="YOUR_TOKEN"
python main.py
```

Windows PowerShell:
```powershell
$env:DISCORD_TOKEN="YOUR_TOKEN"
python main.py
```

## Common hosting settings

- Install command: `pip install -r requirements.txt`
- Start command: `python main.py`
- Required environment variable: `DISCORD_TOKEN`
- Optional web port: `PORT` (many hosts set this automatically)

The web health page is not a full management dashboard. A real multi-server dashboard needs Discord OAuth2,
secure sessions, per-guild permission checks, and HTTPS.

## Important setup sequence

1. Run `/setupwelcome` and `/setlogs`.
2. Run `/setautomod`.
3. Run `/setticket`, then `/ticketpanel`.
4. Run `/setmodrole` as the server owner; then `/mod` can assign that role.
5. Run `/rolepanel` with role mentions or IDs separated by spaces.
6. Run `/verifysetup` with an image URL and the role to award, then `/verifypanel`.
7. Run `/setapplications`, then `/applicationpanel`.
8. Run `/setstatus` with your game server details and compatible status JSON URL if available.

## Roblox verification notes

The bot sends a one-time code beginning with `DANGER_` by DM. The member places it in the public
Description/About section of their Roblox profile and runs `/verifycheck`. The bot looks up the
username through Roblox's public user API and checks the profile description. The code expires
after 15 minutes. Roblox API availability and profile visibility can affect checks.

## Safety and limitations

- `/mod` is server-owner-only and assigns a configured moderator role. It does not give someone
  Administrator permission.
- `/securityaudit` reports risky Administrator roles; it does not silently change server permissions.
- Anti-spam is a basic message-rate detector, not a complete AutoMod replacement.
- Game player counts require a compatible JSON status endpoint; `/status` cannot infer arbitrary
  game server player counts from an IP alone.
- Music playback depends on FFmpeg, voice support, and source availability. Some websites restrict
  extraction or playback.
- SQLite data is stored in `danger.sqlite3`. Use persistent disk storage on your host if you want
  settings and XP to survive redeploys.
- This is a starter project. Test permissions and commands in a private test server first.
