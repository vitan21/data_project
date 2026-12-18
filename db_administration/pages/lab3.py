import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

import json
import uuid

from datetime import date, datetime, timezone
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from db_administration.connection import get_db_engine
from db_administration.clickhouse_transfer import get_clickhouse_client

pg_engine = get_db_engine()
ch_client = get_clickhouse_client()

# Создане журнала проверок + слой Data Quality
def create_dq_log_report() -> None:

    with pg_engine.begin() as connection:
        # создание слоя Data Quality (DQ)
        connection.execute(
            text("CREATE SCHEMA IF NOT EXISTS dq")
        )

        # создание журнала проверок
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS dq.log_report (
                log_report_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                run_id UUID NOT NULL,
                checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                layer VARCHAR(50) NOT NULL,
                check_code VARCHAR(10) NOT NULL,
                check_name VARCHAR(150) NOT NULL,
                p_sdt DATE NULL,
                p_edt DATE NULL,
                status VARCHAR(20) NOT NULL,
                actual_value float,
                expected_value float,
                details TEXT NULL,

                CONSTRAINT check_dq_status CHECK (status IN (
                    'PASSED',
                    'FAILED',
                    'NOT_EXECUTED'
                    )),
                
                CONSTRAINT check_dq_layer CHECK (layer IN (
                    'source',
                    'staging',
                    'ods',
                    'dds',
                    'mart',
                    'analytics'
                )),

                CONSTRAINT check_dq_period CHECK (
                    p_edt IS NULL OR p_sdt IS NULL OR p_edt >= p_sdt
                )
            )
        """));
        connection.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_dq_check_results_run_id ON dq.log_report(run_id);
            CREATE INDEX IF NOT EXISTS idx_dq_check_results_checked_at ON dq.log_report(checked_at DESC);
            CREATE INDEX IF NOT EXISTS idx_dq_check_results_layer_code ON dq.log_report(layer, check_code);
        """))

# Создание класса для проверок и со
class DataQualityChecker:
    def __init__(self, pg_engine, ch_client = None):
        self.pg_engine = pg_engine
        self.ch_client = ch_client
        

    def _log_result(
        self,
        run_id: uuid.UUID,
        layer: str,
        check_code: str,
        check_name: str,
        status: str,
        p_sdt: date | None = None,
        p_edt: date | None = None,
        actual_value: float | None = None,
        expected_value: float | None = None,
        details: str = ""
    ) -> None:
        insert_sql = text("""
            INSERT INTO dq.log_report (
                run_id, checked_at, layer, check_code, check_name,
                p_sdt, p_edt, status, actual_value, expected_value, details
            ) VALUES (
                :run_id, :checked_at, :layer, :check_code, :check_name,
                :p_sdt, :p_edt, :status, :actual_value, :expected_value, :details
            )
        """)
    
        with self.pg_engine.begin() as connection:
            connection.execute(
                insert_sql,
                {
                    "run_id": str(run_id),
                    "checked_at": datetime.now(timezone.utc),
                    "layer": layer,
                    "check_code": check_code,
                    "check_name": check_name,
                    "p_sdt": p_sdt,
                    "p_edt": p_edt,
                    "status": status,
                    "actual_value": actual_value,
                    "expected_value": expected_value,
                    "details": details
                }
            )
    # DQ-01: Соответсвие количества записей SOURCE и STAGING
    def check_dq01_source_staging_count(self, p_sdt: date, p_edt: date):
        sql = text("""
            SELECT
                (
                    SELECT COUNT(*)
                    FROM source.music_tracks
                    WHERE dt BETWEEN :p_sdt AND :p_edt
                ) AS source_count,

                (
                    SELECT COUNT(*)
                    FROM staging.music_tracks
                    WHERE dt BETWEEN :p_sdt AND :p_edt
                ) AS staging_count
        """)
        with self.pg_engine.connect() as connection:
            row = connection.execute(
                sql,
                {
                    "p_sdt": p_sdt,
                    "p_edt": p_edt
                }
            ).mappings().one()
            source_count = row["source_count"]
            staging_count = row["staging_count"]
            status = "PASSED" if source_count == staging_count else "FAILED"

        return {
            "layer":"staging",
            "check_code":"DQ-01",
            "check_name":"Соответсвие количества записей SOURCE и STAGING",
            "status":status,
            "p_sdt":p_sdt,
            "p_edt":p_edt,
            "actual_value": source_count,
            "expected_value": staging_count,
            "details": f"Расхождение в количестве записей {source_count - staging_count}"
        }

    # DQ-02: Отсутствие пропущенных значений в обязательных атрибутах ODS
    
    def check_dq02_null_values(self, p_sdt: date, p_edt: date):
        sql = text("""
            SELECT
                COUNT(*) AS total_count,

                COUNT(*) FILTER (
                    WHERE dt IS NULL
                ) AS null_dt_count,

                COUNT(*) FILTER (
                    WHERE dt BETWEEN :p_sdt AND :p_edt
                    AND (
                        user_id IS NULL
                        OR track IS NULL
                        OR artist IS NULL
                        OR city IS NULL
                        OR time IS NULL
                    )
                ) AS null_other_count

            FROM ods.music_tracks
        """)

        with self.pg_engine.connect() as connection:
            row = connection.execute(
                sql,
                {"p_sdt": p_sdt, "p_edt": p_edt}
            ).mappings().one()

        total_count = row["total_count"]
        null_dt_count = row["null_dt_count"]
        null_other_count = row["null_other_count"]

        total_null_count = null_dt_count + null_other_count

        if total_count == 0:
            status = "NOT_EXECUTED"
        elif total_null_count == 0:
            status = "PASSED"
        else:
            status = "FAILED"

        return {
            "layer": "ods",
            "check_code": "DQ-02",
            "check_name": "Проверка обязательных полей на NULL",
            "status": status,
            "p_sdt": p_sdt,
            "p_edt": p_edt,
            "actual_value": total_null_count,
            "expected_value": 0,
            "details": (
                f"Всего записей: {total_count}; "
                f"NULL в dt: {null_dt_count}; "
                f"NULL в остальных полях: {null_other_count}; "
                f"Всего нарушений: {total_null_count}"
            )
        }

    # DQ-03: Отсутствие дубликатов в ODS по выбранному ключу с учетом гранулярности данных;


# DQ-03: Проверка дубликатов записей

    def check_dq03_duplicates(self, p_sdt: date, p_edt: date):

        sql = text("""
            SELECT
                COUNT(*) AS total_count
            FROM ods.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt
        """)

        duplicates_sql = text("""
            SELECT COALESCE(SUM(duplicate_count - 1), 0)
            FROM (
                SELECT COUNT(*) AS duplicate_count
                FROM ods.music_tracks
                WHERE dt BETWEEN :p_sdt AND :p_edt
                GROUP BY
                    user_id,
                    track,
                    artist,
                    genre,
                    city,
                    time,
                    day,
                    dt
                HAVING COUNT(*) > 1
            ) AS duplicates
        """)

        params = {"p_sdt": p_sdt, "p_edt": p_edt}

        with self.pg_engine.connect() as connection:
            total_count = connection.execute(
                sql, params
            ).scalar_one()

            duplicate_count = connection.execute(
                duplicates_sql, params
            ).scalar_one()

        if total_count == 0:
            status = "NOT_EXECUTED"
        elif duplicate_count == 0:
            status = "PASSED"
        else:
            status = "FAILED"

        return {
            "layer": "ods",
            "check_code": "DQ-03",
            "check_name": "Проверка дубликатов записей",
            "status": status,
            "p_sdt": p_sdt,
            "p_edt": p_edt,
            "actual_value": duplicate_count,
            "expected_value": 0,
            "details": (
                f"Всего записей: {total_count}; "
                f"Лишних повторных записей: {duplicate_count}"
            )
        }


    # DQ-04: Допустимый формат дня недели

    def check_dq04_invalid_weekday(self, p_sdt: date, p_edt: date):

        sql = text("""
            SELECT
                COUNT(*) AS total_count,

                COUNT(*) FILTER (
                    WHERE day IS NULL
                    OR LOWER(TRIM(day)) NOT IN (
                        'monday',
                        'tuesday',
                        'wednesday',
                        'thursday',
                        'friday',
                        'saturday',
                        'sunday'
                    )
                ) AS invalid_count

            FROM ods.music_tracks
            WHERE dt BETWEEN :p_sdt AND :p_edt
        """)

        with self.pg_engine.connect() as connection:
            row = connection.execute(
                sql,
                {"p_sdt": p_sdt, "p_edt": p_edt}
            ).mappings().one()

        total_count = row["total_count"]
        invalid_count = row["invalid_count"]

        if total_count == 0:
            status = "NOT_EXECUTED"
        elif invalid_count == 0:
            status = "PASSED"
        else:
            status = "FAILED"

        return {
            "layer": "ods",
            "check_code": "DQ-04",
            "check_name": "Проверка корректности дня недели",
            "status": status,
            "p_sdt": p_sdt,
            "p_edt": p_edt,
            "actual_value": invalid_count,
            "expected_value": 0,
            "details": (
                f"Всего записей за период: {total_count}; "
                f"Некорректных значений дня недели: {invalid_count}"
            )
        }


    # DQ-05: Проверка географических аномалий;

    def check_dq05_geographic_anomalies(
        self,
        p_sdt: date,
        p_edt: date,
        max_interval: int = 100
    ):

        sql = text("""
            WITH events AS (
                SELECT
                    user_id,
                    city,
                    dt + time::time AS event_time,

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
            ),

            anomalies AS (
                SELECT *
                FROM events
                WHERE previous_city IS NOT NULL
                AND city <> previous_city
                AND EXTRACT(
                        EPOCH FROM (event_time - previous_time)
                    ) BETWEEN 0 AND :max_interval
            )

            SELECT
                (SELECT COUNT(*)
                FROM ods.music_tracks
                WHERE dt BETWEEN :p_sdt AND :p_edt
                ) AS total_count,

                (SELECT COUNT(*)
                FROM anomalies
                ) AS anomaly_count
        """)

        with self.pg_engine.connect() as connection:
            row = connection.execute(
                sql,
                {
                    "p_sdt": p_sdt,
                    "p_edt": p_edt,
                    "max_interval": max_interval
                }
            ).mappings().one()

        total_count = row["total_count"]
        anomaly_count = row["anomaly_count"]

        if total_count == 0:
            status = "NOT_EXECUTED"
        elif anomaly_count == 0:
            status = "PASSED"
        else:
            status = "FAILED"

        return {
            "layer": "ods",
            "check_code": "DQ-05",
            "check_name": "Проверка географических аномалий",
            "status": status,
            "p_sdt": p_sdt,
            "p_edt": p_edt,
            "actual_value": anomaly_count,
            "expected_value": 0,
            "details": (
                f"Всего записей за период: {total_count}; "
                f"Подозрительных перемещений: {anomaly_count}; "
                f"Допустимый интервал: {max_interval} секунд"
            )
        }


    # DQ-06: Проверка ссылочной целостности DDS
    #каждая запись таблицы фактов ссылается на существующие
    #записи соответствующих таблиц измерений
    def check_dq06_referential_integrity(self):

        sql = text("""
            SELECT
                COUNT(*) AS total_count,

                COUNT(*) FILTER (
                    WHERE d.datetime_id IS NULL
                    OR u.user_id IS NULL
                    OR t.track_id IS NULL
                    OR c.city_id IS NULL
                ) AS broken_links_count

            FROM dds.facts f

            LEFT JOIN dds.datetime d
                ON f.datetime_id = d.datetime_id

            LEFT JOIN dds.users u
                ON f.user_id = u.user_id

            LEFT JOIN dds.tracks t
                ON f.track_id = t.track_id

            LEFT JOIN dds.cities c
                ON f.city_id = c.city_id
        """)

        with self.pg_engine.connect() as connection:
            row = connection.execute(sql).mappings().one()

        total_count = row["total_count"]
        broken_links_count = row["broken_links_count"]

        if total_count == 0:
            status = "NOT_EXECUTED"
        elif broken_links_count == 0:
            status = "PASSED"
        else:
            status = "FAILED"

        return {
            "layer": "dds",
            "check_code": "DQ-06",
            "check_name": "Проверка ссылочной целостности DDS",
            "status": status,
            "p_sdt": None,
            "p_edt": None,
            "actual_value": broken_links_count,
            "expected_value": 0,
            "details": (
                f"Всего фактов: {total_count}; "
                f"Фактов с нарушенными связями: {broken_links_count}"
            )
        }



    # DQ-07: сравнение количества записей витрины PostgreSQL и ClickHouse
    def check_dq07_mart_count(self):
        # Запрос для PostgreSQL
        pg_sql = text("""
            SELECT COUNT(*)
            FROM mart.mart_genre
        """)

        # Запрос для ClickHouse
        ch_sql = """
            SELECT COUNT(*)
            FROM analytics.mart_genre
        """

        # Получаем количество записей PostgreSQL
        with self.pg_engine.connect() as connection:
            pg_count = connection.execute(pg_sql).scalar_one()

        # Получаем количество записей ClickHouse
        ch_result = self.ch_client.query(ch_sql)
        ch_count = ch_result.result_rows[0][0]

        diff = abs(pg_count - ch_count)

        if pg_count == 0 and ch_count == 0:
            status = "NOT_EXECUTED"
        elif pg_count == ch_count:
            status = "PASSED"
        else:
            status = "FAILED"

        return {
            "layer": "mart",
            "check_code": "DQ-07",
            "check_name": "Сравнение количества записей витрины",
            "status": status,
            "p_sdt": None,
            "p_edt": None,
            "actual_value": diff,
            "expected_value": 0,
            "details": (
                f"PostgreSQL: {pg_count}; "
                f"ClickHouse: {ch_count}; "
                f"Расхождение: {diff}"
            )
        }
    
    # Вызов метода и запись результата в журнал
    def run_check(
        self,
        check_method,
        *args,
        layer,
        check_code,
        check_name
    ):
        try:
            result = check_method(*args)
        except Exception as error:
        # Если проверка завершилась ошибкой,
        # формируем результат NOT_EXECUTED
            result = {
                "layer": layer,
                "check_code": check_code,
                "check_name": check_name,
                "status": "NOT_EXECUTED",
                "p_sdt": None,
                "p_edt": None,
                "actual_value": None,
                "expected_value": None,
                "details": f"Ошибка выполнения проверки: {str(error)}"
            }

        # Сохраняем результат в журнал
        self._log_result(
            run_id=self.run_id,
            layer=result["layer"],
            check_code=result["check_code"],
            check_name=result["check_name"],
            status=result["status"],
            p_sdt=result.get("p_sdt"),
            p_edt=result.get("p_edt"),
            actual_value=result.get("actual_value"),
            expected_value=result.get("expected_value"),
            details=result.get("details", "")
        )

        return result

    # запуск проверок
    def run_all_checks(self, p_sdt: date, p_edt: date):
        self.run_id =  uuid.uuid4()

        results = []

        # DQ-01: Сравнение количества SOURCE и STAGING

        results.append(
            self.run_check(
                self.check_dq01_source_staging_count,
                p_sdt,
                p_edt,
                layer="staging",
                check_code="DQ-01",
                check_name="Сравнение количества записей SOURCE и STAGING"
            )
        )
        # DQ-02. Проверка обязательных полей на NULL
        results.append(
            self.run_check(
                self.check_dq02_null_values,
                p_sdt,
                p_edt,
                layer="ods",
                check_code="DQ-02",
                check_name="Проверка обязательных полей на NULL"
            )
        )

        # DQ-03. Проверка дубликатов
        results.append(
            self.run_check(
                self.check_dq03_duplicates,
                p_sdt,
                p_edt,
                layer="ods",
                check_code="DQ-03",
                check_name="Проверка дубликатов записей"
            )
        )

        # DQ-04. Проверка корректности дня недели
        results.append(
            self.run_check(
                self.check_dq04_invalid_weekday,
                p_sdt,
                p_edt,
                layer="ods",
                check_code="DQ-04",
                check_name="Проверка корректности дня недели"
            )
        )

        # DQ-05. Проверка географических аномалий
        results.append(
            self.run_check(
                self.check_dq05_geographic_anomalies,
                p_sdt,
                p_edt,
                layer="ods",
                check_code="DQ-05",
                check_name="Проверка географических аномалий"
            )
        )

        # DQ-06. Проверка ссылочной целостности DDS
        results.append(
            self.run_check(
                self.check_dq06_referential_integrity,
                layer="dds",
                check_code="DQ-06",
                check_name="Проверка ссылочной целостности DDS"
            )
        )


        # DQ-07. Сравнение количества записей витрины
        results.append(
            self.run_check(
                self.check_dq07_mart_count,
                layer="mart",
                check_code="DQ-07",
                check_name="Сравнение количества записей витрины"
            )
        )
          # Формируем сводную статистику
        summary = {
            "total": len(results),
            "passed": sum(
                1 for result in results
                if result["status"] == "PASSED"
            ),
            "failed": sum(
                1 for result in results
                if result["status"] == "FAILED"
            ),
            "not_executed": sum(
                1 for result in results
                if result["status"] == "NOT_EXECUTED"
            )
        }

        # Возвращаем общий отчет
        return {
            "run_id": str(self.run_id),
            "p_sdt": p_sdt,
            "p_edt": p_edt,
            "summary": summary,
            "results": results
        }
    # вывод результатов
    def print_report(self, report):
        summary = report["summary"]

        print("\n" + "=" * 75)
        print("              ОТЧЕТ О ПРОВЕРКЕ КАЧЕСТВА ДАННЫХ")
        print("=" * 75)

        print(f"ID запуска:       {report['run_id']}")
        print(f"Начало периода:   {report['p_sdt']}")
        print(f"Конец периода:    {report['p_edt']}")

        print("-" * 75)
        print("ОБЩАЯ СТАТИСТИКА")
        print("-" * 75)

        print(f"Всего проверок:       {summary['total']}")
        print(f"Успешно:              {summary['passed']}")
        print(f"Обнаружены нарушения: {summary['failed']}")
        print(f"Не выполнено:         {summary['not_executed']}")

        print("\n" + "=" * 75)
        print("ПОДРОБНЫЕ РЕЗУЛЬТАТЫ")
        print("=" * 75)

        for result in report["results"]:

            print(f"\n{result['check_code']} | {result['check_name']}")
            print("-" * 75)

            print(f"Слой:              {result['layer']}")

            status = result["status"]

            if status == "PASSED":
                status_text = "УСПЕШНО"
            elif status == "FAILED":
                status_text = "ОБНАРУЖЕНЫ НАРУШЕНИЯ"
            else:
                status_text = "НЕ ВЫПОЛНЕНО"

            print(f"Статус:            {status_text}")
            print(f"Фактическое:       {result['actual_value']}")
            print(f"Ожидаемое:         {result['expected_value']}")

            if result["p_sdt"] is not None:
                print(
                    f"Период:            "
                    f"{result['p_sdt']} — {result['p_edt']}"
                )

            print(f"Описание:          {result['details']}")

        print("\n" + "=" * 75)
        print("                 КОНЕЦ ОТЧЕТА")
        print("=" * 75)

def main():
    # создание журнала + слой
    create_dq_log_report()

    checker = DataQualityChecker(pg_engine, ch_client)

    report = checker.run_all_checks(
        p_sdt=date(2025,1,6),
        p_edt=date(2025,2,27)
    )
    checker.print_report(report)


if __name__ == "__main__":
    
    main()


