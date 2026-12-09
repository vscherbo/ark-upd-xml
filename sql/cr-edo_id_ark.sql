-- DROP FUNCTION arc_energo.edo_id(text, text, text);

CREATE OR REPLACE FUNCTION arc_energo.edo_id_ark(arg_ent_code integer)
 RETURNS text
 LANGUAGE plpgsql
AS $function$
DECLARE
loc_inn varchar;
loc_kpp varchar;
loc_id varchar;
BEGIN
    -- запросить по arg_ent_code из arc_energo.edo_ids с priority=9
    select member_id into loc_id from arc_energo.edo_ids where ent_code=arg_ent_code and priority=9;
    if not found then 
        -- если нет, то с префиксом 2AE - Астрал
        select member_id into loc_id from arc_energo.edo_ids where ent_code=arg_ent_code
        AND substr(member_id, 1, 3) = '2AE';
    else
        -- если нет, по arg_ent_code выбрать ИНН, КПП и вызвать edo_id
        select "ИНН", "КПП" into loc_inn, loc_kpp from arc_energo."Предприятие" where "Код" = arg_ent_code;
        loc_id = arc_energo.edo_id(loc_inn, loc_kpp);
    end if;
    return loc_id;
END;
$function$
;
