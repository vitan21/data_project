import os
import sys
from pathlib import Path
ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

import streamlit as st
from sqlalchemy import inspect, text
import pandas as pd
import plotly.express as px

from db_administration.connection import get_db_engine
from db_administration.loaders import (
    load_data,
    load_to_ods
)
from db_administration.clickhouse_transfer import get_clickhouse_client

def normalization(df):
    df_normalized = df.copy()

    # нормализация атрибутов
    df_normalized.columns = df_normalized.columns.str.strip()

    text_columns = df_normalized.select_dtypes(
        include=["string", "object"]
    ).columns

    # нормализация данных
    for col in text_columns:
        df_normalized[col] = (
            df_normalized[col]
            .astype("string")
            .str.strip()
            .str.casefold()
            )
    return df_normalized

def get_layer_counts():
    engine = get_db_engine()

    tables = {
        "SOURCE": ("source", "music_tracks"),
        "STAGING": ("staging", "music_tracks"),
        "ODS": ("ods", "music_tracks")
    }

    inspector = inspect(engine)
    result = []

    with engine.connect() as connection:
        for layer, (schema, table) in tables.items():
            if not inspector.has_table(table, schema=schema):
                result.append({
                    "Слой": layer,
                    "Количество записей": None
                })
                continue
            count = connection.execute(
                text(f"SELECT COUNT(*) FROM {schema}.{table}")
            ).scalar_one()
            result.append({
                "Слой": layer,
                "Количество записей": count
            })
    return result

# получение журнала обработки
def get_ods_quality_log():
    engine = get_db_engine()

    query = text("""
        SELECT
            run_id,
            processed_at,
            start_date,
            end_date,
            base_count,
            rule_01_count,
            rule_02_count,
            rule_03_count,
            rule_04_count,
            rule_05_count,
            rule_06_count,
            rule_07_count,
            inserted_count
        FROM audit.ods_quality_log
        ORDER BY processed_at DESC
    """)
    with engine.connect() as connection:
        df = pd.read_sql(query, connection)
    return df

def get_mart_data():
    """
    Получает данные аналитической витрины
    из PostgreSQL и ClickHouse.
    """

    query = """
        SELECT
            date_value,
            city_name,
            genre_name,
            listening_count,
            most_listened_song,
            unique_users,
            unique_tracks
        FROM mart.mart_genre
    """

    # Чтение витрины из PostgreSQL
    engine = get_db_engine()

    with engine.connect() as connection:
        df_pg = pd.read_sql_query(text(query), connection)

    # Чтение витрины из ClickHouse
    ch_client = get_clickhouse_client()

    df_ch = ch_client.query_df("""
        SELECT
            date_value,
            city_name,
            genre_name,
            listening_count,
            most_listened_song,
            unique_users,
            unique_tracks
        FROM analytics.mart_genre
    """)

    return df_pg, df_ch


def normalize_mart_data(df):
    """
    Приводит типы столбцов к единому виду,
    чтобы результаты из двух СУБД можно было сравнить.
    """

    df = df.copy()

    # Приведение даты к единому строковому формату
    df["date_value"] = pd.to_datetime(
        df["date_value"]
    ).dt.strftime("%Y-%m-%d")

    # Приведение текстовых полей
    text_columns = [
        "city_name",
        "genre_name",
        "most_listened_song"
    ]

    for column in text_columns:
        df[column] = df[column].astype("string")

    # Приведение числовых полей
    numeric_columns = [
        "listening_count",
        "unique_users",
        "unique_tracks"
    ]

    for column in numeric_columns:
        df[column] = pd.to_numeric(df[column]).astype("int64")

    return df


def compare_mart_data(df_pg, df_ch):
    """
    Сопоставляет записи двух витрин
    по составному ключу и значениям остальных полей.
    """

    key_columns = [
        "date_value",
        "city_name",
        "genre_name"
    ]

    value_columns = [
        "listening_count",
        "most_listened_song",
        "unique_users",
        "unique_tracks"
    ]

    # Объединение данных по составному ключу
    comparison = pd.merge(
        df_pg,
        df_ch,
        on=key_columns,
        how="outer",
        suffixes=("_pg", "_ch"),
        indicator=True
    )

    # Определение первоначального статуса
    comparison["comparison_status"] = (
        comparison["_merge"]
        .map({
            "left_only": "Есть только в PostgreSQL",
            "right_only": "Есть только в ClickHouse",
            "both": "Совпадает"
        })
        .astype("object")
    )

    # Сравнение значений остальных полей
    for column in value_columns:

        pg_column = f"{column}_pg"
        ch_column = f"{column}_ch"

        different = (
            comparison["_merge"].eq("both")
            & comparison[pg_column].ne(comparison[ch_column])
        )

        comparison.loc[
            different,
            "comparison_status"
        ] = "Различаются значения"

    return comparison




# Настройки страницы
st.set_page_config(
    page_title="Анализ и сопоставление данных",
    layout="wide"
)

st.title("Анализ и сопоставление данных")
st.markdown(
    "## Количество записей в слоях хранилища"
)

# количество записей в слоях SOURCE, STAGING и ODS;
layer_counts = get_layer_counts()
counts_df = pd.DataFrame(layer_counts)

for index, row in counts_df.iterrows():
    st.markdown(
        f"Количество записей в слое {row['Слой']}: {row['Количество записей']}"
    )

# изменения количества записей после применения алгоритмов очистки данных
if not counts_df.empty:
    fig = px.bar(
        data_frame = counts_df,
        x = "Слой",
        y = "Количество записей",
        title = "Количество записей в слоях хранилища",
        text = "Количество записей",
        color="Слой"
    )
    fig.update_traces(textposition="outside")
    fig.update_layout(
        xaxis_title = "Слой хранилища",
        yaxis_title = "Количество записей"
    )
    st.plotly_chart(fig, width="content")

# сравнение характеристик исходного и синтетического наборов данных

st.markdown("-" * 20)
datasets = {
    "Исходные данные": (
        "music_project.csv"
    ),
    "Синтетическая паратия №1": (
        "generated_batches/music_batch_01.csv"
    ),
    "Синтетическая паратия №2": (
        "generated_batches/music_batch_02.csv"
    ),
}
cols_data_comprasion = st.columns(3)

for col, (name, source) in zip(cols_data_comprasion, datasets.items()):
    
    df = load_data(source)
    df_len = len(df)
    print(df.columns)
    col.markdown(f"### {name}", text_alignment="center")
    
    # кол-во записей
    print(len(df))
    col.markdown(f"Количество записей: {df_len}")

    # Заполненность атрибутов
    col.markdown(f"Заполненность атрибутов:")
    col.dataframe(df.count(), width="content", height=500)
    
    missing_values_count = df.isna().sum()
    missing_values_percent = ((df.isna().sum() / df_len) * 100).round(2)
    missing_df = pd.DataFrame(
        {
        "Количество пропусков": missing_values_count,
        "Пропусков, %": missing_values_percent,
    }
    )
    col.markdown("Количество || доля пропущенных значений ")
    col.dataframe(missing_df, width="content")

    fig = px.bar(
        data_frame = missing_df,
        x = df.columns,
        y = "Пропусков, %",
        title = "Доля пропусков по признакам",
        text = "Пропусков, %",
        color_continuous_scale="Blues"
    )
    fig.update_traces(texttemplate="%{text:.2f}%", textposition="outside")
    fig.update_layout(
        xaxis_title = "Признак",
        yaxis_title = "Доля пропусков, %",
        yaxis_range = [0, max(missing_values_percent) * 1.1]
    )
    col.plotly_chart(fig, width="content")


# Сравнение результатов очистки по партиям (dt)
st.header("Результаты очистки данных в ODS")

quality_log = get_ods_quality_log()

if quality_log.empty:
    st.info("Журнал обработки данных пока пуст.")

else:
    # Выбор запуска обработки
    quality_log["run_label"] = (
        "Запуск №" + quality_log["run_id"].astype(str)
        + " | "
        + quality_log["start_date"].astype(str)
        + " — "
        + quality_log["end_date"].astype(str)
    )

    selected_run = st.selectbox(
        "Выберите запуск обработки:",
        quality_log["run_label"].tolist()
    )

    # Получение выбранной записи
    run = quality_log[
        quality_log["run_label"] == selected_run
    ].iloc[0]

    # Общие показатели
    col1, col2, col3 = st.columns(3)

    col1.metric(
        "Исходное количество записей",
        f"{run['base_count']:,}".replace(",", " ")
    )

    col2.metric(
        "После очистки",
        f"{run['inserted_count']:,}".replace(",", " ")
    )

    removed = run["base_count"] - run["inserted_count"]

    col3.metric(
        "Исключено записей",
        f"{removed:,}".replace(",", " ")
    )

    # Формирование таблицы результатов
    rules_data = {
        "Этап обработки": [
            "Исходные данные",
            "RULE-01: Проверка user_id",
            "RULE-02: Заполнение track, artist, genre",
            "RULE-03: Восстановление city",
            "RULE-04: Проверка time",
            "RULE-05: Проверка day",
            "RULE-06: Проверка городов пользователя",
            "RULE-07: Удаление дубликатов"
        ],
        "Количество записей": [
            run["base_count"],
            run["rule_01_count"],
            run["rule_02_count"],
            run["rule_03_count"],
            run["rule_04_count"],
            run["rule_05_count"],
            run["rule_06_count"],
            run["rule_07_count"]
        ]
    }

    rules_df = pd.DataFrame(rules_data)

    # Расчет количества исключенных записей на каждом этапе
    rules_df["Исключено записей"] = (
        rules_df["Количество записей"].shift(1)
        - rules_df["Количество записей"]
    ).fillna(0).astype(int)

    st.subheader("Статистика выполнения правил")

    st.dataframe(
        rules_df,
        use_container_width=True,
        hide_index=True
    )

    # График изменения количества записей
    st.subheader("Изменение количества записей")

    fig = px.bar(
        rules_df,
        x="Этап обработки",
        y="Количество записей",
        text="Количество записей",
        title="Количество записей после выполнения каждого правила"
    )

    fig.update_layout(
        xaxis_title="Этап обработки",
        yaxis_title="Количество записей",
        xaxis_tickangle=-35
    )

    st.plotly_chart(fig, use_container_width=True)


# результаты сопоставления аналитических витрин, размещённых в разных СУБД;


st.header("Сопоставление аналитических витрин")

st.write(
    "Сравнение результатов формирования аналитической витрины "
    "в PostgreSQL и ClickHouse."
)

try:
    with st.spinner("Получение данных из СУБД..."):

        df_pg, df_ch = get_mart_data()

        df_pg = normalize_mart_data(df_pg)
        df_ch = normalize_mart_data(df_ch)

        comparison = compare_mart_data(df_pg, df_ch)

    # 1. Сравнение основных показателей
    st.subheader("1. Сравнение основных показателей")

    metrics = {
        "Количество записей": "listening_count",
        "Сумма прослушиваний": "listening_count",
        "Сумма пользователей по группам": "unique_users",
        "Сумма композиций по группам": "unique_tracks"
    }

    col1, col2 = st.columns(2)

    with col1:
        st.caption("PostgreSQL")

        st.metric(
            "Количество записей",
            f"{len(df_pg):,}".replace(",", " ")
        )

        st.metric(
            "Сумма прослушиваний",
            f"{df_pg['listening_count'].sum():,}".replace(",", " ")
        )

        st.metric(
            "Сумма пользователей по группам",
            f"{df_pg['unique_users'].sum():,}".replace(",", " ")
        )

        st.metric(
            "Сумма композиций по группам",
            f"{df_pg['unique_tracks'].sum():,}".replace(",", " ")
        )

    with col2:
        st.caption("ClickHouse")

        st.metric(
            "Количество записей",
            f"{len(df_ch):,}".replace(",", " ")
        )

        st.metric(
            "Сумма прослушиваний",
            f"{df_ch['listening_count'].sum():,}".replace(",", " ")
        )

        st.metric(
            "Сумма пользователей по группам",
            f"{df_ch['unique_users'].sum():,}".replace(",", " ")
        )

        st.metric(
            "Сумма композиций по группам",
            f"{df_ch['unique_tracks'].sum():,}".replace(",", " ")
        )

    # 2. Результат построчного сравнения
    st.subheader("2. Результат построчного сравнения")

    status_counts = comparison["comparison_status"].value_counts()

    col1, col2, col3 = st.columns(3)

    col1.metric(
        "Совпадающие записи",
        int(status_counts.get("Совпадает", 0))
    )

    col2.metric(
        "Различающиеся записи",
        int(status_counts.get("Различаются значения", 0))
    )

    col3.metric(
        "Отсутствующие записи",
        int(
            status_counts.get("Есть только в PostgreSQL", 0)
            + status_counts.get("Есть только в ClickHouse", 0)
        )
    )

    # 3. Диаграмма результатов
    status_df = (
        status_counts
        .rename_axis("Результат сравнения")
        .reset_index(name="Количество записей")
    )

    fig = px.bar(
        status_df,
        x="Результат сравнения",
        y="Количество записей",
        color="Результат сравнения",
        title="Результаты сопоставления витрин"
    )

    st.plotly_chart(fig, use_container_width=True)

    # 4. Таблица различий
    st.subheader("3. Обнаруженные различия")

    differences = comparison[
        comparison["comparison_status"] != "Совпадает"
    ]

    if differences.empty:
        st.success(
            "Все записи аналитических витрин полностью совпадают."
        )
    else:
        st.warning(
            f"Обнаружено различий: {len(differences)}"
        )

        st.dataframe(
            differences,
            use_container_width=True
        )

except Exception as error:
    st.error(
        f"Ошибка при сопоставлении аналитических витрин: {error}"
    )


