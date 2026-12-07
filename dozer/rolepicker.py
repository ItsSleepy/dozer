"""Self-assign roles in servers Dozer helps run.

data/roles.json (written by the server setup script):
  {"<guild_id>": {"pick": [role_id, ...], "join": [role_id, ...]}}

  pick  roles anyone can toggle with the buttons on the #roles panel
        (buttons have custom_id "dozer:role:<role_id>", so they keep working after restarts)
  join  roles every new member gets automatically (e.g. Friends)
"""
import json
from pathlib import Path

import discord

from .audit import audit

FILE = Path(__file__).resolve().parent.parent / "data" / "roles.json"
PREFIX = "dozer:role:"


def _conf() -> dict:
    try:
        return json.loads(FILE.read_text())
    except (OSError, ValueError):
        return {}


def _allowed(guild_id: int, role_id: int) -> bool:
    return role_id in _conf().get(str(guild_id), {}).get("pick", [])


async def on_interaction(i: discord.Interaction) -> None:
    cid = (i.data or {}).get("custom_id", "") if i.type == discord.InteractionType.component else ""
    if not cid.startswith(PREFIX) or not i.guild:
        return
    try:
        role_id = int(cid[len(PREFIX):])
    except ValueError:
        return
    role = i.guild.get_role(role_id)
    if role is None and _allowed(i.guild.id, role_id):
        # a role made while the gateway was reconnecting isn't in the cache yet: ask Discord directly
        try:
            role = next((r for r in await i.guild.fetch_roles() if r.id == role_id), None)
        except discord.HTTPException:
            role = None
    if not role or not _allowed(i.guild.id, role_id):
        await i.response.send_message("That role isn't available any more.", ephemeral=True)
        return
    member = i.user if isinstance(i.user, discord.Member) else await i.guild.fetch_member(i.user.id)
    try:
        if role in member.roles:
            await member.remove_roles(role, reason="Role picker")
            msg = f"Removed **{role.name}**." + (" You won't be pinged for it any more." if role.mentionable else "")
        else:
            await member.add_roles(role, reason="Role picker")
            msg = f"Added **{role.name}**." + (" You'll get pinged when someone calls for it." if role.mentionable else "")
        audit("role_pick", guild=i.guild.name, user=str(member), role=role.name)
    except discord.Forbidden:
        msg = "I'm not allowed to change that role. Tell Isaac."
    await i.response.send_message(msg, ephemeral=True)


PALETTE = [0xE91E63, 0x9B59B6, 0x3498DB, 0x1ABC9C, 0xE67E22, 0xF1C40F, 0xFF6F91, 0x00BCD4, 0x8E44AD, 0x2ECC71, 0xFF5722, 0x5DADE2]


async def on_member_join(member: discord.Member) -> None:
    conf = _conf().get(str(member.guild.id), {})
    ids = conf.get("join", [])
    roles = [r for r in (member.guild.get_role(int(x)) for x in ids) if r]
    if conf.get("personal") and not member.bot:
        # their own role, named after them, so everyone has a name tag + colour in the member list
        try:
            own = await member.guild.create_role(name=member.display_name[:100], colour=discord.Colour(PALETTE[member.id % len(PALETTE)]),
                                                 hoist=True, mentionable=True, reason="Personal role for new member")
            roles.append(own)
        except discord.HTTPException:
            audit("error", where="personal_role", guild=member.guild.name)
    if roles and not member.bot:
        try:
            await member.add_roles(*roles, reason="New member")
            audit("join_roles", guild=member.guild.name, user=str(member), roles=[r.name for r in roles])
        except discord.Forbidden:
            audit("error", where="join_roles", guild=member.guild.name)
