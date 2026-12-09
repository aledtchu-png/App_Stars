# -*- coding: utf-8 -*-
"""
Streamlit-приложение для сбора русскоязычных отзывов Apple App Store.
Запуск: streamlit run app.py
"""

import csv
import io
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import streamlit as st
from langdetect import detect_langs
from langdetect.lang_detect_exception import LangDetectException

# ----------------------------- Настройки -----------------------------

APP_TITLE = "Сбор отзывов Apple App Store"
RSS_MAX_PAGES = 10
REQUEST_TIMEOUT = 25
MAX_RETRIES = 4
PAGE_DELAY_SECONDS = 1.0
LANGUAGE_CONFIDENCE = 0.85
MIN_TEXT_LENGTH_FOR_LANGUAGE = 15
MIN_CYRILLIC_LETTERS = 4

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("appstore_reviews")

st.set_page_config(
    page_title=APP_TITLE,
    page_icon="⭐",
    layout="wide",
)

# ----------------------------- HTTP-клиент -----------------------------

@st.cache_resource
def get_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; AppStoreReviewExport/1.0)",
        "Accept": "application/json",
    })
    return session


def request_json(url, params=None):
    """GET JSON с тайм-аутом и exponential backoff."""
    session = get_session()
    last_error = None

    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(url, params=params, timeout=REQUEST_TIMEOUT)

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                try:
                    wait = min(float(retry_after), 60) if retry_after else min(2 ** attempt, 20)
                except ValueError:
                    wait = min(2 ** attempt, 20)
                if attempt < MAX_RETRIES - 1:
                    time.sleep(wait)
                    continue

            response.raise_for_status()
            return response.json()

        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt == MAX_RETRIES - 1:
                break
            wait = min(2 ** attempt, 20)
            logger.warning("Ошибка запроса: %s. Повтор через %s сек.", exc, wait)
            time.sleep(wait)

    raise RuntimeError(f"Не удалось получить ответ от Apple: {last_error}")


# ----------------------------- App Store lookup -----------------------------

def get_app_info(app_id, country):
    url = "https://itunes.apple.com/lookup"
    data = request_json(url, params={"id": app_id, "country": country})
    results = data.get("results") or []

    if not results:
        raise LookupError(
            f"Приложение с ID {app_id} не найдено в App Store для страны {country}."
        )

    app = results[0]
    return {
        "app_name": app.get("trackName") or "",
        "track_view_url": app.get("trackViewUrl") or "",
        "bundle_id": app.get("bundleId") or "",
    }


# ----------------------------- RSS parsing -----------------------------

def label_value(obj):
    if isinstance(obj, dict):
        return obj.get("label", "") or ""
    return obj if isinstance(obj, str) else ""


def parse_rss_date(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def fetch_review_pages(app_id, country, max_pages, progress_callback=None):
    """
    Получает доступные страницы публичного RSS Apple.
    RSS обычно ограничен примерно 10 страницами по 50 записей.
    """
    all_entries = []
    pages_read = 0
    failed_pages = 0
    stop_reason = "Достигнут лимит страниц RSS."

    cutoff = datetime.now(timezone.utc) - timedelta(days=st.session_state.days_back)

    for page in range(1, max_pages + 1):
        url = (
            f"https://itunes.apple.com/{country.lower()}/rss/customerreviews/"
            f"page={page}/id={app_id}/sortby=mostrecent/json"
        )

        try:
            data = request_json(url)
            feed = data.get("feed") or {}
            entries = feed.get("entry") or []

            if isinstance(entries, dict):
                entries = [entries]

            if not entries:
                stop_reason = "Apple RSS вернул пустую страницу."
                break

            pages_read += 1
            all_entries.extend(entries)

            if progress_callback:
                progress_callback(page, max_pages, len(all_entries))

            # Если все записи страницы старше периода, следующие страницы
            # при сортировке mostrecent также не должны быть новее.
            dates = [
                parse_rss_date(label_value(entry.get("updated")))
                for entry in entries
            ]
            valid_dates = [dt for dt in dates if dt is not None]

            if valid_dates and max(valid_dates) < cutoff:
                stop_reason = "Достигнута граница периода."
                break

            if page < max_pages:
                time.sleep(PAGE_DELAY_SECONDS)

        except Exception as exc:
            failed_pages += 1
            logger.exception("Ошибка RSS на странице %s", page)
            stop_reason = f"Ошибка на странице {page}: {exc}"
            if page == 1:
                raise RuntimeError(
                    "Не удалось получить отзывы из Apple RSS. "
                    "Источник может быть временно недоступен или не поддерживать "
                    "выбранную страну."
                ) from exc
            break

    return all_entries, pages_read, failed_pages, stop_reason


# ----------------------------- Language and cleanup -----------------------------

def is_russian_text(text):
    """Консервативная проверка русского языка; короткие тексты не принимаются."""
    text = (text or "").strip()
    if len(text) < MIN_TEXT_LENGTH_FOR_LANGUAGE:
        return False

    cyrillic_count = len(re.findall(r"[А-Яа-яЁё]", text))
    if cyrillic_count < MIN_CYRILLIC_LETTERS:
        return False

    try:
        predictions = detect_langs(text)
        return any(item.lang == "ru" and item.prob >= LANGUAGE_CONFIDENCE
                   for item in predictions)
    except LangDetectException:
        return False


def entry_to_record(entry, app_id, app_name, country):
    review_id = label_value(entry.get("id"))
    title = label_value(entry.get("title")).strip()
    body = label_value(entry.get("content")).strip()
    review_text = "\n".join(part for part in (title, body) if part).strip()

    review_dt = parse_rss_date(label_value(entry.get("updated")))

    rating_value = label_value(entry.get("im:rating"))
    try:
        rating = int(rating_value) if rating_value else ""
        if rating != "" and not 1 <= rating <= 5:
            rating = ""
    except (TypeError, ValueError):
        rating = ""

    author_obj = entry.get("author") or {}
    author_name = (
        label_value(author_obj.get("name"))
        if isinstance(author_obj, dict) else ""
    )

    return {
        "review_id": review_id,
        "app_id": app_id,
        "app_name": app_name,
        "review_text": review_text,
        "review_date_dt": review_dt,
        "rating": rating,
        "user_name": author_name,
        "app_version": label_value(entry.get("im:version")),
        "country": country,
    }


def process_reviews(raw_entries, app_id, app_name, country, days_back, max_reviews):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days_back)

    parsed = []
    invalid_count = 0

    for entry in raw_entries:
        record = entry_to_record(entry, app_id, app_name, country)
        if (
            not record["review_text"]
            or record["rating"] == ""
            or record["review_date_dt"] is None
        ):
            invalid_count += 1
            continue
        parsed.append(record)

    unique_by_key = {}
    for record in parsed:
        if record["review_id"]:
            key = ("id", record["review_id"])
        else:
            key = (
                "fallback", record["app_id"],
                record["review_date_dt"].isoformat(),
                record["user_name"], record["review_text"], record["rating"],
            )
        unique_by_key.setdefault(key, record)

    unique_records = list(unique_by_key.values())
    duplicate_count = len(parsed) - len(unique_records)

    in_period = [
        r for r in unique_records
        if cutoff <= r["review_date_dt"] <= now
    ]
    out_of_period_count = len(unique_records) - len(in_period)

    russian_records = [
        r for r in in_period if is_russian_text(r["review_text"])
    ]
    language_filtered_count = len(in_period) - len(russian_records)

    russian_records.sort(key=lambda r: r["review_date_dt"], reverse=True)
    selected = russian_records[:max_reviews]

    for record in selected:
        record["review_date"] = record["review_date_dt"].strftime("%Y-%m-%d %H:%M:%S")
        del record["review_date_dt"]

    stats = {
        "rss_entries": len(raw_entries),
        "parsed": len(parsed),
        "unique": len(unique_records),
        "duplicates": duplicate_count,
        "invalid": invalid_count,
        "out_of_period": out_of_period_count,
        "language_filtered": language_filtered_count,
        "russian_in_period": len(russian_records),
        "saved": len(selected),
        "now": now,
        "cutoff": cutoff,
    }
    return selected, stats


# ----------------------------- CSV -----------------------------

CSV_COLUMNS = [
    "review_id", "app_id", "app_name", "review_text", "review_date",
    "rating", "user_name", "app_version", "country",
]


def make_csv_bytes(records):
    """Формирует CSV в UTF-8-SIG с корректным quoting."""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(
        buffer,
        fieldnames=CSV_COLUMNS,
        delimiter=",",
        quotechar='"',
        quoting=csv.QUOTE_MINIMAL,
        extrasaction="ignore",
    )
    writer.writeheader()
    writer.writerows(records)
    return buffer.getvalue().encode("utf-8-sig")


# ----------------------------- Streamlit UI -----------------------------

st.title("⭐ Сбор отзывов Apple App Store")
st.write(
    "Получение публичных отзывов Apple RSS, фильтрация русскоязычных "
    "записей и экспорт в CSV."
)

with st.sidebar:
    st.header("Параметры сбора")

    app_id = st.text_input(
        "ID приложения App Store",
        placeholder="Например, 1234567890",
        help="Укажите числовой ID приложения из ссылки App Store.",
    ).strip()

    country = st.text_input(
        "Страна App Store",
        value="RU",
        max_chars=2,
        help="Двухбуквенный код storefront: RU, US, DE и т. д.",
    ).strip().upper()

    max_reviews = st.number_input(
        "Максимум отзывов",
        min_value=1,
        max_value=1000,
        value=1000,
        step=50,
    )

    days_back = st.number_input(
        "Период (дней)",
        min_value=1,
        max_value=365,
        value=90,
        step=1,
    )

    max_pages = st.slider(
        "Максимум страниц RSS",
        min_value=1,
        max_value=RSS_MAX_PAGES,
        value=RSS_MAX_PAGES,
        help="Публичный RSS Apple обычно ограничен десятью страницами.",
    )

    st.caption("Язык: русский. Сортировка: от новых к старым.")
    start_button = st.button(
        "Начать сбор отзывов",
        type="primary",
        use_container_width=True,
    )

st.info(
    "Ограничение источника: публичный RSS Apple обычно предоставляет до 10 страниц "
    "примерно по 50 записей на приложение и страну. Фактическое число подходящих "
    "русскоязычных отзывов может быть меньше."
)

if start_button:
    if not re.fullmatch(r"\d{5,20}", app_id):
        st.error("Некорректный ID. Введите только цифры (обычно 9–12 знаков).")
        st.stop()

    if not re.fullmatch(r"[A-Z]{2}", country):
        st.error("Код страны должен состоять из двух латинских букв, например RU.")
        st.stop()

    st.session_state.days_back = int(days_back)

    try:
        with st.spinner("Проверяем приложение в Apple..."):
            app_info = get_app_info(app_id, country)
            app_name = app_info["app_name"]

        st.success(f"Приложение найдено: {app_name}")
        st.markdown(
            f"**ID:** `{app_id}`  \n"
            f"**Страна:** `{country}`  \n"
            f"**Период:** последние {int(days_back)} дней  \n"
            f"**Язык:** русский  \n"
            f"**Максимум:** {int(max_reviews)}"
        )

        progress_bar = st.progress(0)
        progress_text = st.empty()
        live_count = st.empty()

        def update_progress(page, total_pages, count):
            progress_bar.progress(min(page / total_pages, 1.0))
            progress_text.write(f"Загружена страница {page} из {total_pages}")
            live_count.write(f"Получено элементов RSS: **{count}**")

        with st.spinner("Получаем отзывы из публичного RSS Apple..."):
            raw_entries, pages_read, failed_pages, stop_reason = fetch_review_pages(
                app_id, country, int(max_pages), update_progress
            )

        if not raw_entries:
            st.warning(
                "Apple не вернула отзывы для выбранного приложения и страны. "
                "Попробуйте другую страну App Store или проверьте доступность отзывов."
            )
            st.stop()

        with st.spinner("Фильтруем отзывы и удаляем дубликаты..."):
            records, stats = process_reviews(
                raw_entries=raw_entries,
                app_id=app_id,
                app_name=app_name,
                country=country,
                days_back=int(days_back),
                max_reviews=int(max_reviews),
            )

        csv_data = make_csv_bytes(records)
        file_name = f"appstore_reviews_{app_id}_{datetime.now().strftime('%Y-%m-%d')}.csv"

        st.session_state["last_csv"] = csv_data
        st.session_state["last_filename"] = file_name
        st.session_state["last_stats"] = stats
        st.session_state["last_app_name"] = app_name

        progress_bar.progress(1.0)
        progress_text.success("Сбор и обработка завершены.")

        st.subheader("Сбор отзывов завершён")
        st.write(f"**Приложение:** {app_name}")
        st.write(f"**Файл:** `{file_name}`")
        st.write(
            f"**Период UTC:** {stats['cutoff'].strftime('%Y-%m-%d %H:%M:%S')} — "
            f"{stats['now'].strftime('%Y-%m-%d %H:%M:%S')}"
        )

        cols = st.columns(4)
        cols[0].metric("Получено из RSS", stats["rss_entries"])
        cols[1].metric("Уникальных записей", stats["unique"])
        cols[2].metric("Русскоязычных за период", stats["russian_in_period"])
        cols[3].metric("Сохранено в CSV", stats["saved"])

        with st.expander("Подробная статистика"):
            st.write({
                "Получено элементов RSS": stats["rss_entries"],
                "Распознано записей с отзывом": stats["parsed"],
                "Уникальных записей": stats["unique"],
                "Удалено дубликатов": stats["duplicates"],
                "Пустых или некорректных записей": stats["invalid"],
                "За пределами периода": stats["out_of_period"],
                "Не прошло фильтр русского языка": stats["language_filtered"],
                "Русскоязычных отзывов за период": stats["russian_in_period"],
                "Сохранено": stats["saved"],
                "Прочитано страниц": pages_read,
                "Проблемных страниц": failed_pages,
                "Причина остановки": stop_reason,
            })

        st.download_button(
            label="⬇️ Скачать CSV",
            data=csv_data,
            file_name=file_name,
            mime="text/csv",
            type="primary",
            use_container_width=True,
        )

        if stats["saved"] == 0:
            st.warning("Подходящих русскоязычных отзывов за выбранный период не найдено.")
        elif stats["saved"] < int(max_reviews):
            st.info(
                f"Сохранено {stats['saved']} из запрошенных {int(max_reviews)}. "
                "Причина может быть в лимите RSS, фильтрах периода и языка "
                "или фактическом количестве отзывов."
            )

        if records:
            with st.expander("Предварительный просмотр CSV"):
                preview_df = pd.DataFrame(records, columns=CSV_COLUMNS)
                st.dataframe(preview_df.head(20), use_container_width=True)

    except LookupError as exc:
        st.error(str(exc))
    except requests.Timeout:
        st.error("Истекло время ожидания ответа Apple. Попробуйте позже.")
    except RuntimeError as exc:
        st.error(str(exc))
    except Exception as exc:
        logger.exception("Непредвиденная ошибка")
        st.error(f"Произошла непредвиденная ошибка: {exc}")

# При перерисовке Streamlit кнопка скачивания остаётся доступной после сбора.
if st.session_state.get("last_csv") and not start_button:
    st.divider()
    st.subheader("Последний результат")
    st.write(f"Приложение: **{st.session_state.get('last_app_name', '')}**")
    st.download_button(
        "⬇️ Скачать последний CSV",
        data=st.session_state["last_csv"],
        file_name=st.session_state["last_filename"],
        mime="text/csv",
        use_container_width=True,
    )

st.divider()
st.caption(
    "Данные загружаются из публичных интерфейсов Apple. "
    "Это не официальный API с гарантированным SLA. Не обходятся CAPTCHA, "
    "авторизация или технические ограничения Apple."
)
