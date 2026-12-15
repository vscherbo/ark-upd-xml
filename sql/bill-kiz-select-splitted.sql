WITH bill AS (                              -- :bill_no используется ровно один раз
    SELECT "предок" AS parent_bill
    FROM arc_energo."Счета"
    WHERE "№ счета" = :bill_no
),
main_positions AS (                         -- позиции основного счёта
    SELECT ss."КодПозиции",
           ss."КодСодержания",
           ss."ЦенаНДС"
    FROM arc_energo."Содержание счета" ss
    WHERE ss."№ счета" = (SELECT parent_bill FROM bill)
),
date_range AS (                             -- временной диапазон отгрузок
    SELECT min(dt)  AS dt1,
           max(dt)  AS dt2,
           Count(1) AS cnt
    FROM (
        SELECT "Накладная" AS dt
        FROM arc_energo."Счета" b
        WHERE b."Накладная" IS NOT NULL
          AND b."предок" = (SELECT parent_bill FROM bill)
        ORDER BY COALESCE(b."Накладная", b."Дата счета") DESC
        LIMIT 2
    ) t0
),
shipments AS (                              -- т. Расход с учётом диапазона
    SELECT rx."КодОтгрузки",
           rx."Отгружено",
           rx."КодПозиции"
    FROM date_range dtq
    CROSS JOIN arc_energo."Расход" rx
    WHERE dtq.cnt = 1
       OR date_trunc('day', rx."Дата") BETWEEN dtq.dt1+'1 day'::interval AND dtq.dt2
),
grouped AS (                                -- агрегируем по позиции
    SELECT
        bc."КодСодержания"                            AS ks,
        so."КодПозиции"                               AS kp,
        bc."Наименование"                             AS item_name,
        COALESCE(Sum(r."Отгружено"), bc."Кол-во")     AS quantity,
        array_agg(DISTINCT r."КодОтгрузки")
            FILTER (WHERE r."КодОтгрузки" IS NOT NULL) AS shipment_ids
    FROM arc_energo."Содержание счета" bc
    LEFT JOIN main_positions so
           ON bc."КодСодержания" = so."КодСодержания"
          AND bc."ЦенаНДС"       = so."ЦенаНДС"
    LEFT JOIN shipments r
           ON so."КодПозиции" = r."КодПозиции"
    WHERE bc."№ счета" = :bill_no
    GROUP BY bc."КодСодержания",
             so."КодПозиции",
             bc."Наименование",
             bc."Кол-во",
             bc."ПозицияСчета"
)
SELECT
    ROW_NUMBER() OVER (ORDER BY g.kp ASC) AS row_num,
    g.ks,
    g.kp,
    g.item_name,
    g.quantity,
    (SELECT string_agg(em.mark, '^')          -- kiz вычисляется в самом конце
     FROM arc_energo.entering_marked em
     WHERE em."КодОтгрузки" = ANY (g.shipment_ids)) AS kiz
FROM grouped g
ORDER BY g.kp;
