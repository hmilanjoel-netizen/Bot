import asyncio
import html
import json
import os
import secrets
import smtplib
from email.message import EmailMessage
from pathlib import Path

import discord
from aiohttp import web
from discord import app_commands

try:  # optional: Token aus einer .env-Datei laden
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

TOKEN = os.getenv("DISCORD_TOKEN")
DATA_FILE = Path("data.json")

# ------------------------------------------------------------------ E-Mail-Freigabe
OWNER_EMAIL = os.getenv("OWNER_EMAIL")  # hierhin geht die Bestätigungs-Mail
SMTP_HOST = os.getenv("SMTP_HOST")  # z. B. smtp.gmail.com
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://localhost:8080").rstrip("/")  # unter dieser Adresse ist der Bot erreichbar
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
EMAIL_APPROVAL = all([OWNER_EMAIL, SMTP_HOST, SMTP_USER, SMTP_PASSWORD])  # ohne diese Werte: keine Freigabe nötig

# Rechte, die der Bot beim Einladen bekommt
INVITE_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    read_message_history=True,
    manage_roles=True,  # nötig für /uprank und /downrank
)


def invite_url() -> str:
    return discord.utils.oauth_url(
        client.application_id,
        permissions=INVITE_PERMISSIONS,
        scopes=("bot", "applications.commands"),
    )

# ------------------------------------------------------------------ Speicher
data = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}


def save():
    DATA_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def cfg(guild_id: int) -> dict:
    c = data.setdefault(str(guild_id), {})
    c.setdefault("log_channel", None)
    c.setdefault("team_channel", None)
    c.setdefault("team_message", None)
    c.setdefault("ladder", [])  # Rollen-IDs, HÖCHSTER Rang zuerst (Reihenfolge von /rang add)
    c.setdefault("high_team_role", None)  # Gruppen-Rolle "High Team"
    c.setdefault("inhaber_role", None)  # Gruppen-Rolle "Inhaber Ebene"
    c.setdefault("high_team_from", None)  # niedrigster Rang, ab dem High Team gilt
    c.setdefault("inhaber_from", None)  # niedrigster Rang, ab dem Inhaber Ebene gilt
    return c


def ladder_low_to_high(guild_id: int) -> list[int]:
    return list(reversed(cfg(guild_id)["ladder"]))


def caller_role_ids(c: dict) -> set[int]:
    return {r for r in (c["high_team_role"], c["inhaber_role"]) if r}


# ------------------------------------------------------------------ Freigabe
def approved() -> list:
    return data.setdefault("_approved", [])


def pending() -> dict:
    return data.setdefault("_pending", {})  # token -> guild_id


def is_approved(guild_id: int) -> bool:
    return (not EMAIL_APPROVAL) or guild_id in approved()


def _send_mail_sync(subject: str, body: str):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = OWNER_EMAIL
    msg.set_content(body)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
        smtp.starttls()
        smtp.login(SMTP_USER, SMTP_PASSWORD)
        smtp.send_message(msg)


async def request_approval(guild: discord.Guild):
    """Schickt dir eine Mail, ob der Bot auf diesem Server bleiben darf."""
    if not EMAIL_APPROVAL or is_approved(guild.id) or guild.id in pending().values():
        return
    token = secrets.token_urlsafe(32)
    pending()[token] = guild.id
    save()

    body = (
        "Der Bot wurde auf einen neuen Server eingeladen:\n\n"
        f"Name: {guild.name}\n"
        f"ID: {guild.id}\n"
        f"Mitglieder: {guild.member_count}\n"
        f"Server-Besitzer: {guild.owner} ({guild.owner_id})\n\n"
        "Bestätigen oder ablehnen:\n"
        f"{PUBLIC_URL}/approve/{token}\n\n"
        "Solange du nicht bestätigst, reagiert der Bot dort auf keinen Befehl. "
        "Bei Ablehnung verlässt er den Server."
    )
    try:
        await asyncio.to_thread(_send_mail_sync, f"Bot-Anfrage: {guild.name}", body)
        print(f"Freigabe-Mail für {guild.name} ({guild.id}) gesendet.")
    except Exception as e:
        print(f"❌ Mail konnte nicht gesendet werden: {e!r}")

    ch = guild.system_channel
    if ch and ch.permissions_for(guild.me).send_messages:
        try:
            await ch.send("⏳ Der Bot wartet auf die Freigabe durch seinen Betreiber.")
        except discord.HTTPException:
            pass


# ------------------------------------------------------------------ Mini-Webserver für den Bestätigungs-Link
def _page(text: str) -> web.Response:
    return web.Response(
        text=f"<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<body style='font-family:sans-serif;max-width:480px;margin:60px auto;padding:0 16px'>{text}</body>",
        content_type="text/html",
    )


async def web_show(request: web.Request):
    token = request.match_info["token"]
    gid = pending().get(token)
    if gid is None:
        return _page("<h2>Link ungültig oder schon benutzt.</h2>")
    guild = client.get_guild(gid)
    name = html.escape(guild.name) if guild else str(gid)
    return _page(
        f"<h2>Bot auf „{name}“ zulassen?</h2>"
        f"<form method='post' action='/approve/{token}' style='display:inline'>"
        "<button style='padding:10px 18px'>✅ Bestätigen</button></form> "
        f"<form method='post' action='/deny/{token}' style='display:inline'>"
        "<button style='padding:10px 18px'>❌ Ablehnen</button></form>"
    )


async def web_approve(request: web.Request):
    gid = pending().pop(request.match_info["token"], None)
    if gid is None:
        return _page("<h2>Link ungültig oder schon benutzt.</h2>")
    if gid not in approved():
        approved().append(gid)
    save()
    guild = client.get_guild(gid)
    if guild:
        schedule_teamlist_update(guild)
    return _page("<h2>✅ Bestätigt. Der Bot ist jetzt auf dem Server aktiv.</h2>")


async def web_deny(request: web.Request):
    gid = pending().pop(request.match_info["token"], None)
    if gid is None:
        return _page("<h2>Link ungültig oder schon benutzt.</h2>")
    save()
    guild = client.get_guild(gid)
    if guild:
        await guild.leave()
    return _page("<h2>❌ Abgelehnt. Der Bot hat den Server verlassen.</h2>")


async def start_webserver():
    app = web.Application()
    app.router.add_get("/approve/{token}", web_show)
    app.router.add_post("/approve/{token}", web_approve)
    app.router.add_post("/deny/{token}", web_deny)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
    print(f"Freigabe-Webserver läuft auf Port {WEB_PORT}")


# ------------------------------------------------------------------ Bot
intents = discord.Intents.default()
intents.members = True  # im Developer Portal aktivieren!


class ApprovalTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None or is_approved(interaction.guild_id):
            return True
        await interaction.response.send_message(
            "⏳ Der Bot ist auf diesem Server noch nicht freigegeben.", ephemeral=True
        )
        return False


class TeamBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = ApprovalTree(self)

    async def setup_hook(self):
        await self.tree.sync()
        if EMAIL_APPROVAL:
            await start_webserver()


client = TeamBot()
tree = client.tree


@client.event
async def on_ready():
    # Erster Start mit Freigabe-System: bereits vorhandene Server gelten als freigegeben
    if "_approved" not in data:
        data["_approved"] = [g.id for g in client.guilds]
        save()
    for g in client.guilds:
        if not is_approved(g.id):
            await request_approval(g)
            continue
        if not g.chunked:
            await g.chunk()
    print(f"Eingeloggt als {client.user}")
    print(f"Einladungs-Link: {invite_url()}")


@client.event
async def on_guild_join(guild: discord.Guild):
    await request_approval(guild)


# ------------------------------------------------------------------ Teamliste
def build_teamlist_embeds(guild: discord.Guild) -> list[discord.Embed]:
    sections = []
    if not cfg(guild.id)["ladder"]:
        return [discord.Embed(title="👥 Teamliste", description="Noch keine Ränge eingerichtet. Nutze `/rang add`.", color=discord.Color.blurple())]
    for role_id in cfg(guild.id)["ladder"]:  # höchster Rang zuerst
        role = guild.get_role(role_id)
        if role is None or not role.members:
            continue
        mentions = "\n".join(m.mention for m in role.members)
        sections.append(f"**{role.name}** ({len(role.members)})\n{mentions}")

    if not sections:
        return [discord.Embed(title="👥 Teamliste", description="Keine Teammitglieder gefunden.", color=discord.Color.blurple())]

    pages, current = [], ""
    for s in sections:
        if current and len(current) + len(s) + 2 > 3900:
            pages.append(current)
            current = ""
        current += ("\n\n" if current else "") + s
    pages.append(current)

    embeds = []
    for i, text in enumerate(pages[:10]):
        e = discord.Embed(description=text, color=discord.Color.blurple())
        if i == 0:
            e.title = f"👥 Teamliste – {guild.name}"
        if i == len(pages[:10]) - 1:
            e.timestamp = discord.utils.utcnow()
            e.set_footer(text="Zuletzt aktualisiert")
        embeds.append(e)
    return embeds


async def update_teamlist(guild: discord.Guild):
    c = cfg(guild.id)
    channel = guild.get_channel(c["team_channel"]) if c["team_channel"] else None
    if channel is None:
        return
    embeds = build_teamlist_embeds(guild)
    try:
        if c["team_message"]:
            try:
                msg = await channel.fetch_message(c["team_message"])
                await msg.edit(embeds=embeds)
                return
            except discord.NotFound:
                pass
        msg = await channel.send(embeds=embeds)
        c["team_message"] = msg.id
        save()
    except discord.HTTPException as e:
        print(f"Teamliste konnte nicht aktualisiert werden: {e}")


_pending: dict[int, asyncio.Task] = {}


def schedule_teamlist_update(guild: discord.Guild):
    """Fasst viele Änderungen kurz hintereinander zu einem Update zusammen."""
    if guild.id in _pending or not is_approved(guild.id):
        return

    async def run():
        await asyncio.sleep(5)
        _pending.pop(guild.id, None)
        await update_teamlist(guild)

    _pending[guild.id] = asyncio.create_task(run())


@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    b = {r.id for r in before.roles}
    a = {r.id for r in after.roles}
    c = cfg(after.guild.id)
    changed = (a ^ b) & (set(c["ladder"]) | caller_role_ids(c))
    if changed:
        schedule_teamlist_update(after.guild)


@client.event
async def on_member_remove(member: discord.Member):
    schedule_teamlist_update(member.guild)


# ------------------------------------------------------------------ Rang ändern
def highest_rank_index(member: discord.Member, ladder_ids: list[int]) -> int:
    ids = {r.id for r in member.roles}
    idx = -1
    for i, rid in enumerate(ladder_ids):
        if rid in ids:
            idx = i
    return idx


async def change_rank(
    interaction: discord.Interaction,
    user: discord.Member,
    anzahl: int,
    grund: str,
    unterschriften: list[discord.Member],
    up: bool,
):
    guild = interaction.guild
    c = cfg(guild.id)

    # Berechtigung: High Team / Inhaber Ebene (falls eingestellt) oder "Server verwalten"
    allowed = any(r.id in caller_role_ids(c) for r in interaction.user.roles) or interaction.user.guild_permissions.manage_guild
    if not allowed:
        return await interaction.response.send_message(
            "Diesen Command darf nur das High Team oder die Inhaber Ebene benutzen.", ephemeral=True
        )

    ladder_ids = ladder_low_to_high(guild.id)
    if not ladder_ids:
        return await interaction.response.send_message(
            "❌ Es sind noch keine Ränge eingerichtet. Nutze `/rang add` (beginne mit dem höchsten Rang).", ephemeral=True
        )

    log_channel = guild.get_channel(c["log_channel"]) if c["log_channel"] else None
    if log_channel is None:
        return await interaction.response.send_message(
            "❌ Es ist noch kein Log-Kanal gesetzt. Nutze `/channel set`.", ephemeral=True
        )

    if not isinstance(user, discord.Member):
        return await interaction.response.send_message("❌ Die Person ist nicht auf dem Server.", ephemeral=True)

    idx = highest_rank_index(user, ladder_ids)
    if idx == -1:
        return await interaction.response.send_message(
            "Die Person hat keine Rang-Rolle, die " + ("befördert" if up else "herabgestuft") + " werden könnte.",
            ephemeral=True,
        )

    new_idx = idx + anzahl if up else idx - anzahl
    if up and new_idx > len(ladder_ids) - 1:
        room = len(ladder_ids) - 1 - idx
        return await interaction.response.send_message(
            f"So viele Ränge geht es nicht nach oben. Bei dieser Person sind höchstens {room} möglich.", ephemeral=True
        )
    if not up and new_idx < 0:
        return await interaction.response.send_message(
            f"So viele Ränge geht es nicht nach unten. Bei dieser Person sind höchstens {idx} möglich.", ephemeral=True
        )

    cur_role = guild.get_role(ladder_ids[idx])
    new_role = guild.get_role(ladder_ids[new_idx])
    high_role = guild.get_role(c["high_team_role"]) if c["high_team_role"] else None
    inh_role = guild.get_role(c["inhaber_role"]) if c["inhaber_role"] else None
    if cur_role is None or new_role is None:
        return await interaction.response.send_message("❌ Eine der Rang-Rollen existiert nicht mehr.", ephemeral=True)

    def tier(key: str):
        return ladder_ids.index(c[key]) if c[key] in ladder_ids else None

    high_from, inh_from = tier("high_team_from"), tier("inhaber_from")

    # Welche Zusatz-Rollen müssen geändert werden?
    to_add, to_remove = [new_role], [cur_role]
    if up:
        if high_from is not None and new_idx >= high_from and high_role:
            to_add.append(high_role)
        if inh_from is not None and new_idx >= inh_from and inh_role:
            to_add.append(inh_role)
    else:
        if high_from is not None and idx >= high_from and new_idx < high_from and high_role:
            to_remove.append(high_role)
        if inh_from is not None and idx >= inh_from and new_idx < inh_from and inh_role:
            to_remove.append(inh_role)

    # Hierarchie prüfen
    for r in to_add + to_remove:
        if r >= guild.me.top_role:
            return await interaction.response.send_message(
                f"❌ Die Rolle **{r.name}** liegt über oder gleich meiner höchsten Rolle. Schiebe die Bot-Rolle weiter nach oben.",
                ephemeral=True,
            )

    await interaction.response.defer(ephemeral=True)
    reason = f"{'Uprank' if up else 'Downrank'} per /{'uprank' if up else 'downrank'} von {interaction.user}"
    try:
        await user.remove_roles(*to_remove, reason=reason)
        await user.add_roles(*to_add, reason=reason)
    except discord.Forbidden:
        return await interaction.followup.send("❌ Mir fehlt die Berechtigung, diese Rollen zu ändern.", ephemeral=True)

    sigs = " ".join(m.mention for m in unterschriften)
    header = "# ** ⬆️Up Rank⬆️ **" if up else "# ** ⬇️Down Rank⬇️ **"
    text = (
        f"{header}\n"
        f">>> ** Wer : **{user.mention}\n"
        f"** Rang : **{cur_role.name} ➜ {new_role.name}\n"
        f"** Grund : **{grund}\n"
        f"** Unterschrift : **{sigs}"
    )
    await log_channel.send(text)
    await interaction.followup.send(
        f"✅ {'Up' if up else 'Down'} Rank wurde in {log_channel.mention} gepostet.", ephemeral=True
    )
    schedule_teamlist_update(guild)


def sigs(*members):
    return [m for m in members if m is not None]


@tree.command(name="uprank", description="Befördert eine Person um 1 oder mehrere Ränge")
@app_commands.describe(
    user="Wer",
    anzahl="Um wie viele Ränge",
    grund="Grund",
    unterschrift="Unterschrift",
    unterschrift2="Zweite Unterschrift (optional)",
    unterschrift3="Dritte Unterschrift (optional)",
)
@app_commands.guild_only()
async def uprank(
    interaction: discord.Interaction,
    user: discord.Member,
    anzahl: app_commands.Range[int, 1, 100],
    grund: str,
    unterschrift: discord.Member,
    unterschrift2: discord.Member | None = None,
    unterschrift3: discord.Member | None = None,
):
    await change_rank(interaction, user, anzahl, grund, sigs(unterschrift, unterschrift2, unterschrift3), up=True)


@tree.command(name="downrank", description="Stuft eine Person um 1 oder mehrere Ränge herab")
@app_commands.describe(
    user="Wer",
    anzahl="Um wie viele Ränge",
    grund="Grund",
    unterschrift="Unterschrift",
    unterschrift2="Zweite Unterschrift (optional)",
    unterschrift3="Dritte Unterschrift (optional)",
)
@app_commands.guild_only()
async def downrank(
    interaction: discord.Interaction,
    user: discord.Member,
    anzahl: app_commands.Range[int, 1, 100],
    grund: str,
    unterschrift: discord.Member,
    unterschrift2: discord.Member | None = None,
    unterschrift3: discord.Member | None = None,
):
    await change_rank(interaction, user, anzahl, grund, sigs(unterschrift, unterschrift2, unterschrift3), up=False)


# ------------------------------------------------------------------ /teamlist
@tree.command(name="teamlist", description="Postet die Teamliste in diesen Kanal und hält sie automatisch aktuell")
@app_commands.guild_only()
async def teamlist(interaction: discord.Interaction):
    allowed = any(r.id in caller_role_ids(cfg(interaction.guild.id)) for r in interaction.user.roles) or interaction.user.guild_permissions.manage_guild
    if not allowed:
        return await interaction.response.send_message(
            "Diesen Command darf nur das High Team oder die Inhaber Ebene benutzen.", ephemeral=True
        )

    channel = interaction.channel
    perms = channel.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        return await interaction.response.send_message(
            "❌ Ich darf in diesem Kanal nicht schreiben (Nachrichten senden + Links einbetten nötig).", ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)
    c = cfg(interaction.guild.id)

    # alte Teamliste entfernen, falls es schon eine gibt
    if c["team_channel"] and c["team_message"]:
        old_channel = interaction.guild.get_channel(c["team_channel"])
        if old_channel:
            try:
                old_msg = await old_channel.fetch_message(c["team_message"])
                await old_msg.delete()
            except discord.HTTPException:
                pass

    msg = await channel.send(embeds=build_teamlist_embeds(interaction.guild))
    c["team_channel"] = channel.id
    c["team_message"] = msg.id
    save()
    await interaction.followup.send("✅ Teamliste wurde gepostet und wird ab jetzt automatisch aktualisiert.", ephemeral=True)


# ------------------------------------------------------------------ /invite
@tree.command(name="invite", description="Zeigt den Einladungs-Link für diesen Bot")
async def invite(interaction: discord.Interaction):
    await interaction.response.send_message(f"🔗 [Bot einladen]({invite_url()})", ephemeral=True)


# ------------------------------------------------------------------ /rang
rang_group = app_commands.Group(
    name="rang",
    description="Rang-Leiter einrichten",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)

STUFEN = [
    app_commands.Choice(name="Normal", value="normal"),
    app_commands.Choice(name="High Team beginnt ab diesem Rang", value="high"),
    app_commands.Choice(name="Inhaber Ebene beginnt ab diesem Rang", value="inhaber"),
]


@rang_group.command(name="add", description="Fügt einen Rang hinzu. Fang mit dem HÖCHSTEN Rang an, dann immer einen tiefer")
@app_commands.describe(
    rolle="Die Rang-Rolle (der nächstniedrigere Rang nach dem zuletzt hinzugefügten)",
    stufe="Optional: ab diesem Rang aufwärts bekommen Leute auch die Gruppen-Rolle (siehe /rang gruppen)",
)
@app_commands.choices(stufe=STUFEN)
@app_commands.checks.has_permissions(manage_guild=True)
async def rang_add(interaction: discord.Interaction, rolle: discord.Role, stufe: app_commands.Choice[str] | None = None):
    c = cfg(interaction.guild.id)
    if rolle.is_default() or rolle.managed:
        return await interaction.response.send_message("❌ Diese Rolle kann nicht als Rang verwendet werden.", ephemeral=True)
    if rolle.id in c["ladder"]:
        return await interaction.response.send_message("❌ Diese Rolle ist schon in der Rang-Leiter.", ephemeral=True)

    c["ladder"].append(rolle.id)
    note = ""
    if stufe and stufe.value == "high":
        c["high_team_from"] = rolle.id
        note = "\nHigh Team beginnt ab diesem Rang."
    elif stufe and stufe.value == "inhaber":
        c["inhaber_from"] = rolle.id
        note = "\nInhaber Ebene beginnt ab diesem Rang."
    save()

    warn = ""
    if rolle >= interaction.guild.me.top_role:
        warn = "\n⚠️ Diese Rolle liegt über meiner höchsten Rolle. Schiebe die Bot-Rolle weiter nach oben."
    n = len(c["ladder"])
    await interaction.response.send_message(
        f"✅ {rolle.mention} ist jetzt **Rang {n}** von oben.{note}\nAls Nächstes: der nächstniedrigere Rang mit `/rang add`.{warn}",
        ephemeral=True,
    )
    schedule_teamlist_update(interaction.guild)


@rang_group.command(name="list", description="Zeigt die Rang-Leiter von oben nach unten")
@app_commands.checks.has_permissions(manage_guild=True)
async def rang_list(interaction: discord.Interaction):
    c = cfg(interaction.guild.id)
    if not c["ladder"]:
        return await interaction.response.send_message("Noch keine Ränge. Starte mit `/rang add` beim höchsten Rang.", ephemeral=True)
    lines = []
    for i, rid in enumerate(c["ladder"], 1):
        r = interaction.guild.get_role(rid)
        line = f"{i}. {r.mention if r else f'(gelöschte Rolle {rid})'}"
        if rid == c["high_team_from"]:
            line += " ← High Team ab hier"
        if rid == c["inhaber_from"]:
            line += " ← Inhaber Ebene ab hier"
        lines.append(line)
    await interaction.response.send_message("\n".join(lines)[:2000], ephemeral=True)


@rang_group.command(name="remove", description="Entfernt einen Rang aus der Leiter (die Rolle selbst bleibt bestehen)")
@app_commands.describe(rolle="Der Rang, der aus der Leiter raus soll")
@app_commands.checks.has_permissions(manage_guild=True)
async def rang_remove(interaction: discord.Interaction, rolle: discord.Role):
    c = cfg(interaction.guild.id)
    if rolle.id not in c["ladder"]:
        return await interaction.response.send_message("❌ Diese Rolle ist nicht in der Rang-Leiter.", ephemeral=True)
    c["ladder"].remove(rolle.id)
    if c["high_team_from"] == rolle.id:
        c["high_team_from"] = None
    if c["inhaber_from"] == rolle.id:
        c["inhaber_from"] = None
    save()
    await interaction.response.send_message(f"✅ {rolle.mention} ist nicht mehr in der Rang-Leiter.", ephemeral=True)
    schedule_teamlist_update(interaction.guild)


@rang_group.command(name="reset", description="Leert die komplette Rang-Leiter, damit du neu anfangen kannst")
@app_commands.checks.has_permissions(manage_guild=True)
async def rang_reset(interaction: discord.Interaction):
    c = cfg(interaction.guild.id)
    c["ladder"], c["high_team_from"], c["inhaber_from"] = [], None, None
    save()
    await interaction.response.send_message("✅ Rang-Leiter geleert. Starte mit `/rang add` beim höchsten Rang.", ephemeral=True)
    schedule_teamlist_update(interaction.guild)


@rang_group.command(name="gruppen", description="Setzt die Rollen „High Team“ und „Inhaber Ebene“")
@app_commands.describe(high_team="Gruppen-Rolle High Team", inhaber="Gruppen-Rolle Inhaber Ebene")
@app_commands.checks.has_permissions(manage_guild=True)
async def rang_gruppen(
    interaction: discord.Interaction, high_team: discord.Role | None = None, inhaber: discord.Role | None = None
):
    c = cfg(interaction.guild.id)
    if high_team:
        c["high_team_role"] = high_team.id
    if inhaber:
        c["inhaber_role"] = inhaber.id
    save()
    ht = f"<@&{c['high_team_role']}>" if c["high_team_role"] else "nicht gesetzt"
    ih = f"<@&{c['inhaber_role']}>" if c["inhaber_role"] else "nicht gesetzt"
    await interaction.response.send_message(f"**High Team:** {ht}\n**Inhaber Ebene:** {ih}", ephemeral=True)


tree.add_command(rang_group)


# ------------------------------------------------------------------ /channel
channel_group = app_commands.Group(
    name="channel",
    description="Kanäle des Bots einstellen",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)


@channel_group.command(name="set", description="Setzt den Log-Kanal für Uprank/Downrank")
@app_commands.describe(kanal="Der Textkanal für den Log")
@app_commands.checks.has_permissions(manage_guild=True)
async def channel_set(interaction: discord.Interaction, kanal: discord.TextChannel):
    perms = kanal.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.send_messages):
        return await interaction.response.send_message(
            f"❌ Ich darf in {kanal.mention} nicht schreiben.", ephemeral=True
        )
    cfg(interaction.guild.id)["log_channel"] = kanal.id
    save()
    await interaction.response.send_message(f"✅ Log-Kanal ist jetzt {kanal.mention}.", ephemeral=True)


@channel_group.command(name="show", description="Zeigt den aktuell gesetzten Log-Kanal")
@app_commands.checks.has_permissions(manage_guild=True)
async def channel_show(interaction: discord.Interaction):
    c = cfg(interaction.guild.id)
    log = f"<#{c['log_channel']}>" if c["log_channel"] else "nicht gesetzt"
    await interaction.response.send_message(f"**Log:** {log}", ephemeral=True)


tree.add_command(channel_group)


# ------------------------------------------------------------------ Fehler
@tree.error
async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ Dafür brauchst du die Berechtigung **Server verwalten**."
    else:
        msg = "❌ Es ist ein Fehler aufgetreten."
        print(f"Fehler: {error!r}")
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


if not TOKEN:
    TOKEN = input("Bot-Token einfügen und Enter drücken: ").strip()
    if not TOKEN:
        raise SystemExit("❌ Ohne Token kann der Bot nicht starten.")
    with open(".env", "a", encoding="utf-8") as f:
        f.write(f"\nDISCORD_TOKEN={TOKEN}\n")
    print("Token in .env gespeichert.")

client.run(TOKEN)
