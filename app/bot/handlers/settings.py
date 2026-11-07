from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.api.profile import MAX_PROFILE_FIELD_LEN, MAX_PROFILE_LIST, MAX_RESUME_CHARS
from app.bot.keyboards import main_menu, profile_menu
from app.database import async_session
from app.services.billing_service import PromoTokenError, has_unlimited_credits, redeem_promo_token
from app.services.user_service import ensure_profile, get_or_create_user, update_profile

# Profile field being edited
PROFILE_FIELDS = {
    "prof_resume": ("resume_text", "📝 Отправьте текст резюме (краткое описание опыта):"),
    "prof_titles": ("target_titles", "🎯 Целевые должности через запятую (напр: Supply Chain Manager, Procurement Lead):"),
    "prof_languages": ("languages", "🌐 Языки в формате: EN:C1, DE:B1, RU:native"),
    "prof_location": ("base_location", "📍 Ваш город (напр: Leipzig):"),
}


async def profile_menu_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    async with async_session() as session:
        user = await get_or_create_user(query.from_user.id, query.from_user.full_name, session)
        profile = await ensure_profile(user, session)
        await session.commit()

    lines = ["⚙️ <b>Ваш профиль и подписка:</b>\n"]
    if has_unlimited_credits(user):
        lines.append(f"💎 <b>Статус:</b> VIP Безлимит ({user.credits} кр.)")
    else:
        lines.append(f"💰 <b>Кредиты:</b> {user.credits} шт. (всего куплено: {user.total_credits_purchased})")
    lines.append(f"📝 Резюме: {'✅' if profile.resume_text else '❌ не задано'}")
    lines.append(f"🎯 Должности: {', '.join(profile.target_titles) if profile.target_titles else '❌'}")
    lines.append(f"🌐 Языки: {profile.languages or '❌'}")
    lines.append(f"📍 Локация: {profile.base_location or '❌'}")

    await query.edit_message_text("\n".join(lines), reply_markup=profile_menu())


async def profile_field_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    field_key = query.data
    if field_key not in PROFILE_FIELDS:
        return

    field_name, prompt_text = PROFILE_FIELDS[field_key]
    context.user_data["editing_profile_field"] = field_name
    await query.edit_message_text(prompt_text)


async def profile_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    field_name = context.user_data.get("editing_profile_field")
    if not field_name:
        return

    context.user_data.pop("editing_profile_field")
    text = update.message.text.strip()

    if not text:
        await update.message.reply_text("Поле не может быть пустым.", reply_markup=main_menu())
        return
    if field_name == "resume_text" and len(text) > MAX_RESUME_CHARS:
        await update.message.reply_text("Текст резюме слишком длинный.", reply_markup=main_menu())
        return
    if field_name == "base_location" and len(text) > 255:
        await update.message.reply_text("Название локации слишком длинное.", reply_markup=main_menu())
        return

    async with async_session() as session:
        user = await get_or_create_user(update.effective_user.id, update.effective_user.full_name, session)

        # Parse field values
        if field_name == "target_titles":
            value = [
                t.strip()[:MAX_PROFILE_FIELD_LEN]
                for t in text.split(",")
                if t.strip()
            ]
            if len(value) > MAX_PROFILE_LIST:
                await update.message.reply_text(
                    f"Можно указать не более {MAX_PROFILE_LIST} должностей.",
                    reply_markup=main_menu(),
                )
                return
        elif field_name == "languages":
            value = {}
            for part in text.split(","):
                part = part.strip()
                if ":" in part:
                    lang, level = part.split(":", 1)
                    lang = lang.strip().lower()[:20]
                    level = level.strip().upper()[:20]
                    if lang and level:
                        value[lang] = level
            if len(value) > 20:
                await update.message.reply_text(
                    "Можно указать не более 20 языков.", reply_markup=main_menu()
                )
                return
        else:
            value = text

        await update_profile(user, session, **{field_name: value})

    await update.message.reply_text("✅ Профиль обновлён!", reply_markup=main_menu())


async def billing_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for /buy or /billing command."""
    if not update.effective_user or not update.message:
        return

    async with async_session() as session:
        user = await get_or_create_user(
            update.effective_user.id, update.effective_user.full_name, session
        )

    balance_line = (
        f"Ваш статус: <b>💎 VIP Безлимит</b> ({user.credits} кредитов)"
        if has_unlimited_credits(user)
        else f"Ваш текущий баланс: <b>{user.credits} кредитов</b>"
    )
    msg = (
        f"💳 <b>Пополнение баланса Pipka AI:</b>\n\n"
        f"{balance_line}\n\n"
        f"<b>Доступные тарифы:</b>\n"
        f"• <b>Starter:</b> $5 USD → 200 вакансий\n"
        f"• <b>Pro:</b> $10 USD → 1000 вакансий\n\n"
        f"🎟️ Есть промо-токен? Отправьте <code>/redeem КОД</code> или активируйте его во вкладке <b>Billing</b>:\n"
        f"👉 https://pipka.net"
    )
    await update.message.reply_text(msg, parse_mode="HTML", reply_markup=main_menu())


async def redeem_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for /redeem <TOKEN> command."""
    if not update.effective_user or not update.message:
        return

    raw_code = " ".join(context.args or []).strip()
    if not raw_code:
        await update.message.reply_text(
            "🎟️ Укажите код токена после команды, например:\n<code>/redeem PIPKA-XXXX-XXXX</code>",
            parse_mode="HTML",
            reply_markup=main_menu(),
        )
        return

    async with async_session() as session:
        user = await get_or_create_user(
            update.effective_user.id, update.effective_user.full_name, session
        )
        # Same per-user budget as the web endpoint (shared bucket).
        from app.api._ratelimit import get_user_rate_limit_retry_after  # noqa: PLC0415
        from app.api.billing import (  # noqa: PLC0415
            PROMO_REDEEM_KEY,
            PROMO_REDEEM_LIMIT,
            PROMO_REDEEM_WINDOW_S,
        )
        retry_after = get_user_rate_limit_retry_after(
            user_id=user.id, key=PROMO_REDEEM_KEY,
            limit=PROMO_REDEEM_LIMIT, window_s=PROMO_REDEEM_WINDOW_S,
        )
        if retry_after is not None:
            await update.message.reply_text(
                f"⏳ Слишком много попыток. Повторите через {retry_after // 60 + 1} мин.",
                reply_markup=main_menu(),
            )
            return
        try:
            redemption = await redeem_promo_token(user, raw_code, session)
        except PromoTokenError as exc:
            await update.message.reply_text(f"❌ {exc}", reply_markup=main_menu())
            return

    details = []
    if redemption.granted_vip:
        details.append("💎 Активирован безлимитный статус <b>VIP</b>")
    if redemption.credits_granted > 0:
        details.append(f"💰 Начислено <b>+{redemption.credits_granted} кредитов</b> (баланс: {user.credits})")
    await update.message.reply_text(
        "✅ <b>Токен успешно активирован!</b>\n" + "\n".join(details),
        parse_mode="HTML",
        reply_markup=main_menu(),
    )
