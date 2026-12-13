SELECT ROW_NUMBER() OVER (ORDER BY bc."КодПозиции" ASC) AS row_num,
r."КодОтгрузки",
                   bc."КодСодержания" AS ks,
                   bc."КодПозиции" AS kp,
                   bc."Наименование"   AS item_name,
                   -- r."Отгружено"       AS quantity,
                   COALESCE(r."Отгружено", bc."Кол-во") AS quantity,
                   -- bc."КодОКЕИ"::text  AS mes_code,
                   COALESCE(bc."КодОКЕИ"::text,
                       CASE
                           WHEN bc."Ед Изм" LIKE 'шт%%' THEN '796'
                           WHEN bc."Ед Изм" = 'м'     THEN '6'
                           ELSE NULL
                       END
                   ) AS mes_code,
                   bc."Ед Изм"         AS mes_unit,
                   bc."ЦенаНДС"        AS price_with_vat,
                   (SELECT string_agg(mark, '^')
                      FROM arc_energo.entering_marked em
                     WHERE em."КодОтгрузки" = r."КодОтгрузки") AS kiz
            FROM arc_energo."Содержание счета" bc
            LEFT JOIN arc_energo."Расход" r
                   ON r."Счет" = bc."№ счета" AND bc."КодПозиции" = r."КодПозиции"
            -- попытки ВЩ:
                    AND r."Отгружено" > 0 AND r."Кому" <> 'Перетусовка'
            -- ВН пустой результат для разбитых:
            JOIN arc_energo."Количество" wh ON r."КодКоличества"=wh."КодКоличества"
                                            AND bc."КодСодержания"=wh."КодСодержания"
            WHERE bc."№ счета" = :bill_no
            ORDER BY bc."КодПозиции"
