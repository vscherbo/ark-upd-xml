-- arc_energo.edo_ids определение

-- Drop table

-- DROP TABLE arc_energo.edo_ids;

CREATE TABLE arc_energo.edo_ids (
	member_id varchar NOT NULL,
	ent_code int4 NULL,
	priority int4 DEFAULT 1 NOT NULL,
	dt_insert timestamp DEFAULT now() NOT NULL,
	CONSTRAINT edo_ids_pk PRIMARY KEY (member_id),
	CONSTRAINT edo_ids_предприятия_fk FOREIGN KEY (ent_code) REFERENCES arc_energo."Предприятия"("Код")
);

-- Permissions

ALTER TABLE arc_energo.edo_ids OWNER TO arc_energo;
GRANT ALL ON TABLE arc_energo.edo_ids TO arc_energo;
