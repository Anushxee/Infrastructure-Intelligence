-- 0004: evidence rows are a per-incident PROJECTION of immutable, deterministically-identified evidence objects.
-- The same observation (e.g. one topology-edge observation, or one metric sample) is legitimately relevant to MORE THAN ONE incident
-- (two simultaneous failures seen in the same snapshot). With PRIMARY KEY (id) the second incident could not attach it and ingestion raised a
-- false "same evidence_id, different content" conflict (found by the Stage 14 scenario engine). The key is now (incident_id, id): ids stay
-- deterministic, immutability still holds WITHIN an incident, and nothing outside this table referenced evidence(id) by foreign key.
ALTER TABLE evidence DROP CONSTRAINT evidence_pkey;
ALTER TABLE evidence ADD PRIMARY KEY (incident_id, id);
