SELECT ROW_NUMBER() OVER (ORDER BY bc."КодПозиции" ASC) AS row_num,
    format('"%s"', bc."Наименование"),
    bc."ЦенаНДС"        AS price_with_vat,
    COALESCE(r."Отгружено", bc."Кол-во") AS quantity,
    COALESCE(bc."КодОКЕИ"::text,
        CASE
            WHEN bc."Ед Изм" LIKE 'шт%%' THEN '796'
            WHEN bc."Ед Изм" = 'м'     THEN '6'
            ELSE NULL
        END
    ) AS mes_code,
    '22%', 'КИЗ',
    (SELECT string_agg(format('"%s"', mark), ',') FROM arc_energo.entering_marked em
        WHERE em."КодОтгрузки" = r."КодОтгрузки") AS kiz
FROM arc_energo."Содержание счета" bc
LEFT JOIN arc_energo."Расход" r
ON bc."КодПозиции" = r."КодПозиции"
-- ВН пустой результат на разбитых: 
JOIN arc_energo."Количество" wh ON r."КодКоличества"=wh."КодКоличества" AND bc."КодСодержания"=wh."КодСодержания"
WHERE bc."№ счета" = :bill_no
ORDER BY bc."ПозицияСчета"
