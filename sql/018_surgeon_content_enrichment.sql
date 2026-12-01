-- Durable content enrichment for the three explicitly approved TikTok accounts.
-- Backend only. This migration never enqueues or processes production content.
-- All write RPCs are SECURITY INVOKER and executable only by service_role.

CREATE TABLE IF NOT EXISTS public.surgeon_content_enrichment_jobs (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  content_post_id uuid NOT NULL REFERENCES public.content_posts(id) ON DELETE CASCADE,
  platform text NOT NULL CHECK (platform = 'tiktok'),
  account_handle text NOT NULL CHECK (account_handle IN
    ('endobowelsurgeon', 'drleewarren', 'robotic.endosurgeon')),
  owner_scope text NOT NULL CHECK (owner_scope = 'peer:' || account_handle),
  platform_post_id text NOT NULL CHECK (platform_post_id ~ '^[0-9]{5,25}$'),
  layer text NOT NULL CHECK (layer IN ('caption', 'transcript', 'ocr', 'components')),
  evidence_version integer NOT NULL CHECK (evidence_version > 0),
  status text NOT NULL DEFAULT 'pending' CHECK
    (status IN ('pending', 'processing', 'retry', 'completed', 'failed')),
  priority integer NOT NULL DEFAULT 50 CHECK (priority BETWEEN 0 AND 100),
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 20),
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  last_attempt_at timestamptz,
  last_error_type text CHECK (last_error_type ~ '^[A-Za-z][A-Za-z0-9_]{0,79}$'),
  lease_owner text,
  lease_generation bigint NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
  lease_expires_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz,
  UNIQUE (content_post_id, platform, account_handle, owner_scope,
          platform_post_id, layer, evidence_version)
);

CREATE INDEX IF NOT EXISTS idx_surgeon_content_enrichment_ready
  ON public.surgeon_content_enrichment_jobs(status, next_attempt_at, priority DESC);
CREATE INDEX IF NOT EXISTS idx_surgeon_content_enrichment_account
  ON public.surgeon_content_enrichment_jobs(account_handle, status, created_at);

ALTER TABLE public.surgeon_content_enrichment_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.surgeon_content_enrichment_jobs FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.surgeon_content_enrichment_jobs TO service_role;

-- Once a queue-owned evidence contract exists, an older/manual full-export
-- writer may still refresh metrics and unrelated metadata but cannot replace
-- authoritative content. Only a live fenced queue job can change its own layer.
-- Queue RPCs lock job -> content. The trigger deliberately does not take a
-- reverse-order job lock; the RPC already holds the matching job row lock.
CREATE OR REPLACE FUNCTION public.surgeon_preserve_authoritative_evidence()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
  v_marker text;
  v_layer text;
  v_key text;
  v_owned_layer text;
  v_enrichment jsonb;
  v_state jsonb;
BEGIN
  IF OLD.platform <> 'tiktok'
     OR OLD.account_handle NOT IN ('endobowelsurgeon','drleewarren','robotic.endosurgeon')
     OR OLD.owner_scope <> 'peer:' || OLD.account_handle
     OR OLD.metadata #>> '{enrichment,version}' IS DISTINCT FROM '1' THEN
    RETURN NEW;
  END IF;
  IF NEW.id IS DISTINCT FROM OLD.id OR NEW.platform IS DISTINCT FROM OLD.platform
     OR NEW.account_handle IS DISTINCT FROM OLD.account_handle
     OR NEW.owner_scope IS DISTINCT FROM OLD.owner_scope
     OR NEW.platform_post_id IS DISTINCT FROM OLD.platform_post_id
     OR NEW.post_url IS DISTINCT FROM OLD.post_url THEN
    RAISE EXCEPTION 'authoritative_enrichment_identity_is_immutable' USING ERRCODE = '22023';
  END IF;
  v_marker := current_setting('intelligenceos.surgeon_job', true);
  IF v_marker ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9]{1,20}$' THEN
    SELECT q.layer INTO v_layer FROM public.surgeon_content_enrichment_jobs q
      WHERE q.id = split_part(v_marker,':',1)::uuid
        AND q.lease_generation::text = split_part(v_marker,':',2)
        AND q.status = 'processing' AND q.lease_owner IS NOT NULL
        AND q.lease_expires_at > clock_timestamp()
        AND q.content_post_id = OLD.id AND q.platform = OLD.platform
        AND q.account_handle = OLD.account_handle AND q.owner_scope = OLD.owner_scope
        AND q.platform_post_id = OLD.platform_post_id;
  END IF;
  NEW.metadata := COALESCE(NEW.metadata, '{}'::jsonb);
  IF v_layer IS DISTINCT FROM 'caption' THEN NEW.caption := OLD.caption; END IF;
  IF v_layer IS DISTINCT FROM 'transcript' THEN NEW.transcript := OLD.transcript; END IF;
  FOREACH v_key IN ARRAY ARRAY['transcript_segments','transcript_status','ocr_evidence','components'] LOOP
    v_owned_layer := CASE WHEN v_key IN ('transcript_segments','transcript_status') THEN 'transcript'
      WHEN v_key = 'ocr_evidence' THEN 'ocr' ELSE 'components' END;
    IF v_layer IS DISTINCT FROM v_owned_layer THEN
      IF OLD.metadata ? v_key THEN
        NEW.metadata := jsonb_set(NEW.metadata, ARRAY[v_key], OLD.metadata->v_key, true);
      ELSE
        NEW.metadata := NEW.metadata - v_key;
      END IF;
    END IF;
  END LOOP;
  v_enrichment := OLD.metadata->'enrichment';
  IF v_layer IS NOT NULL THEN
    v_state := NEW.metadata #> ARRAY['enrichment','layers',v_layer];
    IF v_state IS NOT NULL THEN
      v_enrichment := v_enrichment || jsonb_build_object('layers',
        COALESCE(v_enrichment->'layers','{}'::jsonb) || jsonb_build_object(v_layer,v_state));
    END IF;
  END IF;
  NEW.metadata := jsonb_set(NEW.metadata,'{enrichment}',v_enrichment,true);
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS surgeon_content_evidence_guard ON public.content_posts;
CREATE TRIGGER surgeon_content_evidence_guard BEFORE UPDATE ON public.content_posts
  FOR EACH ROW EXECUTE FUNCTION public.surgeon_preserve_authoritative_evidence();
REVOKE ALL ON FUNCTION public.surgeon_preserve_authoritative_evidence() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.surgeon_preserve_authoritative_evidence() TO service_role;

CREATE OR REPLACE FUNCTION public.surgeon_enqueue_content(
  p_content_post_id uuid, p_priority integer DEFAULT 50, p_evidence_version integer DEFAULT 1
) RETURNS SETOF public.surgeon_content_enrichment_jobs
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
  p public.content_posts%ROWTYPE;
  v_layer text;
  v_complete boolean;
BEGIN
  IF p_priority IS NULL OR p_priority NOT BETWEEN 0 AND 100
     OR p_evidence_version IS NULL OR p_evidence_version < 1 THEN
    RAISE EXCEPTION 'invalid_enrichment_arguments' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO p FROM public.content_posts WHERE id = p_content_post_id;
  IF NOT FOUND OR p.platform <> 'tiktok'
     OR p.account_handle NOT IN ('endobowelsurgeon', 'drleewarren', 'robotic.endosurgeon')
     OR p.owner_scope <> 'peer:' || p.account_handle
     OR p.platform_post_id IS NULL OR p.platform_post_id !~ '^[0-9]{5,25}$'
     OR p.post_url IS DISTINCT FROM
       'https://www.tiktok.com/@' || p.account_handle || '/video/' || p.platform_post_id THEN
    RAISE EXCEPTION 'invalid_enrichment_identity' USING ERRCODE = '22023';
  END IF;
  FOREACH v_layer IN ARRAY ARRAY['caption', 'transcript', 'ocr', 'components'] LOOP
    v_complete := COALESCE(
      p.metadata #>> ARRAY['enrichment','layers',v_layer,'status'] IN ('present','not_present')
      AND p.metadata #>> ARRAY['enrichment','layers',v_layer,'evidence_version'] = p_evidence_version::text,
      false);
    INSERT INTO public.surgeon_content_enrichment_jobs AS q
      (content_post_id, platform, account_handle, owner_scope, platform_post_id,
       layer, evidence_version, priority, status, completed_at)
    VALUES (p.id, p.platform, p.account_handle, p.owner_scope, p.platform_post_id,
            v_layer, p_evidence_version, p_priority,
            CASE WHEN v_complete THEN 'completed' ELSE 'pending' END,
            CASE WHEN v_complete THEN clock_timestamp() ELSE NULL END)
    ON CONFLICT (content_post_id, platform, account_handle, owner_scope,
                 platform_post_id, layer, evidence_version)
    DO UPDATE SET priority = greatest(q.priority, EXCLUDED.priority);
  END LOOP;
  RETURN QUERY SELECT q.* FROM public.surgeon_content_enrichment_jobs q
    WHERE q.content_post_id = p.id AND q.platform = p.platform
      AND q.account_handle = p.account_handle AND q.owner_scope = p.owner_scope
      AND q.platform_post_id = p.platform_post_id AND q.evidence_version = p_evidence_version
    ORDER BY q.layer;
END;
$$;

CREATE OR REPLACE FUNCTION public.surgeon_claim_content(
  p_owner text, p_limit integer DEFAULT 6, p_lease_seconds integer DEFAULT 900,
  p_video_ids text[] DEFAULT NULL
) RETURNS SETOF public.surgeon_content_enrichment_jobs
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
BEGIN
  IF p_owner IS NULL OR p_owner !~ '^[A-Za-z0-9_.:-]{1,128}$'
     OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100
     OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 30 AND 3600
     OR (p_video_ids IS NOT NULL AND
       (cardinality(p_video_ids) NOT BETWEEN 1 AND 100 OR EXISTS
         (SELECT 1 FROM unnest(p_video_ids) v WHERE v IS NULL OR v !~ '^[0-9]{5,25}$'))) THEN
    RAISE EXCEPTION 'invalid_enrichment_claim' USING ERRCODE = '22023';
  END IF;
  UPDATE public.surgeon_content_enrichment_jobs
    SET status = 'failed', last_error_type = 'LeaseExpiredError', lease_owner = NULL,
        lease_expires_at = NULL, updated_at = clock_timestamp()
    WHERE status = 'processing' AND lease_expires_at <= clock_timestamp()
      AND attempts >= max_attempts;
  RETURN QUERY
  WITH ranked AS (
    SELECT q.id, row_number() OVER (PARTITION BY q.account_handle
      ORDER BY q.priority DESC, q.created_at, q.layer, q.id) AS account_rank
    FROM public.surgeon_content_enrichment_jobs q
    JOIN public.content_posts p ON p.id = q.content_post_id
      AND p.platform = q.platform AND p.account_handle = q.account_handle
      AND p.owner_scope = q.owner_scope AND p.platform_post_id = q.platform_post_id
      AND p.post_url = 'https://www.tiktok.com/@' || q.account_handle || '/video/' || q.platform_post_id
    WHERE ((q.status IN ('pending','retry') AND q.next_attempt_at <= clock_timestamp())
       OR (q.status = 'processing' AND q.lease_expires_at <= clock_timestamp()))
      AND q.attempts < q.max_attempts
      AND (p_video_ids IS NULL OR q.platform_post_id = ANY(p_video_ids))
      AND (q.layer <> 'components' OR (
        SELECT count(*) FROM public.surgeon_content_enrichment_jobs raw
        WHERE raw.content_post_id = q.content_post_id AND raw.platform = q.platform
          AND raw.account_handle = q.account_handle AND raw.owner_scope = q.owner_scope
          AND raw.platform_post_id = q.platform_post_id
          AND raw.evidence_version = q.evidence_version
          AND raw.layer IN ('caption','transcript','ocr') AND raw.status = 'completed'
      ) = 3)
  ), activity AS (
    SELECT account_handle, max(last_attempt_at) AS last_claim
    FROM public.surgeon_content_enrichment_jobs GROUP BY account_handle
  ), candidate AS (
    SELECT q.id FROM public.surgeon_content_enrichment_jobs q
    JOIN ranked r ON r.id = q.id JOIN activity a USING (account_handle)
    WHERE ((q.status IN ('pending','retry') AND q.next_attempt_at <= clock_timestamp())
       OR (q.status = 'processing' AND q.lease_expires_at <= clock_timestamp()))
      AND q.attempts < q.max_attempts
    ORDER BY r.account_rank, a.last_claim NULLS FIRST, q.priority DESC, q.created_at, q.id
    LIMIT p_limit FOR UPDATE OF q SKIP LOCKED
  )
  UPDATE public.surgeon_content_enrichment_jobs q SET
    status = 'processing', attempts = q.attempts + 1,
    lease_generation = q.lease_generation + 1, lease_owner = p_owner,
    lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
    last_attempt_at = clock_timestamp(), updated_at = clock_timestamp()
  FROM candidate c WHERE q.id = c.id
    AND ((q.status IN ('pending','retry') AND q.next_attempt_at <= clock_timestamp())
       OR (q.status = 'processing' AND q.lease_expires_at <= clock_timestamp()))
    AND q.attempts < q.max_attempts RETURNING q.*;
END;
$$;

CREATE OR REPLACE FUNCTION public.surgeon_complete_content(
  p_job_id uuid, p_owner text, p_generation bigint, p_result jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
  q public.surgeon_content_enrichment_jobs%ROWTYPE;
  p public.content_posts%ROWTYPE;
  saved public.content_posts%ROWTYPE;
  v_status text := p_result->>'status';
  v_fields jsonb := COALESCE(p_result->'fields', '{}'::jsonb);
  v_meta jsonb := COALESCE(p_result->'metadata', '{}'::jsonb);
  v_provenance jsonb := COALESCE(p_result->'provenance', '{}'::jsonb);
  v_metadata jsonb;
  v_state jsonb;
  v_layers jsonb;
  v_segment jsonb;
  v_frame jsonb;
  v_previous numeric := -1;
  v_start numeric;
  v_end numeric;
  v_index integer;
  v_has_text boolean := false;
  v_text text;
  v_time timestamptz;
  v_allowed_fields text[];
  v_allowed_meta text[];
BEGIN
  SELECT * INTO q FROM public.surgeon_content_enrichment_jobs WHERE id = p_job_id FOR UPDATE;
  IF NOT FOUND OR q.status <> 'processing' OR q.lease_owner IS DISTINCT FROM p_owner
     OR q.lease_generation IS DISTINCT FROM p_generation
     OR q.lease_expires_at IS NULL OR q.lease_expires_at <= clock_timestamp() THEN
    RAISE EXCEPTION 'enrichment_lease_lost' USING ERRCODE = 'P0002';
  END IF;
  SELECT * INTO p FROM public.content_posts WHERE id = q.content_post_id
    AND platform = q.platform AND account_handle = q.account_handle
    AND owner_scope = q.owner_scope AND platform_post_id = q.platform_post_id
    AND post_url = 'https://www.tiktok.com/@' || q.account_handle || '/video/' || q.platform_post_id
    FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'enrichment_identity_changed' USING ERRCODE = '22023';
  END IF;
  -- Recheck wall-clock expiry after waiting for the content row lock.
  IF q.lease_expires_at <= clock_timestamp() THEN
    RAISE EXCEPTION 'enrichment_lease_lost' USING ERRCODE = 'P0002';
  END IF;
  IF jsonb_typeof(p_result) IS DISTINCT FROM 'object' OR v_status IS NULL
     OR v_status NOT IN ('present','not_present')
     OR jsonb_typeof(v_fields) IS DISTINCT FROM 'object'
     OR jsonb_typeof(v_meta) IS DISTINCT FROM 'object'
     OR jsonb_typeof(v_provenance) IS DISTINCT FROM 'object'
     OR COALESCE(btrim(v_provenance->>'source'), '') = ''
     OR EXISTS (SELECT 1 FROM jsonb_object_keys(p_result) k
                WHERE k NOT IN ('status','fields','metadata','provenance')) THEN
    RAISE EXCEPTION 'invalid_enrichment_result' USING ERRCODE = '22023';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_each(v_provenance) e WHERE
      e.key NOT IN ('source','model','language','duration_sec','captured_at','processed_at',
                   'processor_version','sample_scope','audio_status','source_url','audio_present',
                   'media_sha256','reason','version','account_handle','video_id','post_url','observed_at')
      OR jsonb_typeof(e.value) NOT IN ('string','number','boolean','null')
      OR length(e.value::text) > 1024)
     OR (v_provenance ? 'account_handle' AND v_provenance->>'account_handle' IS DISTINCT FROM q.account_handle)
     OR (v_provenance ? 'video_id' AND v_provenance->>'video_id' IS DISTINCT FROM q.platform_post_id)
     OR (v_provenance ? 'post_url' AND v_provenance->>'post_url' IS DISTINCT FROM p.post_url)
     OR (v_provenance ? 'source_url' AND v_provenance->>'source_url' IS DISTINCT FROM p.post_url) THEN
    RAISE EXCEPTION 'invalid_enrichment_provenance' USING ERRCODE = '22023';
  END IF;
  v_allowed_fields := CASE q.layer WHEN 'caption' THEN ARRAY['caption']
    WHEN 'transcript' THEN ARRAY['transcript'] ELSE ARRAY[]::text[] END;
  v_allowed_meta := CASE q.layer WHEN 'transcript' THEN ARRAY['transcript_segments','transcript_status']
    WHEN 'ocr' THEN ARRAY['ocr_evidence'] WHEN 'components' THEN ARRAY['components']
    ELSE ARRAY[]::text[] END;
  IF EXISTS (SELECT 1 FROM jsonb_object_keys(v_fields) k WHERE NOT k = ANY(v_allowed_fields))
     OR EXISTS (SELECT 1 FROM jsonb_object_keys(v_meta) k WHERE NOT k = ANY(v_allowed_meta)) THEN
    RAISE EXCEPTION 'cross_layer_enrichment_write' USING ERRCODE = '22023';
  END IF;
  IF q.layer IN ('caption','transcript') THEN
    v_text := v_fields->>q.layer;
    IF (v_fields ? q.layer AND jsonb_typeof(v_fields->q.layer) NOT IN ('string','null'))
       OR (v_status = 'present') <> (COALESCE(btrim(v_text), '') <> '') THEN
      RAISE EXCEPTION 'invalid_enrichment_text' USING ERRCODE = '22023';
    END IF;
    -- A newly asserted absence must not silently destroy richer saved evidence.
    IF v_status = 'not_present' AND COALESCE(btrim(CASE q.layer
        WHEN 'caption' THEN p.caption ELSE p.transcript END), '') <> '' THEN
      RAISE EXCEPTION 'enrichment_absence_conflicts_with_saved_text' USING ERRCODE = '22023';
    END IF;
  END IF;
  IF q.layer = 'transcript' THEN
    IF jsonb_typeof(v_meta->'transcript_segments') IS DISTINCT FROM 'array'
       OR (v_status = 'present') <> (jsonb_array_length(v_meta->'transcript_segments') > 0) THEN
      RAISE EXCEPTION 'invalid_transcript_segments' USING ERRCODE = '22023';
    END IF;
    FOR v_segment IN SELECT value FROM jsonb_array_elements(v_meta->'transcript_segments') LOOP
      IF jsonb_typeof(v_segment->'start') IS DISTINCT FROM 'number'
         OR jsonb_typeof(v_segment->'end') IS DISTINCT FROM 'number'
         OR jsonb_typeof(v_segment->'text') IS DISTINCT FROM 'string'
         OR COALESCE(btrim(v_segment->>'text'), '') = '' THEN
        RAISE EXCEPTION 'invalid_transcript_segment' USING ERRCODE = '22023';
      END IF;
      v_start := (v_segment->>'start')::numeric;
      v_end := (v_segment->>'end')::numeric;
      IF v_start < 0 OR v_end < v_start OR v_start < v_previous
         OR (jsonb_typeof(v_provenance->'duration_sec') = 'number'
             AND v_end > (v_provenance->>'duration_sec')::numeric + 0.5) THEN
        RAISE EXCEPTION 'invalid_transcript_timing' USING ERRCODE = '22023';
      END IF;
      v_previous := v_start;
    END LOOP;
    v_meta := jsonb_set(v_meta, '{transcript_status}', to_jsonb(
      CASE WHEN v_status = 'present' THEN 'transcribed'::text ELSE 'no_speech'::text END));
  ELSIF q.layer = 'ocr' THEN
    IF jsonb_typeof(v_meta->'ocr_evidence') IS DISTINCT FROM 'object'
       OR v_meta #> '{ocr_evidence,sampling_complete}' IS DISTINCT FROM 'true'::jsonb
       OR jsonb_typeof(v_meta #> '{ocr_evidence,frames}') IS DISTINCT FROM 'array'
       OR jsonb_typeof(v_meta #> '{ocr_evidence,results}') IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'invalid_ocr_samples' USING ERRCODE = '22023';
    END IF;
    IF jsonb_array_length(v_meta #> '{ocr_evidence,frames}') = 0
       OR jsonb_array_length(v_meta #> '{ocr_evidence,frames}') <>
          jsonb_array_length(v_meta #> '{ocr_evidence,results}') THEN
      RAISE EXCEPTION 'incomplete_ocr_samples' USING ERRCODE = '22023';
    END IF;
    FOR v_index IN 0 .. jsonb_array_length(v_meta #> '{ocr_evidence,frames}') - 1 LOOP
      v_frame := v_meta #> ARRAY['ocr_evidence','results',v_index::text];
      IF jsonb_typeof(v_meta #> ARRAY['ocr_evidence','frames',v_index::text]) IS DISTINCT FROM 'number'
         OR v_frame->'second' IS DISTINCT FROM v_meta #> ARRAY['ocr_evidence','frames',v_index::text]
         OR jsonb_typeof(v_frame->'text') IS DISTINCT FROM 'string' THEN
        RAISE EXCEPTION 'invalid_ocr_sample' USING ERRCODE = '22023';
      END IF;
      v_start := (v_frame->>'second')::numeric;
      IF v_start < 0 OR v_start <= v_previous THEN
        RAISE EXCEPTION 'invalid_ocr_timing' USING ERRCODE = '22023';
      END IF;
      v_previous := v_start;
      v_has_text := v_has_text OR btrim(v_frame->>'text') <> '';
    END LOOP;
    IF (v_status = 'present') <> v_has_text THEN
      RAISE EXCEPTION 'ocr_status_contradiction' USING ERRCODE = '22023';
    END IF;
  ELSIF q.layer = 'components' THEN
    IF v_status = 'not_present' AND NOT v_meta ? 'components' THEN
      v_meta := v_meta || '{"components":{}}'::jsonb;
    END IF;
    IF jsonb_typeof(v_meta->'components') IS DISTINCT FROM 'object'
       OR (v_status = 'present') <> ((v_meta->'components') <> '{}'::jsonb) THEN
      RAISE EXCEPTION 'invalid_components' USING ERRCODE = '22023';
    END IF;
  END IF;
  v_layers := COALESCE(p.metadata #> '{enrichment,layers}', '{}'::jsonb);
  IF COALESCE((v_layers #>> ARRAY[q.layer,'evidence_version'])::integer, 0) > q.evidence_version THEN
    RAISE EXCEPTION 'newer_enrichment_already_saved' USING ERRCODE = '22023';
  END IF;
  v_time := clock_timestamp();
  v_state := v_provenance || jsonb_build_object('status',v_status,'processed_at',v_time,
    'evidence_version',q.evidence_version,'lease_generation',q.lease_generation);
  v_metadata := COALESCE(p.metadata, '{}'::jsonb) || v_meta || jsonb_build_object(
    'is_catalog_stub',false, 'enrichment', COALESCE(p.metadata->'enrichment','{}'::jsonb)
      || jsonb_build_object('version',1,'layers',v_layers || jsonb_build_object(q.layer,v_state)));
  PERFORM set_config('intelligenceos.surgeon_job', q.id::text || ':' || q.lease_generation::text, true);
  UPDATE public.content_posts SET
    caption = CASE WHEN q.layer = 'caption' THEN v_text ELSE caption END,
    transcript = CASE WHEN q.layer = 'transcript' THEN v_text ELSE transcript END,
    metadata = v_metadata, updated_at = v_time
    WHERE id = p.id AND platform = q.platform AND account_handle = q.account_handle
      AND owner_scope = q.owner_scope AND platform_post_id = q.platform_post_id
    RETURNING * INTO saved;
  IF NOT FOUND OR saved.metadata IS DISTINCT FROM v_metadata
     OR (q.layer = 'caption' AND saved.caption IS DISTINCT FROM v_text)
     OR (q.layer = 'transcript' AND saved.transcript IS DISTINCT FROM v_text) THEN
    RAISE EXCEPTION 'enrichment_readback_mismatch' USING ERRCODE = 'P0001';
  END IF;
  IF q.lease_expires_at <= clock_timestamp() THEN
    RAISE EXCEPTION 'enrichment_lease_lost' USING ERRCODE = 'P0002';
  END IF;
  UPDATE public.surgeon_content_enrichment_jobs SET status = 'completed', completed_at = v_time,
    updated_at = v_time, lease_owner = NULL, lease_expires_at = NULL, last_error_type = NULL
    WHERE id = q.id AND lease_generation = p_generation AND lease_owner = p_owner;
  PERFORM set_config('intelligenceos.surgeon_job','',true);
  RETURN jsonb_build_object('status','completed','job_id',q.id,'layer',q.layer,
    'post',jsonb_build_object('id',saved.id,'platform',saved.platform,
      'account_handle',saved.account_handle,'owner_scope',saved.owner_scope,
      'platform_post_id',saved.platform_post_id,'caption',saved.caption,
      'transcript',saved.transcript,'metadata',saved.metadata));
END;
$$;

CREATE OR REPLACE FUNCTION public.surgeon_fail_content(
  p_job_id uuid, p_owner text, p_generation bigint, p_error_type text
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
  q public.surgeon_content_enrichment_jobs%ROWTYPE;
  p public.content_posts%ROWTYPE;
  v_time timestamptz;
  v_next timestamptz;
  v_layers jsonb;
  v_state jsonb;
BEGIN
  IF p_error_type IS NULL OR p_error_type !~ '^[A-Za-z][A-Za-z0-9_]{0,79}$' THEN
    RAISE EXCEPTION 'safe_error_class_required' USING ERRCODE = '22023';
  END IF;
  SELECT * INTO q FROM public.surgeon_content_enrichment_jobs WHERE id = p_job_id FOR UPDATE;
  IF NOT FOUND OR q.status <> 'processing' OR q.lease_owner IS DISTINCT FROM p_owner
     OR q.lease_generation IS DISTINCT FROM p_generation
     OR q.lease_expires_at IS NULL OR q.lease_expires_at <= clock_timestamp() THEN
    RAISE EXCEPTION 'enrichment_lease_lost' USING ERRCODE = 'P0002';
  END IF;
  SELECT * INTO p FROM public.content_posts WHERE id = q.content_post_id
    AND platform = q.platform AND account_handle = q.account_handle
    AND owner_scope = q.owner_scope AND platform_post_id = q.platform_post_id
    AND post_url = 'https://www.tiktok.com/@' || q.account_handle || '/video/' || q.platform_post_id FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'enrichment_identity_changed' USING ERRCODE = '22023';
  END IF;
  IF q.lease_expires_at <= clock_timestamp() THEN
    RAISE EXCEPTION 'enrichment_lease_lost' USING ERRCODE = 'P0002';
  END IF;
  v_time := clock_timestamp();
  v_next := v_time + make_interval(secs => least(21600, 300 * (2 ^ least(q.attempts - 1, 6)))::integer);
  v_layers := COALESCE(p.metadata #> '{enrichment,layers}', '{}'::jsonb);
  v_state := COALESCE(v_layers->q.layer, '{}'::jsonb);
  -- Keep successful content and its status/provenance when a later refresh fails.
  IF COALESCE(v_state->>'status','') NOT IN ('present','not_present') THEN
    v_state := v_state || jsonb_build_object('status','processing_failed',
      'evidence_version',q.evidence_version);
  END IF;
  v_state := v_state || jsonb_build_object('last_error_type',p_error_type,
    'last_attempt_at',v_time,'next_retry_at',CASE WHEN q.attempts < q.max_attempts THEN v_next ELSE NULL END);
  PERFORM set_config('intelligenceos.surgeon_job', q.id::text || ':' || q.lease_generation::text, true);
  UPDATE public.content_posts SET metadata = COALESCE(metadata,'{}'::jsonb) || jsonb_build_object(
    'enrichment',COALESCE(metadata->'enrichment','{}'::jsonb) || jsonb_build_object(
      'version',1,'layers',v_layers || jsonb_build_object(q.layer,v_state))), updated_at = v_time
    WHERE id = p.id AND platform = q.platform AND account_handle = q.account_handle
      AND owner_scope = q.owner_scope AND platform_post_id = q.platform_post_id;
  UPDATE public.surgeon_content_enrichment_jobs SET
    status = CASE WHEN attempts < max_attempts THEN 'retry' ELSE 'failed' END,
    next_attempt_at = v_next, last_error_type = p_error_type,
    lease_owner = NULL, lease_expires_at = NULL, updated_at = v_time
    WHERE id = q.id AND lease_generation = p_generation AND lease_owner = p_owner;
  PERFORM set_config('intelligenceos.surgeon_job','',true);
  RETURN jsonb_build_object('status',CASE WHEN q.attempts < q.max_attempts THEN 'retry' ELSE 'failed' END,
    'job_id',q.id,'error_type',p_error_type,'next_attempt_at',v_next);
END;
$$;

REVOKE ALL ON FUNCTION public.surgeon_enqueue_content(uuid,integer,integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.surgeon_claim_content(text,integer,integer,text[]) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.surgeon_complete_content(uuid,text,bigint,jsonb) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.surgeon_fail_content(uuid,text,bigint,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.surgeon_enqueue_content(uuid,integer,integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.surgeon_claim_content(text,integer,integer,text[]) TO service_role;
GRANT EXECUTE ON FUNCTION public.surgeon_complete_content(uuid,text,bigint,jsonb) TO service_role;
GRANT EXECUTE ON FUNCTION public.surgeon_fail_content(uuid,text,bigint,text) TO service_role;
