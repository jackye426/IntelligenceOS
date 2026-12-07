-- Extend the existing fenced completion RPC for genuine TikTok photo posts.
-- Photos carry slide indices, never fabricated video timestamps. Every slide
-- must be present in the completed OCR sample; the supported provider cap is35.
-- Queue identity, fencing, readback and the legacy-writer guard remain unchanged.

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
                   'media_sha256','reason','version','account_handle','video_id','post_url','observed_at',
                   'scope','coordinate','slide_count')
      OR jsonb_typeof(e.value) NOT IN ('string','number','boolean','null')
      OR length(e.value::text) > 1024)
     OR (v_provenance ? 'account_handle' AND v_provenance->>'account_handle' IS DISTINCT FROM q.account_handle)
     OR (v_provenance ? 'video_id' AND v_provenance->>'video_id' IS DISTINCT FROM q.platform_post_id)
     OR (v_provenance ? 'post_url' AND v_provenance->>'post_url' IS DISTINCT FROM p.post_url)
     OR (v_provenance ? 'source_url' AND
         v_provenance->>'source_url' IS DISTINCT FROM p.post_url AND
         v_provenance->>'source_url' IS DISTINCT FROM
           'https://www.tiktok.com/@' || q.account_handle || '/photo/' || q.platform_post_id) THEN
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
    IF v_meta #>> '{ocr_evidence,scope}' = 'photo_slides' THEN
      IF v_meta #>> '{ocr_evidence,coordinate}' IS DISTINCT FROM 'slide_index'
         OR jsonb_typeof(v_meta #> '{ocr_evidence,slide_count}') IS DISTINCT FROM 'number'
         OR (v_meta #>> '{ocr_evidence,slide_count}') !~ '^[0-9]+$' THEN
        RAISE EXCEPTION 'invalid_photo_slide_count' USING ERRCODE = '22023';
      END IF;
      v_start := (v_meta #>> '{ocr_evidence,slide_count}')::numeric;
      IF v_start NOT BETWEEN 1 AND 35
         OR jsonb_array_length(v_meta #> '{ocr_evidence,frames}') <> v_start THEN
        RAISE EXCEPTION 'incomplete_photo_slide_samples' USING ERRCODE = '22023';
      END IF;
      FOR v_index IN 0 .. v_start::integer - 1 LOOP
        v_frame := v_meta #> ARRAY['ocr_evidence','results',v_index::text];
        IF v_meta #> ARRAY['ocr_evidence','frames',v_index::text] IS DISTINCT FROM to_jsonb(v_index)
           OR v_frame->'slide_index' IS DISTINCT FROM to_jsonb(v_index)
           OR v_frame ? 'second'
           OR jsonb_typeof(v_frame->'text') IS DISTINCT FROM 'string' THEN
          RAISE EXCEPTION 'invalid_photo_slide_sample' USING ERRCODE = '22023';
        END IF;
        v_has_text := v_has_text OR btrim(v_frame->>'text') <> '';
      END LOOP;
    ELSE
      IF COALESCE(v_meta #>> '{ocr_evidence,scope}','opening_frames') <> 'opening_frames' THEN
        RAISE EXCEPTION 'unsupported_ocr_scope' USING ERRCODE = '22023';
      END IF;
      FOR v_index IN 0 .. jsonb_array_length(v_meta #> '{ocr_evidence,frames}') - 1 LOOP
        v_frame := v_meta #> ARRAY['ocr_evidence','results',v_index::text];
        IF jsonb_typeof(v_meta #> ARRAY['ocr_evidence','frames',v_index::text]) IS DISTINCT FROM 'number'
           OR v_frame->'second' IS DISTINCT FROM v_meta #> ARRAY['ocr_evidence','frames',v_index::text]
           OR v_frame ? 'slide_index'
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
    END IF;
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

REVOKE ALL ON FUNCTION public.surgeon_complete_content(uuid,text,bigint,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.surgeon_complete_content(uuid,text,bigint,jsonb) TO service_role;
