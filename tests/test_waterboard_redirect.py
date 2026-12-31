"""Redirect Waterboards: shop offers, charge-on-accept, and redirected hits.

Offer and queue rows live in ``powerups.waterboard_redirects`` and
``powerups.waterboard_redirect_queue``; those tests need ``DATABASE_URL``.
The waterboard side uses a fake ShopCog so it runs without Postgres.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import nextcord
import pytest
import pytest_asyncio
from nextcord.ext import commands

import main_bot.cogs.production.waterboard_v3 as waterboard_mod
from main_bot.cogs.production.shop import (
    CATEGORY_GENERAL,
    REDIRECT_DAY_SECONDS,
    REDIRECT_MAX_DAYS,
    REDIRECT_OFFER_TTL_SECONDS,
    REDIRECT_PRICE_PER_DAY,
    REDIRECT_WATERBOARDS_TYPE,
    SHOP_ITEMS,
    ShopCog,
    parse_redirect_days,
    redirect_cost,
    redirect_id_from_message,
    redirect_offer_embed,
)
from main_bot.cogs.production.waterboard_v3 import WaterboardCog3
from main_bot.guild_settings import GuildSettings

BUYER = 9_100_001
PROTECTED = 9_100_002
ATTACKER = 9_100_003
NOW = 1_800_000_000.0
WATER_CATEGORY = 4242


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_redirect_item_is_a_general_item_priced_per_day() -> None:
    info = SHOP_ITEMS[REDIRECT_WATERBOARDS_TYPE]
    assert info["name"] == "Redirect Waterboards"
    assert info["category"] == CATEGORY_GENERAL
    assert info["storable"] is False
    assert info["price"] == REDIRECT_PRICE_PER_DAY == 1000
    assert len(info["description"]) <= 100


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", 1), (" 3 ", 3), (str(REDIRECT_MAX_DAYS), REDIRECT_MAX_DAYS), ("0", None),
     (str(REDIRECT_MAX_DAYS + 1), None), ("-2", None), ("two", None), ("", None), ("1.5", None)],
)
def test_parse_redirect_days(raw: str, expected: int | None) -> None:
    assert parse_redirect_days(raw) == expected


def test_redirect_cost_is_per_day() -> None:
    assert redirect_cost(1) == 1000
    assert redirect_cost(7) == 7000


def test_offer_embed_round_trips_the_redirect_id() -> None:
    embed = redirect_offer_embed(77, "<@1>", 3, "Carry my bags")
    assert "3 days" in embed.description
    assert "72 hours" in embed.description
    assert embed.fields[0].value == "Carry my bags"
    message = MagicMock()
    message.embeds = [embed]
    assert redirect_id_from_message(message) == 77
    message.embeds = []
    assert redirect_id_from_message(message) is None


# ---------------------------------------------------------------------------
# ShopCog offers (Postgres)
# ---------------------------------------------------------------------------


@pytest.fixture
def economy() -> MagicMock:
    econ = MagicMock()
    econ.get_user_balance = AsyncMock(return_value=100_000)
    econ.deduct_user_balance = AsyncMock(return_value=True)
    return econ


@pytest.fixture
def shop(pg_pool, economy: MagicMock) -> ShopCog:
    bot = MagicMock(spec=commands.Bot)
    bot.wait_until_ready = AsyncMock()
    bot.pg_pool = pg_pool
    bot.get_cog = MagicMock(side_effect=lambda name: economy if name == "Economy" else None)
    bot.get_user = MagicMock(return_value=None)
    bot.fetch_user = AsyncMock(return_value=MagicMock(send=AsyncMock()))
    with patch("nextcord.ext.tasks.Loop.start", MagicMock()):
        return ShopCog(bot)


@pytest_asyncio.fixture
async def _clean_redirects(pg_pool):
    async def _wipe() -> None:
        async with pg_pool.acquire() as conn:
            await conn.execute('DELETE FROM "powerups".waterboard_redirect_queue')
            await conn.execute('DELETE FROM "powerups".waterboard_redirects')

    await _wipe()
    yield
    await _wipe()


def _member(uid: int, *, bot: bool = False) -> MagicMock:
    m = MagicMock()
    m.id = uid
    m.bot = bot
    m.mention = f"<@{uid}>"
    return m


@pytest.mark.usefixtures("_clean_redirects")
class TestRedirectOffers:
    @pytest.mark.asyncio
    async def test_one_open_offer_per_protected_person(self, shop: ShopCog) -> None:
        first = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 2, now=NOW)
        second = await shop.create_redirect_offer(ATTACKER, PROTECTED, "Laundry", 1, now=NOW)
        assert first is not None
        assert second is None

    @pytest.mark.asyncio
    async def test_target_problems(self, shop: ShopCog) -> None:
        assert await shop.redirect_target_problem(BUYER, None) == "Pick someone first."
        assert "your own" in await shop.redirect_target_problem(BUYER, _member(BUYER))
        assert "Bots" in await shop.redirect_target_problem(BUYER, _member(5, bot=True))
        assert await shop.redirect_target_problem(BUYER, _member(PROTECTED)) is None
        await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 2)
        assert "already has" in await shop.redirect_target_problem(ATTACKER, _member(PROTECTED))

    @pytest.mark.asyncio
    async def test_accept_charges_per_day_and_starts_the_clock(
        self, shop: ShopCog, economy: MagicMock
    ) -> None:
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 3, now=NOW)
        accepted_at = NOW + 60
        outcome, row = await shop.accept_redirect(redirect_id, PROTECTED, now=accepted_at)
        assert outcome == "accepted"
        economy.deduct_user_balance.assert_awaited_once_with(BUYER, 3000)
        assert row["ends_at"] == accepted_at + 3 * REDIRECT_DAY_SECONDS
        active = await shop.get_active_redirect(PROTECTED, now=accepted_at + 10)
        assert active["buyer_user_id"] == BUYER
        assert await shop.get_active_redirect(PROTECTED, now=row["ends_at"] + 1) is None

        again, _ = await shop.accept_redirect(redirect_id, PROTECTED, now=accepted_at + 5)
        assert again == "closed"
        economy.deduct_user_balance.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_deny_charges_nothing_and_frees_the_person(
        self, shop: ShopCog, economy: MagicMock
    ) -> None:
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 2, now=NOW)
        outcome, row = await shop.deny_redirect(redirect_id, PROTECTED)
        assert outcome == "denied"
        assert row["status"] == "denied"
        economy.deduct_user_balance.assert_not_awaited()
        assert await shop.create_redirect_offer(ATTACKER, PROTECTED, "Laundry", 1, now=NOW) is not None

    @pytest.mark.asyncio
    async def test_only_the_protected_person_can_answer(
        self, shop: ShopCog, economy: MagicMock
    ) -> None:
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 2, now=NOW)
        assert (await shop.accept_redirect(redirect_id, BUYER, now=NOW))[0] == "not_yours"
        assert (await shop.deny_redirect(redirect_id, ATTACKER))[0] == "not_yours"
        economy.deduct_user_balance.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_short_balance_on_accept_cancels_without_charging(
        self, shop: ShopCog, economy: MagicMock
    ) -> None:
        economy.deduct_user_balance.return_value = False
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 2, now=NOW)
        outcome, row = await shop.accept_redirect(redirect_id, PROTECTED, now=NOW + 1)
        assert outcome == "unpaid"
        assert row["status"] == "failed"
        assert await shop.get_active_redirect(PROTECTED, now=NOW + 2) is None

    @pytest.mark.asyncio
    async def test_unanswered_offers_expire_without_charging(
        self, shop: ShopCog, economy: MagicMock
    ) -> None:
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 2, now=NOW)
        late = NOW + REDIRECT_OFFER_TTL_SECONDS + 1
        outcome, _ = await shop.accept_redirect(redirect_id, PROTECTED, now=late)
        assert outcome == "expired"
        economy.deduct_user_balance.assert_not_awaited()

        other = await shop.create_redirect_offer(ATTACKER, PROTECTED, "Laundry", 1, now=late)
        offers, contracts = await shop.expire_stale_redirects(
            now=late + REDIRECT_OFFER_TTL_SECONDS + 1
        )
        assert [r["redirect_id"] for r in offers] == [other]
        assert contracts == []

    @pytest.mark.asyncio
    async def test_finished_contracts_expire(self, shop: ShopCog) -> None:
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 1, now=NOW)
        _, row = await shop.accept_redirect(redirect_id, PROTECTED, now=NOW)
        offers, contracts = await shop.expire_stale_redirects(now=row["ends_at"])
        assert offers == []
        assert [r["redirect_id"] for r in contracts] == [redirect_id]

    @pytest.mark.asyncio
    async def test_queue_claims_oldest_and_requeues_misses(self, shop: ShopCog) -> None:
        redirect_id = await shop.create_redirect_offer(BUYER, PROTECTED, "Dishes", 1, now=NOW)
        _, redirect = await shop.accept_redirect(redirect_id, PROTECTED, now=NOW)
        first = await shop.queue_redirected_waterboard(redirect, ATTACKER, now=NOW + 1)
        second = await shop.queue_redirected_waterboard(
            redirect, ATTACKER + 1, allow_retaliate=False, now=NOW + 2
        )
        assert await shop.queued_redirect_buyers() == [BUYER]
        assert await shop.count_queued_waterboards(BUYER) == 2

        row = await shop.claim_next_queued_waterboard(BUYER)
        assert row["queue_id"] == first
        assert row["allow_retaliate"] is True
        await shop.finish_queued_waterboard(row["queue_id"], delivered=False)
        assert await shop.count_queued_waterboards(BUYER) == 2

        row = await shop.claim_next_queued_waterboard(BUYER)
        assert row["queue_id"] == first
        await shop.finish_queued_waterboard(row["queue_id"], delivered=True)

        row = await shop.claim_next_queued_waterboard(BUYER)
        assert row["queue_id"] == second
        await shop.requeue_interrupted_waterboards()
        assert await shop.count_queued_waterboards(BUYER) == 1


# ---------------------------------------------------------------------------
# Waterboard side (fake ShopCog, no Postgres)
# ---------------------------------------------------------------------------


class _FakeShop:
    def __init__(self, redirect=None, queued=None):
        self.redirect = redirect
        self.queued = list(queued or [])
        self.queue_calls: list[tuple] = []
        self.finished: list[tuple[int, bool]] = []

    async def get_active_redirect(self, user_id: int):
        if self.redirect and self.redirect["protected_user_id"] == user_id:
            return self.redirect
        return None

    async def queue_redirected_waterboard(self, redirect, attacker_id, *, allow_retaliate=True):
        self.queue_calls.append((redirect["redirect_id"], attacker_id, allow_retaliate))
        return len(self.queue_calls)

    async def claim_next_queued_waterboard(self, buyer_id: int):
        return self.queued.pop(0) if self.queued else None

    async def count_queued_waterboards(self, buyer_id: int) -> int:
        return len(self.queued)

    async def finish_queued_waterboard(self, queue_id: int, *, delivered: bool) -> None:
        self.finished.append((queue_id, delivered))


REDIRECT = {"redirect_id": 5, "buyer_user_id": BUYER, "protected_user_id": PROTECTED}


def _voice_member(uid: int, *, category_id: int | None = 1, in_voice: bool = True) -> MagicMock:
    m = MagicMock(spec=nextcord.Member)
    m.id = uid
    m.bot = False
    m.name = f"user_{uid}"
    m.mention = f"<@{uid}>"
    m.send = AsyncMock()
    if in_voice:
        m.voice = MagicMock()
        m.voice.channel = MagicMock()
        m.voice.channel.id = 600
        m.voice.channel.category_id = category_id
    else:
        m.voice = None
    return m


@pytest.fixture
def wb(monkeypatch: pytest.MonkeyPatch) -> WaterboardCog3:
    gs = GuildSettings(guild_id=1, values={"waterboard_category_id": WATER_CATEGORY})
    monkeypatch.setattr(waterboard_mod, "get_settings", lambda: gs)
    bot = MagicMock(spec=commands.Bot)
    bot.wait_until_ready = AsyncMock()
    bot.pg_pool = MagicMock()
    with patch.object(WaterboardCog3.cleanup_exempt_users, "start", MagicMock()):
        cog = WaterboardCog3(bot)
    cog.get_active_exemption = AsyncMock(return_value=None)
    cog.target_has_active_repel = AsyncMock(return_value=True)
    cog._charge_waterboard = AsyncMock(return_value=(200, 400, None))
    return cog


def _wire(cog: WaterboardCog3, shop: _FakeShop, members: dict[int, MagicMock]) -> MagicMock:
    guild = MagicMock(spec=nextcord.Guild)
    guild.get_member = MagicMock(side_effect=members.get)
    guild.get_channel = MagicMock(return_value=None)
    guild.me = _voice_member(1)
    cog.bot.get_cog = MagicMock(side_effect=lambda name: shop if name == "ShopCog" else None)
    cog.bot.get_guild = MagicMock(return_value=guild)
    return guild


def _interaction(guild: MagicMock, user_id: int = ATTACKER) -> MagicMock:
    ix = MagicMock(spec=nextcord.Interaction)
    ix.user = _voice_member(user_id)
    ix.guild = guild
    ix.response = MagicMock()
    ix.response.send_message = AsyncMock()
    ix.followup = MagicMock()
    ix.followup.send = AsyncMock()
    return ix


class TestRedirectedWaterboards:
    @pytest.mark.asyncio
    async def test_buyer_offline_queues_and_charges_against_the_buyer(self, wb: WaterboardCog3) -> None:
        shop = _FakeShop(REDIRECT)
        guild = _wire(wb, shop, {})
        ix = _interaction(guild)
        with patch.object(wb, "start_redirect_delivery") as start:
            await wb.waterboard.callback(wb, ix, _voice_member(PROTECTED))

        charged = wb._charge_waterboard.await_args
        assert charged.args[0] == ATTACKER
        assert charged.args[1].id == BUYER
        assert charged.kwargs["check_exemption"] is False
        assert shop.queue_calls == [(5, ATTACKER, True)]
        start.assert_not_called()
        wb.target_has_active_repel.assert_not_awaited()
        embed = ix.response.send_message.await_args.kwargs["embed"]
        assert embed.title == "Waterboard Redirected"
        assert "wait" in embed.description

    @pytest.mark.asyncio
    async def test_buyer_in_dry_voice_starts_delivery(self, wb: WaterboardCog3) -> None:
        shop = _FakeShop(REDIRECT)
        guild = _wire(wb, shop, {BUYER: _voice_member(BUYER)})
        ix = _interaction(guild)
        with patch.object(wb, "start_redirect_delivery") as start:
            await wb.enhanced_waterboard.callback(wb, ix, _voice_member(PROTECTED))
        start.assert_called_once_with(BUYER)
        assert wb._charge_waterboard.await_args.kwargs.get("cost_multiplier", 1.0) == 1.0
        assert "on its way" in ix.response.send_message.await_args.kwargs["embed"].description

    @pytest.mark.asyncio
    async def test_buyer_inside_the_water_waits_in_line(self, wb: WaterboardCog3) -> None:
        shop = _FakeShop(REDIRECT)
        guild = _wire(wb, shop, {BUYER: _voice_member(BUYER, category_id=WATER_CATEGORY)})
        ix = _interaction(guild)
        with patch.object(wb, "start_redirect_delivery") as start:
            await wb.waterboard.callback(wb, ix, _voice_member(PROTECTED))
        start.assert_not_called()
        assert shop.queue_calls

    @pytest.mark.asyncio
    async def test_pardon_on_the_protected_person_blocks_before_redirect(
        self, wb: WaterboardCog3
    ) -> None:
        shop = _FakeShop(REDIRECT)
        guild = _wire(wb, shop, {})
        wb.get_active_exemption = AsyncMock(return_value=NOW)
        ix = _interaction(guild)
        await wb.enhanced_waterboard.callback(wb, ix, _voice_member(PROTECTED))
        assert shop.queue_calls == []
        wb._charge_waterboard.assert_not_awaited()
        assert ix.response.send_message.await_args.kwargs["embed"].title == "Exempt User"

    @pytest.mark.asyncio
    async def test_retaliate_redirect_is_free_and_does_not_chain_retaliates(
        self, wb: WaterboardCog3
    ) -> None:
        shop = _FakeShop({**REDIRECT, "protected_user_id": ATTACKER})
        guild = _wire(wb, shop, {ATTACKER: _voice_member(ATTACKER)})
        victim = 9_100_009
        ix = _interaction(guild, user_id=victim)
        wb.grant_retaliate_token(victim, ATTACKER)
        wb.record_free_waterboard = AsyncMock()
        with patch.object(wb, "present_quicktime", new=AsyncMock(return_value=True)):
            await wb.retaliate.callback(wb, ix)
        wb.record_free_waterboard.assert_awaited_once_with(BUYER)
        wb._charge_waterboard.assert_not_awaited()
        assert shop.queue_calls == [(5, victim, False)]

    @pytest.mark.asyncio
    async def test_delivery_warns_then_runs_each_queued_hit(self, wb: WaterboardCog3) -> None:
        rows = [
            {"queue_id": 1, "attacker_user_id": ATTACKER, "protected_user_id": PROTECTED, "allow_retaliate": True},
            {"queue_id": 2, "attacker_user_id": ATTACKER, "protected_user_id": PROTECTED, "allow_retaliate": False},
        ]
        shop = _FakeShop(queued=rows)
        buyer = _voice_member(BUYER)
        attacker = _voice_member(ATTACKER)
        _wire(wb, shop, {BUYER: buyer, ATTACKER: attacker})
        wb.get_waterboard_channels = MagicMock(return_value=[object()] * 10)
        wb.waterboard_user = AsyncMock(return_value=True)
        wb._redirect_deliveries.add(BUYER)
        with patch.object(waterboard_mod.asyncio, "sleep", new=AsyncMock()):
            await wb._deliver_redirected_waterboards(BUYER)

        buyer.send.assert_awaited_once()
        reckoning = buyer.send.await_args.kwargs["embed"]
        assert reckoning.title == "Your reckoning has caught up to you"
        assert "2 waterboards are" in reckoning.description
        first, second = wb.waterboard_user.await_args_list
        assert first.args == (None, buyer)
        assert first.kwargs["caused_by"] is attacker
        assert first.kwargs["grant_retaliate"] is True
        assert second.kwargs["grant_retaliate"] is False
        assert shop.finished == [(1, True), (2, True)]
        assert BUYER not in wb._redirect_deliveries

    @pytest.mark.asyncio
    async def test_delivery_that_misses_goes_back_in_line(self, wb: WaterboardCog3) -> None:
        rows = [
            {"queue_id": 1, "attacker_user_id": ATTACKER, "protected_user_id": PROTECTED, "allow_retaliate": True},
            {"queue_id": 2, "attacker_user_id": ATTACKER, "protected_user_id": PROTECTED, "allow_retaliate": True},
        ]
        shop = _FakeShop(queued=rows)
        _wire(wb, shop, {BUYER: _voice_member(BUYER)})
        wb.get_waterboard_channels = MagicMock(return_value=[object()] * 10)
        wb.waterboard_user = AsyncMock(return_value=False)
        await wb._deliver_redirected_waterboards(BUYER)
        assert shop.finished == [(1, False)]
        assert wb.waterboard_user.await_count == 1

    @pytest.mark.asyncio
    async def test_queue_check_only_starts_buyers_who_are_free(self, wb: WaterboardCog3) -> None:
        shop = _FakeShop()
        shop.queued_redirect_buyers = AsyncMock(return_value=[BUYER, ATTACKER, PROTECTED])
        _wire(
            wb,
            shop,
            {
                BUYER: _voice_member(BUYER),
                ATTACKER: _voice_member(ATTACKER, in_voice=False),
                PROTECTED: _voice_member(PROTECTED, category_id=WATER_CATEGORY),
            },
        )
        with patch.object(wb, "start_redirect_delivery") as start:
            await WaterboardCog3.deliver_redirected_waterboards.coro(wb)
        start.assert_called_once_with(BUYER)

    @pytest.mark.asyncio
    async def test_start_redirect_delivery_runs_once_per_buyer(self, wb: WaterboardCog3) -> None:
        def _close(coro, *, name=None):  # noqa: ARG001
            if asyncio.iscoroutine(coro):
                coro.close()
            return MagicMock()

        with patch("asyncio.create_task", side_effect=_close) as ct:
            assert wb.start_redirect_delivery(BUYER) is True
            assert wb.start_redirect_delivery(BUYER) is False
        ct.assert_called_once()
