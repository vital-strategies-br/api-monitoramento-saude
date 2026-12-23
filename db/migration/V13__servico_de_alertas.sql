-- ============================================================
-- Alert service (Vital spec "ClarIA alert service" + integration contract).
-- Schema as designed in docs/diagrams/db-model-v2.mmd (design V2, the source of truth).
--
-- Closures by rule or removal are not columns here: Vital writes them as an
-- alerta_encerrado event in telemetria_evento (Vital spec 6.1, Final spec 8.3).
--
-- The API keeps each alert as a cycle (alert_cycle), records the plugin's
-- confirmed displays and feedback, decides whether to display
-- (POST /api/v1/alertas/exibicao) and lets Integra.ai administrators query,
-- create, remove and reactivate alerts.
--
-- What is NOT stored, on purpose (derived or kept in code):
-- * Display rules, limits, alert type and priority: Python
--   (app/services/display_rules.py), keyed by alert_cycle.regras_versao.
-- * Professionals who saw an alert, last answer, extra display owed:
--   computed from display and feedback.
-- ============================================================

-- ------------------------------------------------------------
-- 1. Source events.
--
-- data_identificacao is immutable: a new identification date is a new
-- event (and so a new alert cycle), never an update of an existing one.
-- Until V13 the loader moved the date forward in place; both unique
-- indexes now include it and a trigger rejects any change.
--
-- cnes_registro: CNES of the unit behind the record: the SINAN notifying
-- unit, or the primary care unit of the e-SUS APS visit. Rule RV-2 uses it
-- for SINAN only.
--
-- origem_carga: 'manual' for events created by the management API for an
-- admin-created alert; the loader never updates those.
-- ------------------------------------------------------------
ALTER TABLE monitoramento.individuo_evento
    ADD COLUMN cnes_registro TEXT,
    ADD COLUMN origem_carga TEXT NOT NULL DEFAULT 'linkage'
        CHECK (origem_carga IN ('linkage', 'manual')),
    -- Target of alert_cycle's composite foreign key: the cycle's copies of
    -- individuo_id and metodo_identificacao must match its event.
    ADD CONSTRAINT uq_individuo_evento_id_individuo_metodo
        UNIQUE (id, individuo_id, metodo_identificacao);

DROP INDEX monitoramento.ux_individuo_evento_origem_metodo;
CREATE UNIQUE INDEX ux_individuo_evento_origem_data
    ON monitoramento.individuo_evento (
        individuo_id, tipo_evento, metodo_identificacao,
        banco_origem_identificacao, id_registro_identificacao, data_identificacao
    )
    WHERE id_registro_identificacao IS NOT NULL
      AND banco_origem_identificacao IS NOT NULL;

DROP INDEX monitoramento.ux_individuo_evento_sem_origem;
CREATE UNIQUE INDEX ux_individuo_evento_sem_origem_data
    ON monitoramento.individuo_evento (
        individuo_id, tipo_evento, metodo_identificacao, data_identificacao
    )
    WHERE id_registro_identificacao IS NULL
      AND banco_origem_identificacao IS NULL;

CREATE FUNCTION monitoramento.individuo_evento_data_imutavel() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.data_identificacao IS DISTINCT FROM OLD.data_identificacao THEN
        RAISE EXCEPTION 'individuo_evento.data_identificacao é imutável: uma nova data é um novo evento';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER individuo_evento_data_sem_alteracao
    BEFORE UPDATE OF data_identificacao ON monitoramento.individuo_evento
    FOR EACH ROW EXECUTE FUNCTION monitoramento.individuo_evento_data_imutavel();

-- Individuals created by the management API get negative ids, so they never
-- collide with the linkage's id_pessoa, which the loader inserts as is.
CREATE SEQUENCE monitoramento.individuo_manual_id_seq
    AS BIGINT INCREMENT BY -1 MINVALUE -9223372036854775807 MAXVALUE -1 START WITH -1;

-- ------------------------------------------------------------
-- 2. Alert cycles: the life of one alerta_id. Only cycle data: the event's
--    data is read through individuo_evento_id.
-- ------------------------------------------------------------
CREATE TABLE monitoramento.alert_cycle (
    alerta_id UUID PRIMARY KEY,
    individuo_evento_id BIGINT NOT NULL,
    -- Copied from the event (both immutable) for the unique index below;
    -- the composite foreign key keeps them equal to the event's.
    individuo_id BIGINT NOT NULL REFERENCES monitoramento.individuo(id),
    metodo_identificacao monitoramento.metodo_identificacao_enum NOT NULL
        CHECK (metodo_identificacao <> 'n_a'),
    -- Version of the Python rules pinned when the cycle starts.
    regras_versao TEXT NOT NULL,
    inicio_ciclo TEXT NOT NULL
        CHECK (inicio_ciclo IN ('carga', 'criacao_manual', 'reativacao')),
    -- The cycle this one replaced; reativado_de when inicio_ciclo = reativacao.
    anterior_id UUID REFERENCES monitoramento.alert_cycle(alerta_id),
    estado TEXT NOT NULL DEFAULT 'ativo'
        CHECK (estado IN ('ativo', 'encerrado_regra', 'removido_manual', 'substituido')),
    motivo_encerramento TEXT
        CHECK (motivo_encerramento IN ('negou_explicitamente', 'limite_de_profissionais', 'removido_manual')),
    criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
    encerrado_em TIMESTAMPTZ,
    CONSTRAINT alert_cycle_evento_fkey
        FOREIGN KEY (individuo_evento_id, individuo_id, metodo_identificacao)
        REFERENCES monitoramento.individuo_evento (id, individuo_id, metodo_identificacao),
    CONSTRAINT alert_cycle_reativacao_chk
        CHECK (inicio_ciclo <> 'reativacao' OR anterior_id IS NOT NULL),
    CONSTRAINT alert_cycle_encerramento_chk CHECK (
        estado = 'substituido'
        OR (estado IN ('encerrado_regra', 'removido_manual')) = (motivo_encerramento IS NOT NULL)
    )
);

-- One current (not superseded) cycle per patient and identification method (RG-2).
CREATE UNIQUE INDEX ux_alert_cycle_corrente
    ON monitoramento.alert_cycle (individuo_id, metodo_identificacao)
    WHERE estado <> 'substituido';
CREATE INDEX idx_alert_cycle_evento ON monitoramento.alert_cycle (individuo_evento_id);
CREATE INDEX idx_alert_cycle_anterior ON monitoramento.alert_cycle (anterior_id);

-- Confirmed displays: typed projection of alerta_exibido. Querying never writes here.
CREATE TABLE monitoramento.display (
    exibicao_id UUID PRIMARY KEY,
    alerta_id UUID NOT NULL REFERENCES monitoramento.alert_cycle(alerta_id),
    profissional_id TEXT NOT NULL,
    unidade_cnes TEXT NOT NULL,
    atendimento_id TEXT NOT NULL,
    ocorrido_em TIMESTAMPTZ NOT NULL,
    evento_id UUID NOT NULL REFERENCES monitoramento.telemetria_evento(evento_id)
);
CREATE INDEX idx_display_alerta_profissional
    ON monitoramento.display (alerta_id, profissional_id, ocorrido_em);

-- Feedback: typed projection of feedback_enviado.
CREATE TABLE monitoramento.feedback (
    feedback_id UUID PRIMARY KEY,
    alerta_id UUID NOT NULL REFERENCES monitoramento.alert_cycle(alerta_id),
    -- No foreign key: the display event may arrive after its feedback.
    exibicao_id UUID NOT NULL,
    profissional_id TEXT NOT NULL,
    etapa1_opcao_id TEXT NOT NULL,
    etapa2_pergunta_id TEXT,
    etapa2_opcoes_ids TEXT[] NOT NULL DEFAULT '{}',
    ocorrido_em TIMESTAMPTZ NOT NULL,
    evento_id UUID NOT NULL REFERENCES monitoramento.telemetria_evento(evento_id)
);
-- Extra display owed: feedback V1.3/V1.4 with no later display by that professional.
CREATE INDEX idx_feedback_alerta_profissional
    ON monitoramento.feedback (alerta_id, profissional_id, ocorrido_em);
-- Last answer of the cycle.
CREATE INDEX idx_feedback_alerta_data ON monitoramento.feedback (alerta_id, ocorrido_em);

-- ------------------------------------------------------------
-- 3. Management audit (spec 9.4): append-only, hash-chained.
-- ------------------------------------------------------------
CREATE TABLE monitoramento.audit_log (
    id BIGSERIAL PRIMARY KEY,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
    usuario_id TEXT NOT NULL,
    acao TEXT NOT NULL CHECK (acao IN ('consulta', 'criacao', 'remocao', 'reativacao')),
    alerta_id UUID,
    -- Protected patient identifier (pseudonymous individuo.id), never the CPF.
    individuo_id BIGINT,
    motivo TEXT,
    resultado TEXT NOT NULL,
    ip_origem INET,
    -- Fingerprint of the calling API key.
    cliente TEXT NOT NULL,
    -- sha256 of the previous record (including its own hash_anterior).
    hash_anterior BYTEA
);
CREATE INDEX idx_audit_log_alerta ON monitoramento.audit_log (alerta_id);

CREATE FUNCTION monitoramento.audit_log_imutavel() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log é somente inserção';
END $$;

CREATE TRIGGER audit_log_sem_alteracao
    BEFORE UPDATE OR DELETE ON monitoramento.audit_log
    FOR EACH ROW EXECUTE FUNCTION monitoramento.audit_log_imutavel();
CREATE TRIGGER audit_log_sem_truncate
    BEFORE TRUNCATE ON monitoramento.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION monitoramento.audit_log_imutavel();

-- ------------------------------------------------------------
-- 4. Base update -> cycles (RG-2). Called by the loader after each load,
--    with the rules version the application currently runs.
--
-- For each patient and identification method, the source is the newest
-- event that generates an alert. A new cycle starts when there is no current
-- cycle or the source is a newer event than the current cycle's; the
-- previous one, closed or not, becomes substituido. Re-running with the same
-- data changes nothing, so a manual removal survives reloads until the base
-- really changes (D5).
-- ------------------------------------------------------------
CREATE FUNCTION monitoramento.sincronizar_ciclos(p_regras_versao TEXT) RETURNS INTEGER
LANGUAGE plpgsql AS $$
DECLARE
    criados INTEGER;
BEGIN
    DROP TABLE IF EXISTS pg_temp.ciclos_novos;
    CREATE TEMP TABLE ciclos_novos AS
    WITH fonte AS (
        SELECT DISTINCT ON (ie.individuo_id, ie.metodo_identificacao)
            ie.individuo_id,
            ie.metodo_identificacao,
            ie.id AS individuo_evento_id,
            ie.data_identificacao
        FROM monitoramento.individuo_evento ie
        WHERE ie.gera_alerta
          AND ie.tipo_evento = 'violencia'
          AND ie.metodo_identificacao <> 'n_a'
        ORDER BY ie.individuo_id, ie.metodo_identificacao, ie.data_identificacao DESC, ie.id DESC
    )
    SELECT gen_random_uuid() AS alerta_id, f.*, c.alerta_id AS anterior
    FROM fonte f
    LEFT JOIN monitoramento.alert_cycle c
      ON c.individuo_id = f.individuo_id
     AND c.metodo_identificacao = f.metodo_identificacao
     AND c.estado <> 'substituido'
    LEFT JOIN monitoramento.individuo_evento atual ON atual.id = c.individuo_evento_id
    WHERE c.alerta_id IS NULL
       OR (f.data_identificacao, f.individuo_evento_id) > (atual.data_identificacao, atual.id);

    -- Free the current slot first (ux_alert_cycle_corrente).
    UPDATE monitoramento.alert_cycle c
    SET estado = 'substituido'
    FROM ciclos_novos n
    WHERE c.alerta_id = n.anterior;

    INSERT INTO monitoramento.alert_cycle
        (alerta_id, individuo_evento_id, individuo_id, metodo_identificacao,
         regras_versao, inicio_ciclo, anterior_id)
    SELECT n.alerta_id, n.individuo_evento_id, n.individuo_id, n.metodo_identificacao,
           p_regras_versao, 'carga', n.anterior
    FROM ciclos_novos n;
    GET DIAGNOSTICS criados = ROW_COUNT;

    DROP TABLE pg_temp.ciclos_novos;
    RETURN criados;
END $$;

-- ------------------------------------------------------------
-- 5. Backfill: alerta_ids already sent to Pitang keep working.
--    Each legacy alerta becomes a cycle with the same id; per patient and
--    method the newest stays current and the others are superseded, each
--    pointing to the one it replaced.
-- ------------------------------------------------------------
INSERT INTO monitoramento.alert_cycle
    (alerta_id, individuo_evento_id, individuo_id, metodo_identificacao,
     regras_versao, inicio_ciclo, estado, criado_em)
SELECT a.id, ie.id, ie.individuo_id, ie.metodo_identificacao, 'v1', 'carga',
       CASE WHEN row_number() OVER w = 1 THEN 'ativo' ELSE 'substituido' END,
       a.created_at
FROM monitoramento.alerta a
JOIN monitoramento.individuo_evento ie ON ie.id = a.individuo_evento_id
WHERE ie.metodo_identificacao <> 'n_a'
WINDOW w AS (PARTITION BY ie.individuo_id, ie.metodo_identificacao
             ORDER BY ie.data_identificacao DESC, ie.id DESC);

UPDATE monitoramento.alert_cycle c
SET anterior_id = x.anterior
FROM (
    SELECT c2.alerta_id,
           lead(c2.alerta_id) OVER (
               PARTITION BY c2.individuo_id, c2.metodo_identificacao
               ORDER BY ie.data_identificacao DESC, ie.id DESC) AS anterior
    FROM monitoramento.alert_cycle c2
    JOIN monitoramento.individuo_evento ie ON ie.id = c2.individuo_evento_id
) x
WHERE c.alerta_id = x.alerta_id
  AND x.anterior IS NOT NULL;

-- Cycles for every other event that generates an alert (and newer sources).
SELECT monitoramento.sincronizar_ciclos('v1');

-- ------------------------------------------------------------
-- 6. alerta_resposta: every answer about an alert, from /relacao (as before)
--    and from /alertas/exibicao. The event snapshot goes: the event is
--    reachable through alerta_id -> alert_cycle -> individuo_evento, and its
--    date no longer changes. Identifiers (alerta_resposta_identificador) are
--    written for /relacao only.
-- ------------------------------------------------------------
ALTER TABLE monitoramento.alerta_resposta
    DROP CONSTRAINT alerta_resposta_alerta_id_fkey,
    ADD CONSTRAINT alerta_resposta_alerta_id_fkey
        FOREIGN KEY (alerta_id) REFERENCES monitoramento.alert_cycle(alerta_id),
    DROP COLUMN tipo_evento,
    DROP COLUMN metodo_identificacao,
    DROP COLUMN data_identificacao,
    DROP COLUMN banco_origem_identificacao,
    DROP COLUMN id_registro_identificacao,
    ADD COLUMN profissional_id TEXT,
    ADD COLUMN unidade_cnes TEXT,
    ADD COLUMN atendimento_id TEXT,
    ADD COLUMN exibir BOOLEAN,
    ADD COLUMN motivo_nao_exibir TEXT,
    -- Display decisions carry all five; /relacao answers carry none.
    ADD CONSTRAINT alerta_resposta_exibicao_chk CHECK (
        (exibir IS NULL AND profissional_id IS NULL AND unidade_cnes IS NULL
         AND atendimento_id IS NULL AND motivo_nao_exibir IS NULL)
        OR
        (exibir IS NOT NULL AND profissional_id IS NOT NULL AND unidade_cnes IS NOT NULL
         AND atendimento_id IS NOT NULL AND exibir = (motivo_nao_exibir IS NULL))
    );

DROP TABLE monitoramento.alerta;

-- ------------------------------------------------------------
-- 7. Daily metrics by reason: every display query is counted, including
--    those with no alert, which write no alerta_resposta row.
-- ------------------------------------------------------------
ALTER TABLE monitoramento.metricas_diarias_endpoint
    ADD COLUMN motivo_nao_exibir TEXT NOT NULL DEFAULT 'n_a';

ALTER TABLE monitoramento.metricas_diarias_endpoint
    DROP CONSTRAINT metricas_diarias_endpoint_pkey,
    ADD CONSTRAINT metricas_diarias_endpoint_pkey
        PRIMARY KEY (endpoint, tipo_evento, metodo_identificacao, motivo_nao_exibir, data);
