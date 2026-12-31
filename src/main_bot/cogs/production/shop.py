"""Clan Shop.

Pardon, Repel Water, and name colors are powerups: they sit in inventory and
turn on later. Just One More, art requests, and Redirect Waterboards are General
items: they happen at checkout.

Postgres tables stay in the ``powerups`` schema. That schema stores powerup
charges, active effects, art requests, and waterboard redirects.
"""

import re

import asyncpg
import nextcord
from nextcord.ext import commands, tasks
import time
from datetime import datetime, time as clock_time, timezone
import pytz

from main_bot.boot_log import boot_print
from main_bot.cog_log_mixin import CogLogMixin
from main_bot.guild_settings import get_settings
from main_bot.server_configs.config import GUILD_ID

# Postgres schema for powerup charges, active effects, and art requests.
_PU = "powerups"

# Stored charges of one type. Each storable powerup has its own cap.
MAX_INVENTORY_PER_POWERUP = 3

# Executive Pardon. One charge, no stacking.
EXECUTIVE_PARDON_DURATION_HOURS = 1

# Repel Water. One charge, no stacking.
REPEL_WATER_PRICE = 750
REPEL_WATER_DURATION_SECONDS = 15 * 60
REPEL_WATER_CHALLENGE_DURATION_SECONDS = 8
REPEL_WATER_TYPE = "repel_water"

# Redirect Waterboards. The buyer takes every waterboard aimed at someone else.
# Charged per day, and only once that person accepts the offer.
REDIRECT_WATERBOARDS_TYPE = "redirect_waterboards"
REDIRECT_PRICE_PER_DAY = 1000
REDIRECT_MAX_DAYS = 30
REDIRECT_DAY_SECONDS = 24 * 60 * 60
REDIRECT_OFFER_TTL_SECONDS = 24 * 60 * 60
REDIRECT_TERMS_MAX_LENGTH = 1000
REDIRECT_UPKEEP_SECONDS = 30
_REDIRECT_ID_FOOTER = re.compile(r"Redirect ID: (\d+)")

# Fixed clock time so a restart or deploy does not post an extra reminder.
# Nextcord loops only accept fixed offsets: 19:00 UTC is noon PDT, 11 AM PST.
ART_REQUEST_REMINDER_TIME = clock_time(hour=19, tzinfo=timezone.utc)

_REPEL_MINUTES = REPEL_WATER_DURATION_SECONDS // 60
_PARDON_HOURS = EXECUTIVE_PARDON_DURATION_HOURS
_PARDON_HOUR_WORD = "hour" if _PARDON_HOURS == 1 else "hours"

CATEGORY_POWERUPS = "powerups"
CATEGORY_GENERAL = "general"

SHOP_CATEGORIES = {
    CATEGORY_POWERUPS: {
        "name": "Powerups",
        "tag": "Powerup",
        "description": "Powerups you can keep in your inventory.",
    },
    CATEGORY_GENERAL: {
        "name": "General",
        "tag": "General",
        "description": "General items that are used/activated immediately.",
    },
}

SHOP_ITEMS = {
    "executive_pardon": {
        "name": "Executive Pardon",
        "description": f"Grants immunity from the waterboard for {_PARDON_HOURS} {_PARDON_HOUR_WORD}.",
        "price": 2000,
        "duration_hours": EXECUTIVE_PARDON_DURATION_HOURS,
        "effect_type": "pardon",
        "single_active": True,
        "storable": True,
        "category": CATEGORY_POWERUPS,
    },
    REPEL_WATER_TYPE: {
        "name": "Repel Water",
        "description": (
            f"{_REPEL_MINUTES} min. Attackers must beat a challenge or get waterboarded."
        ),
        "price": REPEL_WATER_PRICE,
        "duration_hours": 0,
        "duration_seconds": REPEL_WATER_DURATION_SECONDS,
        "effect_type": "repel",
        "single_active": True,
        "storable": True,
        "category": CATEGORY_POWERUPS,
    },
    "name_color_pink": {
        "name": "Pink @ Color",
        "description": "Change your name color to Pink for 12 hours.",
        "price": 1000,
        "duration_hours": 12,
        "effect_type": "role",
        "role_name": "Pink",
        "storable": True,
        "category": CATEGORY_POWERUPS,
    },
    "name_color_blue": {
        "name": "Blue @ Color",
        "description": "Change your name color to Blue for 12 hours.",
        "price": 1000,
        "duration_hours": 12,
        "effect_type": "role",
        "role_name": "Blue",
        "storable": True,
        "category": CATEGORY_POWERUPS,
    },
    "just_one_more": {
        "name": "Just One More",
        "description": "Forces JJ3571 to play just one more game...",
        "price": 10000,
        "duration_hours": 1,
        "effect_type": "just_one_more",
        "target_user_id": 321888250136363009,  # JJ3571's user ID
        "storable": False,
        "category": CATEGORY_GENERAL,
    },
    "art_request": {
        "name": "TheGiftedNut - Art Request",
        "description": "Commission custom artwork from TheGiftedNut.",
        "price": 10000,
        "duration_hours": 0,  # Duration is irrelevant for art requests
        "effect_type": "art_request",
        "target_user_id": 220656152994643969,  # Nut's user ID
        "storable": False,
        "category": CATEGORY_GENERAL,
    },
    REDIRECT_WATERBOARDS_TYPE: {
        "name": "Redirect Waterboards",
        "description": "Take every waterboard for someone else. They must agree to the terms you send.",
        "price": REDIRECT_PRICE_PER_DAY,
        "duration_hours": 0,
        "effect_type": "redirect_waterboards",
        "storable": False,
        "category": CATEGORY_GENERAL,
        "price_unit": "day",
        "checkout_note": "You pick who, the terms, and how many days. You're only charged if they accept.",
    },
}


def items_in_category(category_id: str) -> dict:
    return {
        item_id: info
        for item_id, info in SHOP_ITEMS.items()
        if info.get("category") == category_id
    }


# Stored powerups only. General items live in SHOP_ITEMS and are not activated.
POWERUP_TYPES = items_in_category(CATEGORY_POWERUPS)


def art_request_artist_id() -> int | None:
    """Discord user who fulfills the Art Request purchase."""
    info = SHOP_ITEMS.get("art_request") or {}
    target = info.get("target_user_id")
    return int(target) if target is not None else None


def user_is_art_request_artist(user_id: int) -> bool:
    return user_id == art_request_artist_id()


def redirect_cost(days: int) -> int:
    return REDIRECT_PRICE_PER_DAY * days


def parse_redirect_days(raw: str) -> int | None:
    """Whole days from the offer form, or None when outside 1..REDIRECT_MAX_DAYS."""
    text = (raw or "").strip()
    if not text.isdigit():
        return None
    days = int(text)
    if days < 1 or days > REDIRECT_MAX_DAYS:
        return None
    return days


def _day_word(days: int) -> str:
    return "day" if days == 1 else "days"


def redirect_id_from_message(message) -> int | None:
    """Read the redirect id stored in an offer embed footer."""
    embeds = getattr(message, "embeds", None) or []
    if not embeds:
        return None
    footer = getattr(embeds[0], "footer", None)
    text = getattr(footer, "text", None) if footer else None
    if not text:
        return None
    match = _REDIRECT_ID_FOOTER.search(text)
    if match is None:
        return None
    return int(match.group(1))


def redirect_offer_embed(redirect_id: int, buyer_mention: str, days: int, terms: str) -> nextcord.Embed:
    embed = nextcord.Embed(
        title="Redirect Waterboards offer",
        description=(
            f"{buyer_mention} wants to take **every waterboard aimed at you** "
            f"for **{days} {_day_word(days)}**.\n\n"
            "While it runs, anyone who waterboards you sends the water to them instead. "
            "In exchange, they're asking for the terms below.\n\n"
            f"The clock starts when you accept and runs for {days * 24} hours. "
            "You aren't charged anything either way."
        ),
        color=nextcord.Color.blue(),
    )
    embed.add_field(name="Their terms", value=terms[:REDIRECT_TERMS_MAX_LENGTH], inline=False)
    embed.set_footer(text=f"Redirect ID: {redirect_id}")
    return embed


class ShopCog(commands.Cog, CogLogMixin):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.check_expired_powerups.start()
        self.cleanup_old_purchase_records.start()
        self.redirect_upkeep.start()
        # Nextcord never calls cog_load, so every loop starts here.
        self.daily_art_request_reminder.start()

    def cog_unload(self):
        """Stop background tasks when cog unloads"""
        self.check_expired_powerups.cancel()
        self.cleanup_old_purchase_records.cancel()
        self.daily_art_request_reminder.cancel()
        self.redirect_upkeep.cancel()
        for view in getattr(self, "_persistent_views", []):
            self.bot.remove_view(view)

    def register_persistent_views(self) -> None:
        """Keep Redirect Waterboards offer buttons working across restarts.

        The redirect id is read from the offer embed footer, so one view serves every DM.
        """
        self._persistent_views = [RedirectOfferView(self)]
        for view in self._persistent_views:
            self.bot.add_view(view)

    async def create_tables(self):
        return

    # --- Database Helper Functions ---
    async def add_powerup_to_inventory(self, user_id: int, powerup_type: str):
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'INSERT INTO "{_PU}".powerup_inventory (user_id, powerup_type) VALUES ($1, $2)',
                user_id,
                powerup_type,
            )

    async def get_user_inventory(self, user_id: int):
        async with self.bot.pg_pool.acquire() as db:
            rows = await db.fetch(
                f'''
                SELECT powerup_type, COUNT(*)::int AS quantity FROM "{_PU}".powerup_inventory
                WHERE user_id = $1 GROUP BY powerup_type
                ''',
                user_id,
            )
            return [(r["powerup_type"], r["quantity"]) for r in rows]

    async def get_user_powerup_count(self, user_id: int, powerup_type: str) -> int:
        """How many stored charges of one powerup type this user holds."""
        async with self.bot.pg_pool.acquire() as db:
            n = await db.fetchval(
                f'''
                SELECT COUNT(*) FROM "{_PU}".powerup_inventory
                WHERE user_id = $1 AND powerup_type = $2
                ''',
                user_id,
                powerup_type,
            )
            return int(n or 0)

    async def has_purchased_today(self, user_id: int, powerup_type: str):
        """Check if user has already purchased this powerup type today (PST timezone)"""
        pst = pytz.timezone("US/Pacific")
        current_pst = datetime.now(pst)
        today_date = current_pst.strftime("%Y-%m-%d")

        async with self.bot.pg_pool.acquire() as db:
            n = await db.fetchval(
                f'''
                SELECT COUNT(*) FROM "{_PU}".daily_powerup_purchases
                WHERE user_id = $1 AND powerup_type = $2 AND purchase_date = $3
                ''',
                user_id,
                powerup_type,
                today_date,
            )
            return (int(n or 0)) > 0

    async def record_daily_purchase(self, user_id: int, powerup_type: str):
        """Record that user purchased this powerup type today"""
        pst = pytz.timezone("US/Pacific")
        current_pst = datetime.now(pst)
        today_date = current_pst.strftime("%Y-%m-%d")

        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                INSERT INTO "{_PU}".daily_powerup_purchases (user_id, powerup_type, purchase_date)
                VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                ''',
                user_id,
                powerup_type,
                today_date,
            )
    
    def is_user_in_voice_chat(self, user_id: int):
        """Check if a user is currently in a voice channel"""
        guild = self.bot.get_guild(GUILD_ID)
        if not guild:
            return False
        
        member = guild.get_member(user_id)
        if not member:
            return False
        
        return member.voice is not None and member.voice.channel is not None
    
    async def create_art_request(self, requester_user_id: int, artist_user_id: int, request_description: str, amount_paid: int):
        """Create a new art request"""
        pst = pytz.timezone('US/Pacific')
        current_pst = datetime.now(pst)
        purchase_date = current_pst.strftime('%Y-%m-%d %H:%M:%S')
        
        async with self.bot.pg_pool.acquire() as db:
            request_id = await db.fetchval(
                f'''
                INSERT INTO "{_PU}".art_requests
                    (requester_user_id, artist_user_id, request_description, purchase_date, amount_paid)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING request_id
                ''',
                requester_user_id,
                artist_user_id,
                request_description,
                purchase_date,
                amount_paid,
            )
            return request_id

    async def get_pending_art_requests(self, artist_user_id: int):
        """Get all pending art requests for an artist"""
        async with self.bot.pg_pool.acquire() as db:
            rows = await db.fetch(
                f'''
                SELECT request_id, requester_user_id, request_description, purchase_date, amount_paid
                FROM "{_PU}".art_requests
                WHERE artist_user_id = $1 AND status = 'pending'
                ORDER BY purchase_date ASC
                ''',
                artist_user_id,
            )
            return [tuple(r) for r in rows]

    async def complete_art_request(self, request_id: int):
        """Mark an art request as completed"""
        pst = pytz.timezone("US/Pacific")
        current_pst = datetime.now(pst)
        completion_date = current_pst.strftime("%Y-%m-%d %H:%M:%S")

        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                UPDATE "{_PU}".art_requests
                SET status = 'completed', completion_date = $1
                WHERE request_id = $2
                ''',
                completion_date,
                request_id,
            )

    async def reject_art_request(self, request_id: int, rejection_reason: str):
        """Mark an art request as rejected"""
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                UPDATE "{_PU}".art_requests
                SET status = 'rejected', rejection_reason = $1
                WHERE request_id = $2
                ''',
                rejection_reason,
                request_id,
            )

    async def get_art_request_details(self, request_id: int):
        """Get details of a specific art request"""
        async with self.bot.pg_pool.acquire() as db:
            row = await db.fetchrow(
                f'''
                SELECT request_id, requester_user_id, artist_user_id, request_description,
                       purchase_date, status, completion_date, rejection_reason, amount_paid
                FROM "{_PU}".art_requests
                WHERE request_id = $1
                ''',
                request_id,
            )
            return tuple(row) if row else None

    # --- Redirect Waterboards ---
    async def get_open_redirect(self, protected_user_id: int, now: float | None = None):
        """A live pending offer or running contract that covers this person."""
        now = time.time() if now is None else now
        async with self.bot.pg_pool.acquire() as db:
            return await db.fetchrow(
                f'''
                SELECT * FROM "{_PU}".waterboard_redirects
                WHERE protected_user_id = $1
                  AND (
                    (status = 'pending' AND created_at > $2)
                    OR (status = 'active' AND ends_at > $3)
                  )
                ''',
                protected_user_id,
                now - REDIRECT_OFFER_TTL_SECONDS,
                now,
            )

    async def get_active_redirect(self, protected_user_id: int, now: float | None = None):
        """The accepted contract that is redirecting this person's waterboards right now."""
        now = time.time() if now is None else now
        async with self.bot.pg_pool.acquire() as db:
            return await db.fetchrow(
                f'''
                SELECT * FROM "{_PU}".waterboard_redirects
                WHERE protected_user_id = $1 AND status = 'active' AND ends_at > $2
                ''',
                protected_user_id,
                now,
            )

    async def expire_stale_redirects(self, now: float | None = None) -> tuple[list, list]:
        """Close unanswered offers and finished contracts. Returns ``(offers, contracts)``."""
        now = time.time() if now is None else now
        async with self.bot.pg_pool.acquire() as db:
            offers = await db.fetch(
                f'''
                UPDATE "{_PU}".waterboard_redirects SET status = 'expired'
                WHERE status = 'pending' AND created_at <= $1
                RETURNING *
                ''',
                now - REDIRECT_OFFER_TTL_SECONDS,
            )
            contracts = await db.fetch(
                f'''
                UPDATE "{_PU}".waterboard_redirects SET status = 'expired'
                WHERE status = 'active' AND ends_at <= $1
                RETURNING *
                ''',
                now,
            )
        return list(offers), list(contracts)

    async def create_redirect_offer(
        self,
        buyer_user_id: int,
        protected_user_id: int,
        terms: str,
        days: int,
        now: float | None = None,
    ) -> int | None:
        """Insert a pending offer. None when that person already has an open one."""
        await self.run_redirect_upkeep(now)
        now = time.time() if now is None else now
        try:
            async with self.bot.pg_pool.acquire() as db:
                return await db.fetchval(
                    f'''
                    INSERT INTO "{_PU}".waterboard_redirects
                        (buyer_user_id, protected_user_id, terms, days, cost, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    RETURNING redirect_id
                    ''',
                    buyer_user_id,
                    protected_user_id,
                    terms,
                    days,
                    redirect_cost(days),
                    now,
                )
        except asyncpg.UniqueViolationError:
            return None

    async def mark_redirect_failed(self, redirect_id: int) -> None:
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                UPDATE "{_PU}".waterboard_redirects SET status = 'failed'
                WHERE redirect_id = $1 AND status = 'pending'
                ''',
                redirect_id,
            )

    async def accept_redirect(
        self, redirect_id: int, protected_user_id: int, now: float | None = None
    ):
        """Charge the buyer and start the clock.

        Returns ``(outcome, row)``. Outcome is ``accepted``, ``unpaid``, ``expired``,
        ``closed``, ``not_yours``, or ``missing``. Only ``accepted`` moves coins.
        """
        now = time.time() if now is None else now
        economy_cog = self.bot.get_cog("Economy")
        async with self.bot.pg_pool.acquire() as db:
            async with db.transaction():
                row = await db.fetchrow(
                    f'SELECT * FROM "{_PU}".waterboard_redirects WHERE redirect_id = $1 FOR UPDATE',
                    redirect_id,
                )
                if row is None:
                    return "missing", None
                if row["protected_user_id"] != protected_user_id:
                    return "not_yours", row
                if row["status"] != "pending":
                    return "closed", row
                if row["created_at"] <= now - REDIRECT_OFFER_TTL_SECONDS:
                    row = await db.fetchrow(
                        f'''
                        UPDATE "{_PU}".waterboard_redirects SET status = 'expired'
                        WHERE redirect_id = $1 RETURNING *
                        ''',
                        redirect_id,
                    )
                    return "expired", row

                paid = economy_cog is not None and await economy_cog.deduct_user_balance(
                    row["buyer_user_id"], row["cost"]
                )
                if not paid:
                    row = await db.fetchrow(
                        f'''
                        UPDATE "{_PU}".waterboard_redirects SET status = 'failed'
                        WHERE redirect_id = $1 RETURNING *
                        ''',
                        redirect_id,
                    )
                    return "unpaid", row

                row = await db.fetchrow(
                    f'''
                    UPDATE "{_PU}".waterboard_redirects
                    SET status = 'active', accepted_at = $2, ends_at = $3
                    WHERE redirect_id = $1 RETURNING *
                    ''',
                    redirect_id,
                    now,
                    now + row["days"] * REDIRECT_DAY_SECONDS,
                )
                return "accepted", row

    async def deny_redirect(self, redirect_id: int, protected_user_id: int):
        """Returns ``(outcome, row)``: ``denied``, ``closed``, ``not_yours``, or ``missing``."""
        async with self.bot.pg_pool.acquire() as db:
            async with db.transaction():
                row = await db.fetchrow(
                    f'SELECT * FROM "{_PU}".waterboard_redirects WHERE redirect_id = $1 FOR UPDATE',
                    redirect_id,
                )
                if row is None:
                    return "missing", None
                if row["protected_user_id"] != protected_user_id:
                    return "not_yours", row
                if row["status"] != "pending":
                    return "closed", row
                row = await db.fetchrow(
                    f'''
                    UPDATE "{_PU}".waterboard_redirects SET status = 'denied'
                    WHERE redirect_id = $1 RETURNING *
                    ''',
                    redirect_id,
                )
                return "denied", row

    async def queue_redirected_waterboard(
        self,
        redirect,
        attacker_user_id: int,
        *,
        allow_retaliate: bool = True,
        now: float | None = None,
    ) -> int:
        now = time.time() if now is None else now
        async with self.bot.pg_pool.acquire() as db:
            return await db.fetchval(
                f'''
                INSERT INTO "{_PU}".waterboard_redirect_queue
                    (redirect_id, buyer_user_id, protected_user_id, attacker_user_id,
                     allow_retaliate, created_at)
                VALUES ($1, $2, $3, $4, $5, $6)
                RETURNING queue_id
                ''',
                redirect["redirect_id"],
                redirect["buyer_user_id"],
                redirect["protected_user_id"],
                attacker_user_id,
                allow_retaliate,
                now,
            )

    async def queued_redirect_buyers(self) -> list[int]:
        async with self.bot.pg_pool.acquire() as db:
            rows = await db.fetch(
                f'''
                SELECT DISTINCT buyer_user_id FROM "{_PU}".waterboard_redirect_queue
                WHERE status = 'queued'
                '''
            )
        return [int(r["buyer_user_id"]) for r in rows]

    async def count_queued_waterboards(self, buyer_user_id: int) -> int:
        async with self.bot.pg_pool.acquire() as db:
            n = await db.fetchval(
                f'''
                SELECT COUNT(*) FROM "{_PU}".waterboard_redirect_queue
                WHERE buyer_user_id = $1 AND status = 'queued'
                ''',
                buyer_user_id,
            )
        return int(n or 0)

    async def claim_next_queued_waterboard(self, buyer_user_id: int):
        """Oldest queued waterboard for this buyer, marked ``delivering``."""
        async with self.bot.pg_pool.acquire() as db:
            return await db.fetchrow(
                f'''
                UPDATE "{_PU}".waterboard_redirect_queue SET status = 'delivering'
                WHERE queue_id = (
                    SELECT queue_id FROM "{_PU}".waterboard_redirect_queue
                    WHERE buyer_user_id = $1 AND status = 'queued'
                    ORDER BY created_at ASC, queue_id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                ''',
                buyer_user_id,
            )

    async def finish_queued_waterboard(self, queue_id: int, *, delivered: bool) -> None:
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                UPDATE "{_PU}".waterboard_redirect_queue SET status = $2
                WHERE queue_id = $1
                ''',
                queue_id,
                "delivered" if delivered else "queued",
            )

    async def requeue_interrupted_waterboards(self) -> None:
        """A restart mid-delivery leaves rows ``delivering``. Put them back in line."""
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                UPDATE "{_PU}".waterboard_redirect_queue SET status = 'queued'
                WHERE status = 'delivering'
                '''
            )

    async def _dm_user(self, user_id: int, embed: nextcord.Embed) -> bool:
        user = self.bot.get_user(user_id)
        try:
            if user is None:
                user = await self.bot.fetch_user(user_id)
            await user.send(embed=embed)
            return True
        except (nextcord.Forbidden, nextcord.HTTPException, nextcord.NotFound) as e:
            self.cog_print(f"Could not DM {user_id}: {e}")
            return False

    async def run_redirect_upkeep(self, now: float | None = None) -> None:
        offers, contracts = await self.expire_stale_redirects(now)
        for row in offers:
            await self._dm_user(
                row["buyer_user_id"],
                nextcord.Embed(
                    title="Redirect offer expired",
                    description=(
                        f"<@{row['protected_user_id']}> didn't answer your Redirect Waterboards "
                        "offer within 24 hours. You were not charged."
                    ),
                    color=nextcord.Color.orange(),
                ),
            )
        for row in contracts:
            ended = nextcord.Embed(
                title="Redirect Waterboards ended",
                description=(
                    f"<@{row['buyer_user_id']}> is no longer taking "
                    f"<@{row['protected_user_id']}>'s waterboards. "
                    "Any that already landed during the deal will still be delivered."
                ),
                color=nextcord.Color.blue(),
            )
            await self._dm_user(row["buyer_user_id"], ended)
            await self._dm_user(row["protected_user_id"], ended)

    async def redirect_target_problem(self, buyer_user_id: int, target) -> str | None:
        """Why this person can't be offered a redirect, or None when they can."""
        if target is None:
            return "Pick someone first."
        if target.id == buyer_user_id:
            return "You can't take your own waterboards."
        if getattr(target, "bot", False):
            return "Bots don't get waterboarded."
        if await self.get_open_redirect(target.id) is not None:
            return f"{target.mention} already has a redirect offer waiting or one running."
        return None

    async def send_redirect_offer(
        self, interaction: nextcord.Interaction, target, terms: str, raw_days: str
    ) -> None:
        """Modal submit: validate, save the offer, and DM it. No coins move here."""
        days = parse_redirect_days(raw_days)
        if days is None:
            await interaction.followup.send(
                f"Days must be a whole number from 1 to {REDIRECT_MAX_DAYS}.", ephemeral=True
            )
            return
        terms = (terms or "").strip()
        if not terms:
            await interaction.followup.send("Write what they'll do in exchange.", ephemeral=True)
            return

        problem = await self.redirect_target_problem(interaction.user.id, target)
        if problem:
            await interaction.followup.send(problem, ephemeral=True)
            return

        economy_cog = self.bot.get_cog("Economy")
        if economy_cog is None:
            await interaction.followup.send("Economy system is unavailable.", ephemeral=True)
            return
        cost = redirect_cost(days)
        balance = await economy_cog.get_user_balance(interaction.user.id)
        if balance is None or balance < cost:
            await interaction.followup.send(
                f"{days} {_day_word(days)} costs {cost} coins. You have {balance or 0}.",
                ephemeral=True,
            )
            return

        redirect_id = await self.create_redirect_offer(interaction.user.id, target.id, terms, days)
        if redirect_id is None:
            await interaction.followup.send(
                f"{target.mention} already has a redirect offer waiting or one running.",
                ephemeral=True,
            )
            return

        try:
            await target.send(
                embed=redirect_offer_embed(redirect_id, interaction.user.mention, days, terms),
                view=RedirectOfferView(self),
            )
        except (nextcord.Forbidden, nextcord.HTTPException) as e:
            self.cog_print(f"Redirect offer {redirect_id} DM failed: {e}")
            await self.mark_redirect_failed(redirect_id)
            await interaction.followup.send(
                f"I couldn't DM {target.mention}. Their DMs may be closed. You were not charged.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            embed=nextcord.Embed(
                title="Offer sent",
                description=(
                    f"{target.mention} has 24 hours to accept. If they do, you'll be charged "
                    f"{cost} coins and take their waterboards for {days} {_day_word(days)}. "
                    "If they deny, you pay nothing."
                ),
                color=nextcord.Color.green(),
            ),
            ephemeral=True,
        )

    async def answer_redirect_offer(self, interaction: nextcord.Interaction, *, accept: bool) -> None:
        redirect_id = redirect_id_from_message(interaction.message)
        if redirect_id is None:
            await interaction.response.send_message("I couldn't tell which offer this is.", ephemeral=True)
            return
        await interaction.response.defer()

        if accept:
            outcome, row = await self.accept_redirect(redirect_id, interaction.user.id)
        else:
            outcome, row = await self.deny_redirect(redirect_id, interaction.user.id)

        if outcome == "not_yours":
            await interaction.followup.send("This offer isn't for you.", ephemeral=True)
            return
        if outcome in ("missing", "closed"):
            await interaction.followup.send("This offer is no longer open.", ephemeral=True)
            try:
                await interaction.edit_original_message(view=None)
            except nextcord.HTTPException:
                pass
            return

        buyer_id = row["buyer_user_id"]
        protected_id = row["protected_user_id"]
        days = row["days"]
        cost = row["cost"]
        if outcome == "accepted":
            ends = int(row["ends_at"])
            status = f"Accepted. <@{buyer_id}> takes your waterboards until <t:{ends}:F>."
            color = nextcord.Color.green()
            buyer_embed = nextcord.Embed(
                title="Redirect accepted",
                description=(
                    f"<@{protected_id}> accepted. You paid {cost} coins and now take every "
                    f"waterboard aimed at them for {days} {_day_word(days)}, until <t:{ends}:F>. "
                    "If you're not in voice when one lands, it waits for you."
                ),
                color=color,
            )
            buyer_embed.add_field(name="Your terms", value=row["terms"][:REDIRECT_TERMS_MAX_LENGTH], inline=False)
        elif outcome == "denied":
            status = f"Denied. <@{buyer_id}> was not charged."
            color = nextcord.Color.red()
            buyer_embed = nextcord.Embed(
                title="Redirect denied",
                description=f"<@{protected_id}> turned down your Redirect Waterboards offer. You were not charged.",
                color=color,
            )
        elif outcome == "expired":
            status = "This offer expired before you answered. Nobody was charged."
            color = nextcord.Color.orange()
            buyer_embed = nextcord.Embed(
                title="Redirect offer expired",
                description=(
                    f"<@{protected_id}> tried to accept after the 24 hours ran out. "
                    "You were not charged."
                ),
                color=color,
            )
        else:
            status = f"<@{buyer_id}> no longer has {cost} coins, so the offer was cancelled. Nobody was charged."
            color = nextcord.Color.orange()
            buyer_embed = nextcord.Embed(
                title="Redirect cancelled",
                description=(
                    f"<@{protected_id}> accepted, but you no longer had {cost} coins. "
                    "The offer was cancelled and you were not charged."
                ),
                color=color,
            )

        embeds = getattr(interaction.message, "embeds", None) or []
        offer = embeds[0] if embeds else nextcord.Embed(title="Redirect Waterboards offer")
        offer.color = color
        offer.add_field(name="Status", value=status, inline=False)
        try:
            await interaction.edit_original_message(embed=offer, view=None)
        except nextcord.HTTPException as e:
            self.cog_print(f"Could not update redirect offer {redirect_id}: {e}")
        await self._dm_user(buyer_id, buyer_embed)

    @tasks.loop(seconds=REDIRECT_UPKEEP_SECONDS)
    async def redirect_upkeep(self):
        try:
            await self.run_redirect_upkeep()
        except Exception as e:
            self.cog_print(f"Redirect upkeep failed: {e}")

    @redirect_upkeep.before_loop
    async def before_redirect_upkeep(self):
        await self.bot.wait_until_ready()
        self.register_persistent_views()

    async def get_powerup_end_time(self, user_id: int, powerup_type: str) -> int | None:
        async with self.bot.pg_pool.acquire() as db:
            end_time = await db.fetchval(
                f'''
                SELECT end_time FROM "{_PU}".active_powerups
                WHERE user_id = $1 AND powerup_type = $2
                ''',
                user_id,
                powerup_type,
            )
        return int(end_time) if end_time is not None else None

    async def is_repel_active(self, user_id: int) -> bool:
        """True when Repel Water still has time left. Does not report how much."""
        end_time = await self.get_powerup_end_time(user_id, REPEL_WATER_TYPE)
        return end_time is not None and end_time > int(time.time())

    async def is_powerup_active(self, user_id: int, powerup_type: str) -> bool:
        """True when this powerup is still running. A live pardon exemption counts too."""
        end_time = await self.get_powerup_end_time(user_id, powerup_type)
        if end_time is not None and end_time > int(time.time()):
            return True
        info = POWERUP_TYPES.get(powerup_type) or {}
        if info.get("effect_type") != "pardon":
            return False
        cog = self.bot.get_cog("WaterboardCog3")
        if cog is None or getattr(type(cog), "get_active_exemption", None) is None:
            return False
        return await cog.get_active_exemption(user_id) is not None

    def already_active_message(self, powerup_type: str) -> str:
        name = POWERUP_TYPES[powerup_type]["name"]
        return (
            f"{name} is already active. This one was returned to your inventory. "
            "Use `/shop inventory` again after it ends."
        )

    async def repel_activation_message(self, user_id: int) -> str:
        info = POWERUP_TYPES[REPEL_WATER_TYPE]
        end_time = await self.get_powerup_end_time(user_id, REPEL_WATER_TYPE)
        if end_time is None:
            return f"Used {info['name']}."
        remaining = max(0, end_time - int(time.time()))
        minutes, seconds = divmod(remaining, 60)
        return f"Used {info['name']}. Coverage ends in {minutes}m {seconds}s."

    async def get_active_powerups_for_user(self, user_id: int):
        async with self.bot.pg_pool.acquire() as db:
            rows = await db.fetch(
                f'SELECT powerup_type, end_time FROM "{_PU}".active_powerups WHERE user_id = $1',
                user_id,
            )
            return [tuple(r) for r in rows]

    async def remove_powerup_from_inventory(self, user_id: int, powerup_type: str):
        async with self.bot.pg_pool.acquire() as db:
            inv_id = await db.fetchval(
                f'''
                SELECT inventory_id FROM "{_PU}".powerup_inventory
                WHERE user_id = $1 AND powerup_type = $2 LIMIT 1
                ''',
                user_id,
                powerup_type,
            )
            if inv_id is None:
                return False
            await db.execute(f'DELETE FROM "{_PU}".powerup_inventory WHERE inventory_id = $1', inv_id)
            return True

    async def activate_powerup(self, user_id: int, powerup_type: str, duration_hours: int):
        powerup_info = POWERUP_TYPES.get(powerup_type)
        if not powerup_info:
            return False
        if powerup_info.get("single_active") and await self.is_powerup_active(user_id, powerup_type):
            return False

        start_time = int(time.time())
        duration_seconds = powerup_info.get("duration_seconds")
        if duration_seconds is None:
            duration_seconds = int(duration_hours) * 3600
        end_time = start_time + int(duration_seconds)
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'''
                INSERT INTO "{_PU}".active_powerups AS ap (user_id, powerup_type, start_time, end_time)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id, powerup_type) DO UPDATE SET
                    start_time = EXCLUDED.start_time,
                    end_time = EXCLUDED.end_time
                ''',
                user_id,
                powerup_type,
                start_time,
                end_time,
            )
        applied = await self.apply_powerup_effect(user_id, powerup_type)
        if not applied:
            async with self.bot.pg_pool.acquire() as db:
                await db.execute(
                    f'DELETE FROM "{_PU}".active_powerups WHERE user_id = $1 AND powerup_type = $2',
                    user_id,
                    powerup_type,
                )
        return applied

    async def apply_powerup_effect(self, user_id: int, powerup_type: str):
        powerup_info = POWERUP_TYPES.get(powerup_type)
        if not powerup_info: return False

        if powerup_info.get("effect_type") == "repel":
            return True

        guild = self.bot.get_guild(GUILD_ID)
        if not guild:
            self.cog_print(f"Error: Guild {GUILD_ID} not found.")
            return False
        member = guild.get_member(user_id)
        if not member:
            self.cog_print(f"Error: Member {user_id} not found in guild {GUILD_ID}.")
            return False

        if powerup_info["effect_type"] == "pardon":
            waterboard_cog = self.bot.get_cog('WaterboardCog3')
            if waterboard_cog and hasattr(waterboard_cog, 'executive_pardon'):
                try:
                    await waterboard_cog.executive_pardon(user_id, powerup_info["duration_hours"])
                    return True
                except Exception as e:
                    self.cog_print(f"Error calling executive_pardon: {e}")
                    return False
            else:
                self.cog_print("Error: WaterboardCog3 or executive_pardon method not found.")
                return False
        elif powerup_info["effect_type"] == "role":
            role_name = powerup_info["role_name"]
            role = nextcord.utils.get(guild.roles, name=role_name)
            if role:
                try:
                    await member.add_roles(role, reason=f"Activated {powerup_info['name']} powerup")
                    return True
                except nextcord.Forbidden:
                    self.cog_print(f"Error: Bot lacks permissions to assign role '{role_name}'.")
                    return False
                except nextcord.HTTPException as e:
                    self.cog_print(f"Error: Failed to assign role '{role_name}': {e}")
                    return False
            else:
                self.cog_print(f"Error: Role '{role_name}' not found on server.")
                return False
        return False

    async def remove_powerup_effect(self, user_id: int, powerup_type: str):
        powerup_info = POWERUP_TYPES.get(powerup_type)
        if not powerup_info: return

        if powerup_info.get("effect_type") == "pardon":
            cog = self.bot.get_cog("WaterboardCog3")
            if cog is not None and getattr(type(cog), "clear_executive_pardon", None) is not None:
                try:
                    await cog.clear_executive_pardon(user_id)
                except Exception as e:
                    self.cog_print(f"Error clearing executive pardon: {e}")
            return

        guild = self.bot.get_guild(GUILD_ID)
        if not guild: return
        member = guild.get_member(user_id)
        if not member: return

        if powerup_info["effect_type"] == "role":
            role_name = powerup_info["role_name"]
            role = nextcord.utils.get(guild.roles, name=role_name)
            if role and role in member.roles:
                try:
                    await member.remove_roles(role, reason=f"{powerup_info['name']} powerup expired")
                    self.cog_print(f"Removed role '{role_name}' from {member.display_name} (Powerup expired).")
                except nextcord.Forbidden:
                    self.cog_print(f"Error: Bot lacks permissions to remove role '{role_name}'.")
                except nextcord.HTTPException as e:
                    self.cog_print(f"Error: Failed to remove role '{role_name}': {e}")
    # --- Slash Commands ---
    @nextcord.slash_command(name="shop", description="Clan Shop", guild_ids=[GUILD_ID])
    async def shop_group(self, interaction: nextcord.Interaction):
        pass

    @shop_group.subcommand(name="purchase", description="Buy from the Clan Shop.")
    async def purchase_from_shop(self, interaction: nextcord.Interaction):
        if not SHOP_ITEMS:
            embed = nextcord.Embed(
                title="Clan Shop",
                description="The shop is empty right now.",
                color=nextcord.Color.blue(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        view = ShopPurchaseView(self.bot, interaction.user.id, self)
        await interaction.response.send_message(
            embed=shop_catalog_embed(),
            view=view,
            ephemeral=True,
        )

    def render_inventory(
        self,
        display_name: str,
        user_id: int,
        inventory_items: list,
        *,
        empty_text: str,
    ) -> tuple[nextcord.Embed, nextcord.ui.View | None]:
        """Inventory embed, plus Art Requests when this user is the artist."""
        show_art_requests = user_is_art_request_artist(user_id)
        view = PowerupInventoryView(
            self.bot,
            user_id,
            self,
            inventory_items,
            show_art_requests=show_art_requests,
        )
        embed = nextcord.Embed(
            title=f"{display_name}'s Powerup Inventory",
            color=nextcord.Color.green(),
        )
        for powerup_type, quantity in inventory_items:
            if quantity > 0:
                powerup_info = POWERUP_TYPES.get(powerup_type)
                if powerup_info:
                    embed.add_field(
                        name=f"{powerup_info['name']} (x{quantity})",
                        value=powerup_info["description"],
                        inline=False,
                    )
        if not embed.fields:
            if inventory_items:
                embed.description = "Your inventory is empty or contains no recognized powerups."
            else:
                embed.description = empty_text
        if not view.children:
            return embed, None
        return embed, view

    async def present_art_requests(self, interaction: nextcord.Interaction) -> None:
        """Art-request queue for the purchase's target user."""
        artist_id = art_request_artist_id()
        if artist_id is None or interaction.user.id != artist_id:
            await interaction.response.send_message(
                "Art requests are only available to the artist.",
                ephemeral=True,
            )
            return

        pending_requests = await self.get_pending_art_requests(artist_id)
        if not pending_requests:
            embed = nextcord.Embed(
                title="🎨 Art Request Management",
                description="No pending art requests at this time!",
                color=nextcord.Color.green(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        embed = nextcord.Embed(
            title="🎨 Art Request Management",
            description=f"You have {len(pending_requests)} pending art request(s)",
            color=nextcord.Color.purple(),
        )
        guild = interaction.guild
        for request in pending_requests[:5]:
            request_id, requester_user_id, request_description, purchase_date, amount_paid = request
            requester = guild.get_member(requester_user_id) if guild else None
            requester_name = requester.display_name if requester else f"User {requester_user_id}"
            embed.add_field(
                name=f"Request #{request_id} - {requester_name}",
                value=(
                    f"💰 {amount_paid} 🪙\n📅 {purchase_date[:10]}\n"
                    f"📝 {request_description[:150]}{'...' if len(request_description) > 150 else ''}"
                ),
                inline=False,
            )
        if len(pending_requests) > 5:
            embed.add_field(
                name="📋 Additional Requests",
                value=f"+ {len(pending_requests) - 5} more pending requests",
                inline=False,
            )

        oldest_request = pending_requests[0]
        request_details = await self.get_art_request_details(oldest_request[0])
        view = ArtRequestManagementView(self, request_details) if request_details else None
        if view is not None:
            embed.set_footer(text="Use the buttons below to manage the oldest request.")
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @shop_group.subcommand(name="inventory", description="View and use powerups you own.")
    async def inventory_powerup(self, interaction: nextcord.Interaction):
        user_inventory = await self.get_user_inventory(interaction.user.id)
        embed, view = self.render_inventory(
            interaction.user.display_name,
            interaction.user.id,
            user_inventory,
            empty_text="Your inventory is empty.",
        )
        # nextcord calls view.to_components() whenever view is passed, including None.
        if view is None:
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @shop_group.subcommand(name="active", description="View and manage your active powerups.")
    async def active_powerups_command(self, interaction: nextcord.Interaction):
        user_id = interaction.user.id
        active_powerups_data = await self.get_active_powerups_for_user(user_id)
        current_time = int(time.time())

        embed = nextcord.Embed(title=f"{interaction.user.display_name}'s Active Powerups", color=nextcord.Color.purple())
        
        if not active_powerups_data:
            embed.description = "You have no active powerups."
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        view = ActivePowerupsView(self.bot, user_id, self, active_powerups_data)

        for powerup_type, end_time in active_powerups_data:
            powerup_info = POWERUP_TYPES.get(powerup_type)
            if powerup_info:
                remaining_seconds = end_time - current_time
                if remaining_seconds > 0:
                    # Format remaining time (e.g., Xh Ym Zs)
                    hours, remainder = divmod(remaining_seconds, 3600)
                    minutes, seconds = divmod(remainder, 60)
                    time_str = ""
                    if hours > 0:
                        time_str += f"{hours}h "
                    if minutes > 0:
                        time_str += f"{minutes}m "
                    if seconds > 0 or not time_str: # Show seconds if it's the only unit or if other units are zero
                        time_str += f"{seconds}s"
                    
                    embed.add_field(
                        name=f"{powerup_info['name']}",
                        value=f"Ends in: {time_str.strip()}",
                        inline=False
                    )
                else:
                    # This case should ideally be handled by check_expired_powerups,
                    # but good to have a fallback display.
                    embed.add_field(
                        name=f"{powerup_info['name']}",
                        value="Expired (pending removal)",
                        inline=False
                    )
            else: # Should not happen if DB is consistent with POWERUP_TYPES
                embed.add_field(name=f"Unknown Powerup ({powerup_type})", value="Data error.", inline=False)
        
        if not embed.fields: # If all powerups were somehow filtered out or unknown
            embed.description = "You have no active powerups to display."
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # --- Background Task ---
    @tasks.loop(minutes=1)
    async def check_expired_powerups(self):
        current_time = int(time.time())
        async with self.bot.pg_pool.acquire() as db:
            expired = await db.fetch(
                f'''
                SELECT user_id, powerup_type FROM "{_PU}".active_powerups WHERE end_time <= $1
                ''',
                current_time,
            )

            if expired:
                for row in expired:
                    user_id, powerup_type = row["user_id"], row["powerup_type"]
                    self.cog_print(f"Powerup {powerup_type} for user {user_id} has expired. Removing effect.")
                    await self.remove_powerup_effect(user_id, powerup_type)
                    await db.execute(
                        f'DELETE FROM "{_PU}".active_powerups WHERE user_id = $1 AND powerup_type = $2',
                        user_id,
                        powerup_type,
                    )

    @check_expired_powerups.before_loop
    async def before_check_expired_powerups(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)  # Run once per day
    async def cleanup_old_purchase_records(self):
        """Clean up purchase records older than 7 days to keep database tidy"""
        from datetime import timedelta
        pst = pytz.timezone('US/Pacific')
        current_pst = datetime.now(pst)
        cutoff_date = (current_pst - timedelta(days=7)).strftime('%Y-%m-%d')  # 7 days ago
        
        async with self.bot.pg_pool.acquire() as db:
            await db.execute(
                f'DELETE FROM "{_PU}".daily_powerup_purchases WHERE purchase_date < $1',
                cutoff_date,
            )
    
    @cleanup_old_purchase_records.before_loop
    async def before_cleanup_old_purchase_records(self):
        await self.bot.wait_until_ready()

    @tasks.loop(time=ART_REQUEST_REMINDER_TIME)
    async def daily_art_request_reminder(self):
        """Send daily reminder to the art-request artist about pending requests."""
        artist_id = art_request_artist_id()
        if artist_id is None:
            return

        pending_requests = await self.get_pending_art_requests(artist_id)
        
        if not pending_requests:
            return  # No pending requests, no reminder needed
        
        # Get bot spam channel
        bot_spam_channel = self.bot.get_channel(get_settings().get_int("bot_spam_id"))
        if not bot_spam_channel:
            return
        
        guild = self.bot.get_guild(GUILD_ID)
        if not guild:
            return
        
        artist = guild.get_member(artist_id)
        if not artist:
            return
        
        # Create reminder embed
        embed = nextcord.Embed(
            title="🎨 Daily Art Request Reminder",
            description=f"{artist.mention}, you have {len(pending_requests)} pending art request(s)!",
            color=nextcord.Color.purple()
        )
        
        # Add details for each request (limit to 5 for readability)
        for i, request in enumerate(pending_requests[:5]):
            request_id, requester_user_id, request_description, purchase_date, amount_paid = request
            requester = guild.get_member(requester_user_id)
            requester_name = requester.display_name if requester else f"User {requester_user_id}"
            
            embed.add_field(
                name=f"Request #{request_id} - {requester_name}",
                value=f"💰 {amount_paid} 🪙\n📅 {purchase_date[:10]}\n📝 {request_description[:100]}{'...' if len(request_description) > 100 else ''}",
                inline=False
            )
        
        if len(pending_requests) > 5:
            embed.add_field(
                name="📋 Additional Requests",
                value=f"+ {len(pending_requests) - 5} more pending requests",
                inline=False
            )
        
        # Create management view for the most recent request
        if pending_requests:
            most_recent = pending_requests[0]  # They're ordered by purchase_date ASC, so first is oldest
            request_details = await self.get_art_request_details(most_recent[0])
            if request_details:
                view = ArtRequestManagementView(self, request_details)
                embed.set_footer(text="Use the buttons below to manage the oldest request, or open /shop inventory for the queue.")
                await bot_spam_channel.send(embed=embed, view=view)
            else:
                await bot_spam_channel.send(embed=embed)
        else:
            await bot_spam_channel.send(embed=embed)
    
    @daily_art_request_reminder.before_loop
    async def before_daily_art_request_reminder(self):
        await self.bot.wait_until_ready()

def coin_price(amount: int) -> str:
    return f"🪙 {amount}"


def item_option_label(info: dict) -> str:
    tag = SHOP_CATEGORIES[info["category"]]["tag"]
    unit = f"/{info['price_unit']}" if info.get("price_unit") else ""
    return f"[{tag}] {info['name']}  - {coin_price(info['price'])}{unit}"


def shop_catalog_embed(
    *,
    selected_item_id: str | None = None,
    quantity: int = 1,
    description: str | None = None,
) -> nextcord.Embed:
    embed = nextcord.Embed(title="Clan Shop", color=nextcord.Color.blue())
    info = SHOP_ITEMS.get(selected_item_id) if selected_item_id else None
    if description is not None:
        embed.description = description
    elif info:
        embed.description = f"**Selected:** {item_option_label(info)}\n{info['description']}"
        if not info.get("storable", True):
            embed.description += "\n\n" + info.get("checkout_note", "This happens as soon as you buy it.")
        elif quantity > 1:
            total_cost = info["price"] * quantity
            embed.add_field(
                name="Total",
                value=f"{coin_price(total_cost)} (x{quantity})",
                inline=True,
            )
    else:
        embed.description = "Pick a category, then an item to buy."

    for item in SHOP_ITEMS.values():
        embed.add_field(name=item_option_label(item), value=item["description"], inline=False)
    return embed


def item_select_options(category_id: str) -> list[nextcord.SelectOption]:
    return [
        nextcord.SelectOption(
            label=item_option_label(info)[:100],
            value=item_id,
            description=info["description"][:100],
        )
        for item_id, info in items_in_category(category_id).items()
    ]


def category_has_storable(category_id: str) -> bool:
    return any(info.get("storable", True) for info in items_in_category(category_id).values())


# --- UI Views ---
class ShopPurchaseView(nextcord.ui.View):
    def __init__(self, bot: commands.Bot, user_id: int, cog: ShopCog, timeout=180):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.user_id = user_id
        self.cog = cog
        self.selected_category = CATEGORY_POWERUPS
        self.selected_item = None
        self.selected_quantity = 1

        self.add_item(CategorySelect())
        self.add_item(ShopItemSelect(item_select_options(CATEGORY_POWERUPS)))
        if category_has_storable(CATEGORY_POWERUPS):
            self.add_item(QuantitySelect())
        self.add_item(PurchaseButton(self.cog))


class CategorySelect(nextcord.ui.Select):
    def __init__(self):
        options = [
            nextcord.SelectOption(
                label=info["name"],
                value=category_id,
                description=info["description"][:100],
                default=category_id == CATEGORY_POWERUPS,
            )
            for category_id, info in SHOP_CATEGORIES.items()
        ]
        super().__init__(
            placeholder="Choose a category...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="shop_category_select",
        )

    async def callback(self, interaction: nextcord.Interaction):
        category_id = self.values[0]
        view: ShopPurchaseView = self.view
        view.selected_category = category_id
        view.selected_item = None
        view.selected_quantity = 1
        category = SHOP_CATEGORIES[category_id]
        self.placeholder = category["name"]
        for option in self.options:
            option.default = option.value == category_id

        for child in view.children:
            if isinstance(child, ShopItemSelect):
                child.options = item_select_options(category_id)
                child.placeholder = f"Choose from {category['name']}..."
                for option in child.options:
                    option.default = False
            elif isinstance(child, QuantitySelect):
                child.disabled = not category_has_storable(category_id)
                child.placeholder = "Quantity..."
                for option in child.options:
                    option.default = option.value == "1"

        embed = shop_catalog_embed()
        await interaction.response.edit_message(embed=embed, view=view)


class ShopItemSelect(nextcord.ui.Select):
    def __init__(self, options: list[nextcord.SelectOption]):
        super().__init__(
            placeholder="Choose an item...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="shop_item_select",
        )

    async def callback(self, interaction: nextcord.Interaction):
        item_id = self.values[0]
        self.view.selected_item = item_id
        info = SHOP_ITEMS.get(item_id)
        storable = bool(info and info.get("storable", True))
        if not storable:
            self.view.selected_quantity = 1

        for child in self.view.children:
            if isinstance(child, QuantitySelect):
                child.disabled = not storable
                child.placeholder = f"Quantity: {self.view.selected_quantity}"

        self.placeholder = info["name"] if info else "Choose an item..."
        for option in self.options:
            option.default = option.value == item_id

        embed = shop_catalog_embed(
            selected_item_id=item_id,
            quantity=self.view.selected_quantity,
        )
        await interaction.response.edit_message(embed=embed, view=self.view)


class QuantitySelect(nextcord.ui.Select):
    def __init__(self):
        options = [
            nextcord.SelectOption(label=str(i), value=str(i))
            for i in range(1, MAX_INVENTORY_PER_POWERUP + 1)
        ]
        super().__init__(
            placeholder="Select quantity (default 1)...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="quantity_select",
        )

    async def callback(self, interaction: nextcord.Interaction):
        self.view.selected_quantity = int(self.values[0])
        self.placeholder = f"Quantity: {self.view.selected_quantity}"
        for option in self.options:
            option.default = option.value == self.values[0]

        if self.view.selected_item:
            embed = shop_catalog_embed(
                selected_item_id=self.view.selected_item,
                quantity=self.view.selected_quantity,
            )
            await interaction.response.edit_message(embed=embed, view=self.view)
            return

        await interaction.response.defer()

class PurchaseButton(nextcord.ui.Button):
    def __init__(self, powerup_cog_instance: ShopCog):
        super().__init__(label="Purchase", style=nextcord.ButtonStyle.green, custom_id="purchase_button")
        self.powerup_cog_instance = powerup_cog_instance

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer(ephemeral=True)

        if not self.view.selected_item:
            await interaction.followup.send("Pick an item first.", ephemeral=True)
            return
        
        selected_item_id = self.view.selected_item
        powerup_info = SHOP_ITEMS.get(selected_item_id)
        if not powerup_info:
            await interaction.followup.send("That item is not in the shop.", ephemeral=True)
            return

        selected_quantity = 1 if not powerup_info.get("storable", True) else self.view.selected_quantity

        economy_cog = self.powerup_cog_instance.bot.get_cog('Economy')
        if not economy_cog or not hasattr(economy_cog, 'get_user_balance') or not hasattr(economy_cog, 'deduct_user_balance'):
            await interaction.followup.send("Economy system is unavailable. Cannot complete purchase.", ephemeral=True)
            return

        total_cost = powerup_info["price"] * selected_quantity
        user_balance = await economy_cog.get_user_balance(interaction.user.id)

        if user_balance is None or user_balance < total_cost:
            await interaction.followup.send(f"You need {total_cost} coins, but have {user_balance or 0}.", ephemeral=True)
            return

        # General items are not stored. They run at checkout.
        if not powerup_info.get("storable", True):
            # Special handling for just_one_more powerup
            if selected_item_id == "just_one_more":
                # Check if user has already purchased this powerup today
                if await self.powerup_cog_instance.has_purchased_today(interaction.user.id, selected_item_id):
                    embed = nextcord.Embed(
                        title="⏰ Daily Limit Reached",
                        description=f"You can only purchase **Just One More** once per day (PST timezone)!\n\nNext purchase available tomorrow at midnight PST.",
                        color=nextcord.Color.red()
                    )
                    await interaction.followup.send(embed=embed, ephemeral=True)
                    return
                
                # Check if JJ3571 is in a voice chat
                target_user_id = powerup_info["target_user_id"]
                if not self.powerup_cog_instance.is_user_in_voice_chat(target_user_id):
                    target_user = interaction.guild.get_member(target_user_id)
                    target_name = target_user.display_name if target_user else "JJ3571"
                    
                    embed = nextcord.Embed(
                        title="JJ Not Available",
                        description=f"{target_name} must be in a voice channel to play just one more game!\n\nPlease wait until they're active and in voice chat.",
                        color=nextcord.Color.orange()
                    )
                    await interaction.followup.send(embed=embed, ephemeral=True)
                    return
                
                success = await economy_cog.deduct_user_balance(interaction.user.id, total_cost)
                if success:
                    # Record the daily purchase
                    await self.powerup_cog_instance.record_daily_purchase(interaction.user.id, selected_item_id)
                    
                    # Add money to JJ3571's trust fund
                    await economy_cog.add_to_trust_fund(powerup_info["target_user_id"], total_cost)
                    
                    # Send notification embed
                    target_user = interaction.guild.get_member(powerup_info["target_user_id"])
                    if target_user:
                        voice_channel_name = target_user.voice.channel.name if target_user.voice and target_user.voice.channel else "Unknown"
                        embed = nextcord.Embed(
                            title="🎮 Just One More!",
                            description=f"{interaction.user.mention} has purchased **Just One More** for {target_user.mention}!\n\nTime to play just one more game! ⏰ 1 hour duration\n🎧 Currently in: **{voice_channel_name}**",
                            color=nextcord.Color.orange()
                        )
                        embed.set_footer(text=f"💰 {total_cost} coins added to {target_user.display_name}'s trust fund")
                        
                        # Send to bot spam channel if available
                        bot_spam_channel = interaction.guild.get_channel(get_settings().get_int("bot_spam_id"))
                        if bot_spam_channel:
                            await bot_spam_channel.send(embed=embed)
                        
                        await interaction.followup.send(f"Successfully purchased {powerup_info['name']}! {target_user.mention} has been notified and {total_cost} coins added to their trust fund.", ephemeral=True)
                    else:
                        await interaction.followup.send(f"Purchased {powerup_info['name']} for {total_cost} coins! Target user not found but trust fund updated.", ephemeral=True)
                    
                    self.view.stop()
                else:
                    await interaction.followup.send("Transaction failed. Please try again.", ephemeral=True)
            elif selected_item_id == "art_request":
                # Show art request modal for user to input their request
                modal = ArtRequestModal(self.powerup_cog_instance, economy_cog, powerup_info, total_cost)
                
                # Since we already deferred, we need to use a different approach
                # Create a simple view with a button to trigger the modal
                view = ArtRequestTriggerView(modal)
                embed = nextcord.Embed(
                    title="🎨 Art Request - TheGiftedNut",
                    description=f"Click the button below to submit your art request.\n\n**Cost:** {total_cost} 🪙",
                    color=nextcord.Color.purple()
                )
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
                self.view.stop()
                return
            elif selected_item_id == REDIRECT_WATERBOARDS_TYPE:
                embed = nextcord.Embed(
                    title="Redirect Waterboards",
                    description=(
                        "Pick whose waterboards you'll take. Next you'll write what they do in "
                        f"exchange and choose 1 to {REDIRECT_MAX_DAYS} days.\n\n"
                        f"**Cost:** {coin_price(REDIRECT_PRICE_PER_DAY)} per day, charged only "
                        "if they accept."
                    ),
                    color=nextcord.Color.blue(),
                )
                await interaction.followup.send(
                    embed=embed,
                    view=RedirectTargetView(self.powerup_cog_instance),
                    ephemeral=True,
                )
                self.view.stop()
                return
            else:
                await interaction.followup.send("This item is not set up yet.", ephemeral=True)
            return

        # Each storable type has its own cap.
        owned = await self.powerup_cog_instance.get_user_powerup_count(
            interaction.user.id, selected_item_id
        )
        if owned + selected_quantity > MAX_INVENTORY_PER_POWERUP:
            remaining_slots = max(0, MAX_INVENTORY_PER_POWERUP - owned)
            name = powerup_info["name"]
            if remaining_slots == 0:
                await interaction.followup.send(
                    f"You already have {MAX_INVENTORY_PER_POWERUP} **{name}**. "
                    f"You can hold {MAX_INVENTORY_PER_POWERUP} of each powerup. Use some first.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"You can only purchase {remaining_slots} more **{name}**. "
                    f"You can hold {MAX_INVENTORY_PER_POWERUP} of each powerup.",
                    ephemeral=True,
                )
            return

        success = await economy_cog.deduct_user_balance(interaction.user.id, total_cost)
        
        if success:
            for _ in range(selected_quantity):
                await self.powerup_cog_instance.add_powerup_to_inventory(interaction.user.id, selected_item_id)
            # Create success message with optional activate button
            purchase_description = (
                f"Purchased {selected_quantity}x **{powerup_info['name']}** for {total_cost} coins!"
            )
            if powerup_info.get("single_active"):
                purchase_description += (
                    "\n\nOnly one can be active at a time. When it ends, use `/shop inventory` to start the next one."
                )
            success_embed = nextcord.Embed(
                title="✅ Purchase Successful!",
                description=purchase_description,
                color=nextcord.Color.green()
            )
            
            # Add activate button for storable powerups
            if powerup_info.get("storable", True):
                activate_view = ActivateNowView(selected_item_id, powerup_info['name'], self.powerup_cog_instance)
                await interaction.followup.send(embed=success_embed, view=activate_view, ephemeral=True)
            else:
                await interaction.followup.send(embed=success_embed, ephemeral=True)
            
            self.view.stop()
        else:
            await interaction.followup.send("Transaction failed. Please try again.", ephemeral=True)

class ArtRequestsButton(nextcord.ui.Button):
    def __init__(self, cog: ShopCog):
        super().__init__(
            label="Art Requests",
            style=nextcord.ButtonStyle.secondary,
            custom_id="shop_art_requests",
        )
        self.cog = cog

    async def callback(self, interaction: nextcord.Interaction):
        await self.cog.present_art_requests(interaction)


class PowerupInventoryView(nextcord.ui.View):
    def __init__(
        self,
        bot: commands.Bot,
        user_id: int,
        cog: ShopCog,
        inventory_items: list,
        timeout=180,
        *,
        show_art_requests: bool = False,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.user_id = user_id
        self.cog = cog
        
        for powerup_type, quantity in inventory_items:
            if quantity > 0:
                powerup_info = POWERUP_TYPES.get(powerup_type)
                if powerup_info:
                    self.add_item(UsePowerupButton(powerup_type, powerup_info['name'], self.cog))
        if show_art_requests:
            self.add_item(ArtRequestsButton(self.cog))

class ActivateNowView(nextcord.ui.View):
    def __init__(self, powerup_type: str, powerup_name: str, cog: ShopCog, timeout=300):
        super().__init__(timeout=timeout)
        self.add_item(ActivateNowButton(powerup_type, powerup_name, cog))

class ActivateNowButton(nextcord.ui.Button):
    def __init__(self, powerup_type: str, powerup_name: str, cog: ShopCog):
        super().__init__(label=f"🚀 Activate {powerup_name}", style=nextcord.ButtonStyle.success, custom_id=f"activate_{powerup_type}")
        self.powerup_type = powerup_type
        self.cog = cog

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer(ephemeral=True)

        # Check if user still has this powerup in inventory
        inventory = await self.cog.get_user_inventory(interaction.user.id)
        has_powerup = any(ptype == self.powerup_type and qty > 0 for ptype, qty in inventory)

        if not has_powerup:
            await interaction.followup.send(f"You no longer have {POWERUP_TYPES[self.powerup_type]['name']} in your inventory.", ephemeral=True)
            return

        # Remove one from inventory
        removed = await self.cog.remove_powerup_from_inventory(interaction.user.id, self.powerup_type)
        if not removed:
            await interaction.followup.send("Unable to remove powerup from inventory.", ephemeral=True)
            return

        # Apply the powerup effect. Single-active charges go through activate_powerup
        # so a second one cannot start while the first is still running.
        powerup_info = POWERUP_TYPES[self.powerup_type]
        if powerup_info.get("single_active"):
            success = await self.cog.activate_powerup(
                interaction.user.id, self.powerup_type, powerup_info["duration_hours"]
            )
        else:
            success = await self.cog.apply_powerup_effect(interaction.user.id, self.powerup_type)
        if success:
            if powerup_info.get("effect_type") == "repel":
                message = await self.cog.repel_activation_message(interaction.user.id)
                await interaction.followup.send(f"✅ {message}", ephemeral=True)
            elif powerup_info.get("duration"):
                await interaction.followup.send(f"✅ Successfully activated {powerup_info['name']}! Duration: {powerup_info['duration']}", ephemeral=True)
            else:
                await interaction.followup.send(f"✅ Successfully activated {powerup_info['name']}!", ephemeral=True)
            
            # Disable this button since it was used
            self.disabled = True
            self.label = "✅ Activated!"
            self.style = nextcord.ButtonStyle.secondary
            try:
                await interaction.edit_original_message(view=self.view)
            except:
                pass  # In case the message can't be edited
        else:
            # If activation failed, add the powerup back to inventory
            await self.cog.add_powerup_to_inventory(interaction.user.id, self.powerup_type)
            if powerup_info.get("single_active") and await self.cog.is_powerup_active(
                interaction.user.id, self.powerup_type
            ):
                await interaction.followup.send(
                    self.cog.already_active_message(self.powerup_type), ephemeral=True
                )
            else:
                await interaction.followup.send("Failed to activate powerup. It has been returned to your inventory.", ephemeral=True)

class UsePowerupButton(nextcord.ui.Button):
    def __init__(self, powerup_type: str, powerup_name: str, cog: ShopCog):
        super().__init__(label=f"Use {powerup_name}", style=nextcord.ButtonStyle.primary, custom_id=f"use_{powerup_type}")
        self.powerup_type = powerup_type
        self.cog = cog

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer(ephemeral=True)

        inventory = await self.cog.get_user_inventory(interaction.user.id)
        has_powerup = any(ptype == self.powerup_type and qty > 0 for ptype, qty in inventory)

        if not has_powerup:
            await interaction.followup.send(f"You no longer have {POWERUP_TYPES[self.powerup_type]['name']}.", ephemeral=True)
            return

        removed = await self.cog.remove_powerup_from_inventory(interaction.user.id, self.powerup_type)
        if not removed:
            await interaction.followup.send(f"Failed to use. It might have been used already.", ephemeral=True)
            return

        powerup_info = POWERUP_TYPES.get(self.powerup_type)
        activated = await self.cog.activate_powerup(interaction.user.id, self.powerup_type, powerup_info["duration_hours"])

        if activated:
            if powerup_info.get("effect_type") == "repel":
                message = await self.cog.repel_activation_message(interaction.user.id)
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.followup.send(f"Used {powerup_info['name']}! Lasts {powerup_info['duration_hours']} hour(s).", ephemeral=True)
            
            new_inventory_items = await self.cog.get_user_inventory(interaction.user.id)
            new_embed, new_view = self.cog.render_inventory(
                interaction.user.display_name,
                interaction.user.id,
                new_inventory_items,
                empty_text="Your inventory is now empty.",
            )
            await interaction.edit_original_message(embed=new_embed, view=new_view)
        else:
            await self.cog.add_powerup_to_inventory(interaction.user.id, self.powerup_type)
            if powerup_info.get("single_active") and await self.cog.is_powerup_active(
                interaction.user.id, self.powerup_type
            ):
                await interaction.followup.send(
                    self.cog.already_active_message(self.powerup_type), ephemeral=True
                )
            else:
                await interaction.followup.send(f"Failed to activate {powerup_info['name']}. Returned to inventory. (Check bot console for errors like missing roles/permissions).", ephemeral=True)

class ActivePowerupsView(nextcord.ui.View):
    def __init__(self, bot: commands.Bot, user_id: int, cog: ShopCog, active_powerups: list, timeout=180):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.user_id = user_id
        self.cog = cog
        current_time = int(time.time())

        for powerup_type, end_time in active_powerups:
            if end_time > current_time: # Only add buttons for genuinely active ones
                powerup_info = POWERUP_TYPES.get(powerup_type)
                if powerup_info:
                    self.add_item(DeactivatePowerupButton(powerup_type, powerup_info['name'], self.cog))

class DeactivatePowerupButton(nextcord.ui.Button):
    def __init__(self, powerup_type: str, powerup_name: str, cog: ShopCog):
        super().__init__(label=f"Deactivate {powerup_name}", style=nextcord.ButtonStyle.red, custom_id=f"deactivate_{powerup_type}")
        self.powerup_type = powerup_type
        self.cog = cog

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer(ephemeral=True)
        user_id = interaction.user.id
        powerup_info = POWERUP_TYPES.get(self.powerup_type)

        if not powerup_info:
            await interaction.followup.send("Could not find information for this powerup to deactivate.", ephemeral=True)
            return

        # Attempt to remove the effect
        await self.cog.remove_powerup_effect(user_id, self.powerup_type)

        async with self.cog.bot.pg_pool.acquire() as db:
            await db.execute(
                f'DELETE FROM "{_PU}".active_powerups WHERE user_id = $1 AND powerup_type = $2',
                user_id,
                self.powerup_type,
            )

        await interaction.followup.send(f"{powerup_info['name']} has been deactivated.", ephemeral=True)

        # Refresh the active powerups message
        active_powerups_data = await self.cog.get_active_powerups_for_user(user_id)
        current_time = int(time.time())
        new_embed = nextcord.Embed(title=f"{interaction.user.display_name}'s Active Powerups", color=nextcord.Color.purple())
        
        if not active_powerups_data:
            new_embed.description = "You have no active powerups."
            await interaction.edit_original_message(embed=new_embed, view=None)
            return

        new_view = ActivePowerupsView(self.cog.bot, user_id, self.cog, active_powerups_data)

        for p_type, end_time in active_powerups_data:
            p_info = POWERUP_TYPES.get(p_type)
            if p_info:
                remaining_seconds = end_time - current_time
                if remaining_seconds > 0:
                    hours, remainder = divmod(remaining_seconds, 3600)
                    minutes, seconds = divmod(remainder, 60)
                    time_str = ""
                    if hours > 0: time_str += f"{hours}h "
                    if minutes > 0: time_str += f"{minutes}m "
                    if seconds > 0 or not time_str: time_str += f"{seconds}s"
                    new_embed.add_field(name=f"{p_info['name']}", value=f"Ends in: {time_str.strip()}", inline=False)
                else:
                    new_embed.add_field(name=f"{p_info['name']}", value="Expired (pending removal)", inline=False)
        
        if not new_embed.fields:
            new_embed.description = "You have no active powerups to display."
            await interaction.edit_original_message(embed=new_embed, view=None)
            return
        
        if not new_view.children: # If all buttons were removed because all powerups expired/deactivated
            await interaction.edit_original_message(embed=new_embed, view=None)
        else:
            await interaction.edit_original_message(embed=new_embed, view=new_view)

class ArtRequestTriggerView(nextcord.ui.View):
    def __init__(self, modal: 'ArtRequestModal'):
        super().__init__(timeout=300)
        self.modal = modal

    @nextcord.ui.button(label="📝 Submit Art Request", style=nextcord.ButtonStyle.primary)
    async def submit_request(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        await interaction.response.send_modal(self.modal)

class RedirectTargetSelect(nextcord.ui.UserSelect):
    def __init__(self, cog: ShopCog):
        super().__init__(placeholder="Whose waterboards will you take?", min_values=1, max_values=1)
        self.cog = cog

    async def callback(self, interaction: nextcord.Interaction):
        picked = self.values.members or self.values.users
        target = picked[0] if picked else None
        problem = await self.cog.redirect_target_problem(interaction.user.id, target)
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return
        await interaction.response.send_modal(RedirectTermsModal(self.cog, target))


class RedirectTargetView(nextcord.ui.View):
    def __init__(self, cog: ShopCog):
        super().__init__(timeout=300)
        self.add_item(RedirectTargetSelect(cog))


class RedirectTermsModal(nextcord.ui.Modal):
    def __init__(self, cog: ShopCog, target):
        super().__init__("Redirect Waterboards", timeout=300)
        self.cog = cog
        self.target = target

        self.terms = nextcord.ui.TextInput(
            label="What do they do in exchange?",
            placeholder="The terms they'll see before accepting...",
            style=nextcord.TextInputStyle.paragraph,
            max_length=REDIRECT_TERMS_MAX_LENGTH,
            required=True,
        )
        self.days = nextcord.ui.TextInput(
            label=f"How many days? (1-{REDIRECT_MAX_DAYS})",
            placeholder="1",
            style=nextcord.TextInputStyle.short,
            min_length=1,
            max_length=2,
            required=True,
        )
        self.add_item(self.terms)
        self.add_item(self.days)

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.cog.send_redirect_offer(interaction, self.target, self.terms.value, self.days.value)


# Offer buttons stay valid after a restart: timeout is None, custom_ids are
# stable, and ShopCog.register_persistent_views() registers one view for every DM.
# The redirect id lives in the embed footer, not on the view instance.
class RedirectOfferView(nextcord.ui.View):
    def __init__(self, cog: ShopCog):
        super().__init__(timeout=None)
        self.cog = cog

    @nextcord.ui.button(label="Accept", style=nextcord.ButtonStyle.green, custom_id="redirect_waterboards_accept")
    async def accept_offer(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        await self.cog.answer_redirect_offer(interaction, accept=True)

    @nextcord.ui.button(label="Deny", style=nextcord.ButtonStyle.red, custom_id="redirect_waterboards_deny")
    async def deny_offer(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        await self.cog.answer_redirect_offer(interaction, accept=False)


class ArtRequestModal(nextcord.ui.Modal):
    def __init__(self, powerup_cog_instance: ShopCog, economy_cog, powerup_info: dict, total_cost: int):
        super().__init__("Art Request - TheGiftedNut", timeout=300)  # 5 minute timeout
        self.powerup_cog_instance = powerup_cog_instance
        self.economy_cog = economy_cog
        self.powerup_info = powerup_info
        self.total_cost = total_cost

        self.request_description = nextcord.ui.TextInput(
            label="Art Request Description",
            placeholder="Describe your custom artwork request in detail...",
            style=nextcord.TextInputStyle.paragraph,
            max_length=2000,
            required=True
        )
        self.add_item(self.request_description)

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer(ephemeral=True)
        
        # Deduct payment
        success = await self.economy_cog.deduct_user_balance(interaction.user.id, self.total_cost)
        if not success:
            await interaction.followup.send("Transaction failed. Please try again.", ephemeral=True)
            return
        
        # Create art request
        request_id = await self.powerup_cog_instance.create_art_request(
            requester_user_id=interaction.user.id,
            artist_user_id=self.powerup_info["target_user_id"],
            request_description=self.request_description.value,
            amount_paid=self.total_cost
        )
        
        # Send confirmation to purchaser
        embed = nextcord.Embed(
            title="🎨 Art Request Submitted",
            description=f"Your art request has been submitted to TheGiftedNut!\n\n**Request ID:** #{request_id}\n**Amount:** {self.total_cost} 🪙",
            color=nextcord.Color.purple()
        )
        embed.add_field(name="Your Request", value=self.request_description.value[:1000] + ("..." if len(self.request_description.value) > 1000 else ""), inline=False)
        embed.set_footer(text="TheGiftedNut will be notified and can accept or decline your request.")
        
        await interaction.followup.send(embed=embed, ephemeral=True)
        
        # Send notification to bot spam channel
        bot_spam_channel = interaction.guild.get_channel(get_settings().get_int("bot_spam_id"))
        if bot_spam_channel:
            artist_user = interaction.guild.get_member(self.powerup_info["target_user_id"])
            public_embed = nextcord.Embed(
                title="🎨 New Art Request!",
                description=f"{interaction.user.mention} has commissioned art from {artist_user.mention if artist_user else 'TheGiftedNut'}!",
                color=nextcord.Color.purple()
            )
            public_embed.add_field(name="Request ID", value=f"#{request_id}", inline=True)
            public_embed.add_field(name="Commission Value", value=f"{self.total_cost} 🪙", inline=True)
            await bot_spam_channel.send(embed=public_embed)

class ArtRequestManagementView(nextcord.ui.View):
    def __init__(self, powerup_cog_instance: ShopCog, request_details: tuple):
        super().__init__(timeout=None)  # Persistent view
        self.powerup_cog_instance = powerup_cog_instance
        self.request_id, self.requester_user_id, self.artist_user_id, self.request_description, \
        self.purchase_date, self.status, self.completion_date, self.rejection_reason, self.amount_paid = request_details

    @nextcord.ui.button(label="✅ Complete Request", style=nextcord.ButtonStyle.green)
    async def complete_request(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        # Only allow the artist (Nut) to complete requests
        if interaction.user.id != self.artist_user_id:
            await interaction.response.send_message("Only TheGiftedNut can complete art requests.", ephemeral=True)
            return
        
        await interaction.response.defer()
        
        # Complete the request
        await self.powerup_cog_instance.complete_art_request(self.request_id)
        
        # Add money to artist's trust fund
        economy_cog = self.powerup_cog_instance.bot.get_cog('Economy')
        if economy_cog:
            await economy_cog.add_to_trust_fund(self.artist_user_id, self.amount_paid)
        
        # Send completion notification
        embed = nextcord.Embed(
            title="✅ Art Request Completed",
            description=f"Request #{self.request_id} has been marked as completed!",
            color=nextcord.Color.green()
        )
        embed.add_field(name="Commission Value", value=f"{self.amount_paid} 🪙 → Trust Fund", inline=True)
        
        # Disable buttons
        for item in self.children:
            item.disabled = True
        
        await interaction.followup.send(embed=embed)
        await interaction.edit_original_message(view=self)

    @nextcord.ui.button(label="❌ Reject Request", style=nextcord.ButtonStyle.red)
    async def reject_request(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        # Only allow the artist (Nut) to reject requests
        if interaction.user.id != self.artist_user_id:
            await interaction.response.send_message("Only TheGiftedNut can reject art requests.", ephemeral=True)
            return
        
        # Show rejection reason modal
        modal = ArtRejectionModal(self.powerup_cog_instance, self.request_id, self.requester_user_id, self.amount_paid)
        await interaction.response.send_modal(modal)

class ArtRejectionModal(nextcord.ui.Modal):
    def __init__(self, powerup_cog_instance: ShopCog, request_id: int, requester_user_id: int, amount_paid: int):
        super().__init__("Reject Art Request", timeout=300)
        self.powerup_cog_instance = powerup_cog_instance
        self.request_id = request_id
        self.requester_user_id = requester_user_id
        self.amount_paid = amount_paid

        self.rejection_reason = nextcord.ui.TextInput(
            label="Rejection Reason",
            placeholder="Explain why this request cannot be completed...",
            style=nextcord.TextInputStyle.paragraph,
            max_length=500,
            required=True
        )
        self.add_item(self.rejection_reason)

    async def callback(self, interaction: nextcord.Interaction):
        await interaction.response.defer()
        
        # Reject the request
        await self.powerup_cog_instance.reject_art_request(self.request_id, self.rejection_reason.value)
        
        # Refund the requester
        economy_cog = self.powerup_cog_instance.bot.get_cog('Economy')
        if economy_cog:
            await economy_cog.update_balance(self.requester_user_id, self.amount_paid)
        
        # Send rejection notification
        embed = nextcord.Embed(
            title="❌ Art Request Rejected",
            description=f"Request #{self.request_id} has been rejected and refunded.",
            color=nextcord.Color.red()
        )
        embed.add_field(name="Reason", value=self.rejection_reason.value, inline=False)
        embed.add_field(name="Refund", value=f"{self.amount_paid} 🪙 returned to requester", inline=True)
        
        await interaction.followup.send(embed=embed)

async def setup(bot):
    cog_instance = ShopCog(bot)
    await cog_instance.create_tables()
    bot.add_cog(cog_instance)
    boot_print("ShopCog has been loaded.")
