import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))



import streamlit as st
import pandas as pd
import plotly.express as px
from sqlalchemy import text

from db_administration.connection import get_db_engine

# 1. ЗАПРОСЫ ДЛЯ ПОЛУЧЕНИЯ ПРОБЛЕМНЫХ ЗАПИСЕЙ
VIOLATION_QUERIES = {

    # DQ-01: записи, различающиеся между SOURCE и STAGING
    "DQ-01": """
        SELECT 'SOURCE' AS source_layer, differences.*
        FROM (
            SELECT *
            FROM source.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt

            EXCEPT ALL

            SELECT *
            FROM staging.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt
        ) AS differences

        UNION ALL

        SELECT 'STAGING' AS source_layer, differences.*
        FROM (
            SELECT *
            FROM staging.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt

            EXCEPT ALL

            SELECT *
            FROM source.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt
        ) AS differences
    """,

    # DQ-02: пропущенные значения в обязательных полях ODS
    "DQ-02": """
        SELECT *
        FROM ods.music_tracks
        WHERE dt IS NULL
           OR (
                dt BETWEEN :p_sdt AND :p_edt
                AND (
                    user_id IS NULL
                    OR track IS NULL
                    OR artist IS NULL
                    OR city IS NULL
                    OR time IS NULL
                )
           )
    """,

    # DQ-03: дубликаты ODS с учетом гранулярности
    "DQ-03": """
        SELECT *
        FROM (
            SELECT *,
                COUNT(*) OVER (
                    PARTITION BY
                        user_id,
                        track,
                        artist,
                        genre,
                        city,
                        time,
                        day,
                        dt
                ) AS duplicate_count
            FROM ods.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt
        ) AS duplicates
        WHERE duplicate_count > 1
        ORDER BY duplicate_count DESC
    """,

    # DQ-04: некорректные значения дня недели
    "DQ-04": """
        SELECT *
        FROM ods.music_tracks
        WHERE dt BETWEEN :p_sdt AND :p_edt
          AND (
              day IS NULL
              OR LOWER(TRIM(day)) NOT IN (
                  'monday',
                  'tuesday',
                  'wednesday',
                  'thursday',
                  'friday',
                  'saturday',
                  'sunday'
              )
          )
    """,

    # DQ-05: подозрительные перемещения между городами
    "DQ-05": """
        WITH events AS (
            SELECT
                record_id,
                user_id,
                city,
                dt,
                time,
                dt + time::time AS event_time,

                LAG(record_id) OVER (
                    PARTITION BY user_id
                    ORDER BY dt, time::time, record_id
                ) AS previous_record_id,

                LAG(city) OVER (
                    PARTITION BY user_id
                    ORDER BY dt, time::time, record_id
                ) AS previous_city,

                LAG(dt + time::time) OVER (
                    PARTITION BY user_id
                    ORDER BY dt, time::time, record_id
                ) AS previous_time

            FROM ods.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt
              AND user_id IS NOT NULL
              AND city IS NOT NULL
              AND dt IS NOT NULL
              AND time IS NOT NULL
        )

        SELECT
            user_id,
            previous_record_id,
            record_id,
            previous_city,
            city,
            previous_time,
            event_time,
            EXTRACT(
                EPOCH FROM (event_time - previous_time)
            ) AS interval_seconds

        FROM events
        WHERE previous_city IS NOT NULL
          AND city <> previous_city
          AND EXTRACT(
              EPOCH FROM (event_time - previous_time)
          ) BETWEEN 0 AND 100
    """,

    # DQ-06: нарушенные связи в DDS
    "DQ-06": """
        SELECT
            f.*,

            CASE
                WHEN d.datetime_id IS NULL THEN 'Нет даты'
            END AS datetime_error,

            CASE
                WHEN u.user_id IS NULL THEN 'Нет пользователя'
            END AS user_error,

            CASE
                WHEN t.track_id IS NULL THEN 'Нет композиции'
            END AS track_error,

            CASE
                WHEN c.city_id IS NULL THEN 'Нет города'
            END AS city_error

        FROM dds.facts f

        LEFT JOIN dds.datetime d
            ON f.datetime_id = d.datetime_id

        LEFT JOIN dds.users u
            ON f.user_id = u.user_id

        LEFT JOIN dds.tracks t
            ON f.track_id = t.track_id

        LEFT JOIN dds.cities c
            ON f.city_id = c.city_id

        WHERE d.datetime_id IS NULL
           OR u.user_id IS NULL
           OR t.track_id IS NULL
           OR c.city_id IS NULL
    """
}

# 2. ПОЛУЧЕНИЕ ДАННЫХ

def get_quality_log(engine):

    query = text("""
        SELECT *
        FROM dq.log_report
        ORDER BY checked_at DESC
    """)

    with engine.connect() as connection:
        return pd.read_sql(query, connection)


def get_violations(engine, check_code, p_sdt, p_edt):

    # Для DQ-07 отдельные проблемные строки не определяются:
    # проверка сравнивает только количество записей в двух БД.
    if check_code == "DQ-07":
        return None

    query_sql = VIOLATION_QUERIES.get(check_code)

    if query_sql is None:
        return None

    params = {
        "p_sdt": p_sdt,
        "p_edt": p_edt
    }

    with engine.connect() as connection:
        return pd.read_sql(
            text(query_sql),
            connection,
            params=params
        )

# 3. НАСТРОЙКА СТРАНИЦЫ
st.set_page_config(
    page_title="Контроль качества данных",
    layout="wide"
)

st.title("Контроль качества данных")

# 4. ЗАГРУЗКА ЖУРНАЛА ПРОВЕРОК

try:

    engine = get_db_engine()
    quality_df = get_quality_log(engine)

    if quality_df.empty:
        st.info("Журнал проверок качества данных пуст.")
        st.stop()

    quality_df["status"] = (
        quality_df["status"]
        .astype(str)
        .str.upper()
        .str.strip()
    )

    quality_df["layer"] = (
        quality_df["layer"]
        .astype(str)
        .str.upper()
        .str.strip()
    )

    quality_df["run_id"] = quality_df["run_id"].astype(str)

    quality_df["checked_at"] = pd.to_datetime(
        quality_df["checked_at"],
        errors="coerce"
    )

    # 5. ВЫБОР ЗАПУСКА

    run_history = (
        quality_df.groupby("run_id")
        .agg(
            checked_at=("checked_at", "max")
        )
        .reset_index()
        .sort_values(
            "checked_at",
            ascending=False,
            na_position="last"
        )
    )

    run_ids = run_history["run_id"].tolist()

    run_labels = {}

    for _, row in run_history.iterrows():

        run_id = row["run_id"]
        checked_at = row["checked_at"]

        if pd.notna(checked_at):
            date_label = checked_at.strftime("%d.%m.%Y %H:%M")
        else:
            date_label = "Дата неизвестна"

        run_labels[run_id] = (
            f"{date_label} | {run_id[:8]}"
        )

    selected_run = st.selectbox(
        "Выберите запуск проверок:",
        options=run_ids,
        format_func=lambda x: run_labels[x]
    )

    run_df = quality_df[
        quality_df["run_id"] == selected_run
    ].copy()

    # 6. ОБЩИЕ ПОКАЗАТЕЛИ

    st.header("Общие показатели")

    status_counts = run_df["status"].value_counts()

    passed = int(status_counts.get("PASSED", 0))
    failed = int(status_counts.get("FAILED", 0))
    not_executed = int(status_counts.get("NOT_EXECUTED", 0))

    total_checks = len(run_df)
    executed_checks = passed + failed

    col1, col2, col3, col4 = st.columns(4)

    col1.metric("Всего проверок", total_checks)
    col2.metric("Успешно пройдено", passed)
    col3.metric("Не пройдено", failed)
    col4.metric("Не выполнено", not_executed)

    # Доля PASSED среди проверок с определенным результатом
    st.subheader("Доля успешно пройденных проверок")

    if executed_checks > 0:

        passed_percent = passed / executed_checks * 100

        st.progress(
            passed_percent / 100,
            text=f"{passed_percent:.2f}%"
        )

    else:
        st.info("Нет данных для расчета доли успешных проверок.")

    # 7. РЕЗУЛЬТАТЫ ПО СЛОЯМ

    st.header("Результаты проверок по слоям")

    layer_status = (
        run_df.groupby(["layer", "status"])
        .size()
        .reset_index(name="Количество проверок")
    )

    fig = px.bar(
        layer_status,
        x="layer",
        y="Количество проверок",
        color="status",
        barmode="stack",
        text="Количество проверок",
        color_discrete_map={
            "PASSED": "#2E8B57",
            "FAILED": "#DC3545",
            "NOT_EXECUTED": "#808080"
        },
        title="Результаты проверок в разрезе слоев"
    )

    fig.update_layout(
        xaxis_title="Слой хранилища",
        yaxis_title="Количество проверок",
        legend_title="Результат"
    )

    st.plotly_chart(fig, use_container_width=True)

    # 8. ВЫЯВЛЕННЫЕ НАРУШЕНИЯ

    st.header("Выявленные нарушения")

    failed_df = run_df[
        run_df["status"] == "FAILED"
    ]

    if failed_df.empty:

        st.success("В выбранном запуске нарушений не обнаружено.")

    else:

        for _, check in failed_df.iterrows():

            check_code = check["check_code"]
            check_name = check["check_name"]
            layer = check["layer"]

            with st.expander(
                f"{check_code} | {check_name} | {layer}"
            ):

                col1, col2 = st.columns(2)

                col1.metric(
                    "Фактическое значение",
                    check["actual_value"]
                )

                col2.metric(
                    "Ожидаемое значение",
                    check["expected_value"]
                )

                st.write(check["details"])

                # DQ-07: доступны только агрегированные значения
                if check_code == "DQ-07":

                    st.info(
                        "Проверка сравнивает количество записей "
                        "в PostgreSQL и ClickHouse. Конкретные "
                        "различающиеся строки этой проверкой не определяются."
                    )

                    continue

                try:

                    violations = get_violations(
                        engine,
                        check_code,
                        check["p_sdt"],
                        check["p_edt"]
                    )

                    if violations is None:

                        st.info(
                            "Для этой проверки пока не добавлен "
                            "запрос получения проблемных записей."
                        )

                    elif violations.empty:

                        st.info(
                            "Проблемные записи по запросу не найдены."
                        )

                    else:

                        st.write(
                            f"Количество найденных записей: "
                            f"{len(violations)}"
                        )

                        st.dataframe(
                            violations,
                            use_container_width=True,
                            hide_index=True
                        )

                except Exception as error:

                    st.error(
                        f"Ошибка получения проблемных записей: {error}"
                    )

    # 9. ИСТОРИЯ РЕЗУЛЬТАТОВ ПО ЗАПУСКАМ

    st.header("История результатов проверок")

    history = (
        quality_df.groupby("run_id")
        .agg(
            checked_at=("checked_at", "max"),
            total=("status", "count"),
            passed=("status", lambda x: (x == "PASSED").sum()),
            failed=("status", lambda x: (x == "FAILED").sum()),
            not_executed=(
                "status",
                lambda x: (x == "NOT_EXECUTED").sum()
            )
        )
        .reset_index()
        .sort_values(
            "checked_at",
            ascending=True,
            na_position="first"
        )
    )

    history["Доля успешных, %"] = history.apply(
        lambda row: (
            round(
                row["passed"] /
                (row["passed"] + row["failed"]) * 100,
                2
            )
            if row["passed"] + row["failed"] > 0
            else None
        ),
        axis=1
    )

    history_table = history.rename(
        columns={
            "run_id": "Идентификатор запуска",
            "checked_at": "Дата и время",
            "total": "Всего проверок",
            "passed": "PASSED",
            "failed": "FAILED",
            "not_executed": "NOT_EXECUTED"
        }
    )

    st.dataframe(
        history_table,
        use_container_width=True,
        hide_index=True
    )

    # График изменения количества нарушений
    if len(history) > 1:

        history["Запуск"] = [
            f"Запуск {i + 1}"
            for i in range(len(history))
        ]

        fig = px.line(
            history,
            x="Запуск",
            y="failed",
            markers=True,
            text="failed",
            title="Изменение количества FAILED-проверок"
        )

        fig.update_layout(
            xaxis_title="Запуск",
            yaxis_title="Количество FAILED"
        )

        st.plotly_chart(
            fig,
            use_container_width=True
        )

    else:

        st.info(
            "История содержит только один запуск. "
            "Изменение результатов можно будет оценить после "
            "следующего запуска проверок."
        )


except Exception as error:

    st.error(
        f"Ошибка при загрузке результатов контроля качества: {error}"
    )
