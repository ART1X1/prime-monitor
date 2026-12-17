from contextlib import closing

import streamlit as st

from prime.project_state import connect, init_db, recent_runs
from prime.project_cli import DEFAULT_REPLAY_START, DEFAULT_REPLAY_END


def load_summary(start, end):
    init_db()
    with closing(connect()) as conn:
        processed = conn.execute(
            "SELECT COUNT(*) FROM processed_days WHERE report_date BETWEEN ? AND ?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()[0]
        statuses = dict(conn.execute(
            "SELECT status, COUNT(*) FROM runs GROUP BY status"
        ).fetchall())
    return processed, statuses


def main():
    st.set_page_config(page_title="ПРАЙМ | Мониторинг", layout="wide")
    st.title("Мониторинг ПРАЙМ")
    st.caption("Состояние обработки данных и история запусков")
    start = st.sidebar.date_input("Начало replay", DEFAULT_REPLAY_START)
    end = st.sidebar.date_input("Конец replay", DEFAULT_REPLAY_END)
    if start > end:
        st.error("Дата начала не может быть позже даты окончания")
        return

    processed, statuses = load_summary(start, end)
    total = (end - start).days + 1
    cols = st.columns(4)
    cols[0].metric("Обработано дней", processed)
    cols[1].metric("Осталось дней", total - processed)
    cols[2].metric("Успешные запуски", statuses.get("success", 0))
    cols[3].metric("Ошибки", statuses.get("failed", 0))
    st.progress(processed / total, text=f"Replay: {processed} из {total} дней")
    st.caption("Статусы запусков приведены за всю историю.")
    st.subheader("История запусков")
    limit = st.selectbox("Количество записей", [20, 50, 100])
    runs = recent_runs(limit)
    if runs:
        st.dataframe(runs, use_container_width=True, hide_index=True)
    else:
        st.info("Запусков пока нет")
    st.subheader("Ошибки последних запусков")
    errors = [run for run in runs if run["status"] == "failed"]
    if errors:
        st.dataframe(errors, use_container_width=True, hide_index=True)
    else:
        st.info("В выбранных запусках ошибок нет")
    st.button("Обновить данные")


if __name__ == "__main__":
    main()
