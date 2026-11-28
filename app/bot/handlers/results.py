from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from app.api._ratelimit import get_user_rate_limit_retry_after
from app.config import settings
from app.database import async_session
from app.models.job import Job
from app.scoring.matcher import analyze_single_job, resolve_user_language
from app.services.tracker_service import save_job, mark_applied, mark_rejected
from app.services.user_service import get_or_create_user

logger = logging.getLogger(__name__)


async def ai_analysis_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        job_id = int(query.data.replace("ai_", ""))
    except (ValueError, TypeError):
        await query.answer("Неверный запрос", show_alert=True)
        return
    original_text = query.message.text or ""
    await query.edit_message_text(text=f"{original_text}\n\n⏳ Анализирую...")

    async with async_session() as session:
        user = await get_or_create_user(query.from_user.id, query.from_user.full_name, session)
        await session.commit()

        job = await session.get(Job, job_id)
        if not job:
            await query.edit_message_text(text=f"{original_text}\n\n❌ Вакансия не найдена")
            return

        profile = user.profile
        if not profile:
            await query.edit_message_text(text=f"{original_text}\n\n⚠️ Настройте профиль для анализа (/profile)")
            return

        # Consume quota only after validating the vacancy and profile. Bad or
        # stale callback IDs must not burn a user's legitimate AI allowance.
        retry_after = get_user_rate_limit_retry_after(
            user_id=user.id,
            key="telegram_analysis",
            limit=settings.telegram_analysis_limit_per_hour,
            window_s=3600,
        )
        if retry_after is not None:
            await query.edit_message_text(
                text=(
                    f"{original_text}\n\n⚠️ Лимит AI-анализов исчерпан. "
                    f"Повторите через {max(1, (retry_after + 59) // 60)} мин."
                )
            )
            return

        analysis = await analyze_single_job(
            job,
            profile,
            language=resolve_user_language(user),
        )

    await query.edit_message_text(text=f"{original_text}\n\n🤖 Анализ — см. ниже ⬇️")
    full_text = f"🤖 АНАЛИЗ: {job.title}\n\n{analysis}"
    if len(full_text) <= 4096:
        await query.message.reply_text(full_text)
    else:
        await query.message.reply_text(full_text[:4096])
        await query.message.reply_text(full_text[4096:])


async def save_job_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        job_id = int(query.data.replace("save_", ""))
    except (ValueError, TypeError):
        await query.answer("Неверный запрос", show_alert=True)
        return

    async with async_session() as session:
        user = await get_or_create_user(query.from_user.id, query.from_user.full_name, session)
        await session.commit()
        await save_job(user.id, job_id, session)

    await query.answer("💾 Вакансия сохранена!", show_alert=True)


async def applied_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        job_id = int(query.data.replace("applied_", ""))
    except (ValueError, TypeError):
        await query.answer("Неверный запрос", show_alert=True)
        return

    async with async_session() as session:
        user = await get_or_create_user(query.from_user.id, query.from_user.full_name, session)
        await session.commit()
        await mark_applied(user.id, job_id, session)

    original_text = query.message.text or ""
    await query.edit_message_text(text=f"{original_text}\n\n✅ Резюме отправлено — вакансия скрыта из будущих поисков")


async def reject_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    try:
        job_id = int(query.data.replace("reject_", ""))
    except (ValueError, TypeError):
        await query.answer("Неверный запрос", show_alert=True)
        return

    async with async_session() as session:
        user = await get_or_create_user(query.from_user.id, query.from_user.full_name, session)
        await session.commit()
        await mark_rejected(user.id, job_id, session)

    original_text = query.message.text or ""
    await query.edit_message_text(text=f"{original_text}\n\n👎 Не подходит — скрыта из будущих поисков")
