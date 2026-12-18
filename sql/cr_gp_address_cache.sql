-- cr_gp_address_cache.sql
-- Кэш разрешённых произвольных адресов грузополучателей (gp) через DaData

CREATE TABLE IF NOT EXISTS ext.gp_address_cache (
    id            serial4 PRIMARY KEY,
    query_hash    varchar(64) NOT NULL UNIQUE,   -- SHA-256 от нормализованной строки
    raw_gp        text        NOT NULL,          -- исходное значение gp
    cleaned_gp    text,                          -- после очистки (для отладки)
    dadata_json   jsonb,                         -- полный ответ DaData (аудит)
    resolved_rf   jsonb,                         -- AddressRF-compatible dict
    similarity    real,                          -- итоговая похожесть (0..100+)
    created_at    timestamptz DEFAULT now()
);

ALTER TABLE ext.gp_address_cache OWNER TO arc_energo;
GRANT ALL ON TABLE ext.gp_address_cache TO arc_energo;

CREATE INDEX IF NOT EXISTS gp_address_cache_created_idx
    ON ext.gp_address_cache (created_at DESC);

COMMENT ON TABLE  ext.gp_address_cache IS
    'Кэш разрешённых адресов грузополучателей (gp) через DaData suggest/address';
COMMENT ON COLUMN ext.gp_address_cache.query_hash IS
    'SHA-256 от нормализованной строки gp (ключ кэша)';
COMMENT ON COLUMN ext.gp_address_cache.resolved_rf IS
    'Готовый AddressRF-compatible dict (JSON) или NULL, если не разрешён';
