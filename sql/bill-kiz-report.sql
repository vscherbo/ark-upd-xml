WITH base AS (
    SELECT bc."ПозицияСчета"                              AS pos,
           ROW_NUMBER() OVER (ORDER BY bc."КодПозиции" ASC) AS row_num,
           bc."КодСодержания"                             AS article,
           bc."КодПозиции"                                AS kp,
           bc."Наименование"                              AS item_name,
           COALESCE(r."Отгружено", bc."Кол-во")           AS quantity,
           COALESCE(bc."КодОКЕИ"::text,
               CASE
                   WHEN bc."Ед Изм" LIKE 'шт%%' THEN '796'
                   WHEN bc."Ед Изм" = 'м'       THEN '6'
                   ELSE NULL
               END)                                       AS mes_code,
           bc."Ед Изм"                                    AS mes_unit,
           bc."ЦенаНДС"                                   AS price_with_vat,
           r."КодОтгрузки"
    FROM arc_energo."Содержание счета" bc
    LEFT JOIN arc_energo."Расход" r ON bc."КодПозиции" = r."КодПозиции"                   
                   -- AND r."Отгружено" > 0 --AND r."Кому" <> 'Перетусовка'
    --JOIN arc_energo."Количество" wh ON r."КодКоличества"=wh."КодКоличества" AND bc."КодСодержания"=wh."КодСодержания"              
    /** Было ВЩ   
    LEFT JOIN arc_energo."Расход" r
           ON r."Счет" = bc."№ счета"
          AND bc."КодПозиции" = r."КодПозиции"
          AND r."Отгружено" > 0
          **/
    WHERE bc."№ счета" = :bill_no
)
SELECT row_num "№пп", 
article "КС", 
    item_name "Название", quantity "Количество",
       price_with_vat "ЦенаНДС", kiz "КИЗ"
FROM (
    -- 1. Строка-заголовок
    SELECT row_num,
           0 AS line_type,
           0 AS line_ord,
           article, kp, item_name, quantity,
           mes_code, mes_unit, price_with_vat,
           NULL::text AS kiz
    FROM base
    UNION ALL
    -- 2. Строки с марками: один mark = одна строка
    SELECT b.row_num,
           1 AS line_type,
           ROW_NUMBER() OVER (PARTITION BY b.row_num ORDER BY em.ctid) AS line_ord,
           NULL, NULL, NULL, NULL,
           NULL, NULL, NULL,
           em.mark AS kiz
    FROM base b
    JOIN arc_energo.entering_marked em
      ON em."КодОтгрузки" = b."КодОтгрузки"
) t
ORDER BY row_num, line_type, line_ord;
